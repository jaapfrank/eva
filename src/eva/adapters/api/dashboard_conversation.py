"""Small owner-only conversation page backed by Eva's real turn boundary."""

from __future__ import annotations

import json
import hashlib
import logging
import time
from pathlib import Path
from queue import SimpleQueue
from threading import Thread
from typing import Any, Callable, Iterator

from fastapi import BackgroundTasks
from fastapi.responses import StreamingResponse
from eva.application.conversation_receipt import RECEIVED_INPUT_TEXT
from eva.adapters.model.contracts import ConversationModelRateLimited

from eva.adapters.api.dashboard_agentmail_client import AGENTMAIL_REVIEW_CLIENT
from eva.adapters.api.dashboard_work_return_client import DASHBOARD_WORK_RETURN_CLIENT_JS
from eva.adapters.api.dashboard_conversation_work_client import DASHBOARD_CONVERSATION_WORK_JS

from eva.application.conversation import (
    ConversationTurn,
    GroundedReply,
    RecentConversationMessage,
    stream_conversation_text,
    silent_completion_scope,
)


_LOGGER = logging.getLogger(__name__)
_SOURCE_ROOT = Path(__file__).resolve().parents[2]


def record_conversation_failure(
    error: Exception, turn: ConversationTurn | None, stage: str, *, transport: str = "stream",
) -> None:
    """Log code locations, never exception messages, locals or provider bodies."""
    frames: list[dict[str, Any]] = []
    trace = error.__traceback__
    while trace is not None:
        try:
            source = Path(trace.tb_frame.f_code.co_filename).relative_to(_SOURCE_ROOT)
        except ValueError:
            pass  # External paths may include private account/workspace information.
        else:
            frames.append({"source": source.as_posix(), "line": trace.tb_lineno})
        trace = trace.tb_next
    error_type = type(error)
    category = next((name for cls, name in (
        (TimeoutError, "timeout"), (ConnectionError, "connection"),
        (PermissionError, "permission"), (ValueError, "validation"),
    ) if isinstance(error, cls)), "unexpected")
    # Only identifiers enter the correlation hash; no text or exception repr is read.
    turn_hash = (hashlib.sha256(json.dumps([
        turn.tenant_id, turn.installation_id, turn.conversation_id, turn.message_id,
    ], separators=(",", ":")).encode()).hexdigest() if turn is not None else None)
    type_hash = hashlib.sha256(
        f"{error_type.__module__}.{error_type.__qualname__}".encode()
    ).hexdigest()
    http_status = None
    upstream_code = None
    provider_category = None
    upstream_class = None
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen and len(seen) < 8:
        seen.add(id(current))
        name = type(current).__name__
        if name in {
            "APIStatusError", "BadRequestError", "AuthenticationError", "PermissionDeniedError",
            "NotFoundError", "ConflictError", "UnprocessableEntityError", "RateLimitError",
            "InternalServerError", "APIConnectionError", "APITimeoutError", "HTTPStatusError",
            "ModelHTTPError", "UnexpectedModelBehavior", "UsageLimitExceeded",
        }:
            status = getattr(current, "status_code", None)
            native_status = status if type(status) is int and 100 <= status <= 599 else None
            code = getattr(current, "code", None)
            native_code = code if isinstance(code, str) and code in {
                "invalid_api_key", "rate_limit_exceeded", "insufficient_quota",
                "model_not_found", "unsupported_parameter", "invalid_request_error",
                "context_length_exceeded", "server_error", "invalid_grant",
                "refresh_token_expired", "refresh_token_reused",
            } else "other" if isinstance(code, str) else None
            if upstream_class is None or native_status is not None or native_code is not None:
                # Keep the fields of one cause together; outer wrappers must not
                # mask or lend their status/code to a deeper native SDK failure.
                upstream_class, http_status, upstream_code = name, native_status, native_code
        category_value = getattr(current, "category", None)
        if provider_category is None and isinstance(category_value, str) and category_value in {
            "unavailable", "rate_limited", "deadline", "credentials_rejected", "configuration",
            "protocol", "response_too_large", "request_too_large",
        }:
            provider_category = category_value
        current = current.__cause__ or current.__context__
    _LOGGER.error("%s", json.dumps({
        "event": "conversation_http_failure" if transport == "http" else "conversation_stream_failure",
        "stage": stage,
        "turn_sha256": turn_hash, "category": category,
        "exception_type_sha256": type_hash, "eva_frames": frames[-8:],
        "upstream_http_status": http_status, "upstream_error_code": upstream_code,
        "upstream_exception_class": upstream_class, "provider_category": provider_category,
    }, separators=(",", ":")))


def _record_stream_failure(error: Exception, turn: ConversationTurn | None, stage: str) -> None:
    record_conversation_failure(error, turn, stage)


DASHBOARD_CONVERSATION_HTML = """<!doctype html><html lang="nl"><head>
  <meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Eva — gesprek</title><style>
    :root{color-scheme:dark;--ink:#eef7ff;--muted:#91a8ba;--line:#244258;--card:#091827;--cyan:#62e7ff;--red:#ff8997}*{box-sizing:border-box}body{margin:0;background:#030912;color:var(--ink);font:16px/1.5 system-ui,sans-serif}.shell{max-width:760px;margin:auto;padding:clamp(1rem,5vw,4rem) 1rem}.eyebrow{color:var(--cyan);font-size:.75rem;font-weight:800;letter-spacing:.14em;text-transform:uppercase}h1{margin:.2rem 0;font-size:clamp(2rem,7vw,4rem)}p{color:var(--muted)}.notice,.chat,form{border:1px solid var(--line);border-radius:16px;background:var(--card)}.notice{padding:1rem;margin:1.5rem 0}.chat{min-height:260px;padding:1rem;display:grid;gap:.8rem;align-content:start}.message{max-width:85%;padding:.75rem 1rem;border-radius:14px;background:#10253a;white-space:pre-wrap}.message.eva{justify-self:start;border-bottom-left-radius:3px}.message.user{justify-self:end;background:#163a50;border-bottom-right-radius:3px}.state{color:var(--muted);font-size:.9rem}.error{color:var(--red)}form{margin-top:1rem;padding:.8rem;display:grid;gap:.7rem}textarea{width:100%;min-height:92px;resize:vertical;border:1px solid var(--line);border-radius:10px;background:#06111e;color:var(--ink);padding:.8rem;font:inherit}button{justify-self:end;border:0;border-radius:10px;background:var(--cyan);color:#00111b;padding:.7rem 1rem;font-weight:750;cursor:pointer}button:disabled{opacity:.55;cursor:wait}a{color:var(--cyan)}
  </style></head><body><main class="shell">
  <div class="eyebrow">Lokale eigenaarssessie</div><h1>Praat met Eva</h1>
  <p>Dit is Eva's echte gesprekroute. Antwoorden verschijnen tijdens het schrijven. Zolang er ‘Eva schrijft…’ staat, is het antwoord nog niet definitief opgeslagen.</p>
  <div class="notice">Je kunt een opdracht stoppen. Een stap die al in behandeling is, kan nog afronden; Eva start daarna geen vervolgstappen.</div>
  <section class="notice" aria-label="Stemgesprek"><button id="voice-toggle" type="button">Praten met Eva</button> <button id="voice-interrupt" type="button">Onderbreek Eva</button><p id="voice-state" role="status">Microfoon uit. Je browser vraagt toestemming wanneer je begint.</p></section>
  <section id="chat" class="chat" aria-live="polite"><div class="state">Klaar voor een privébericht.</div></section>
  <section id="conversation-work" aria-label="Opdrachten bij dit gesprek"></section>
  <form id="form"><label for="text">Jouw bericht</label><textarea id="text" maxlength="4096" required placeholder="Schrijf iets aan Eva…"></textarea><button id="send" type="submit">Verstuur</button><button id="stop" type="button">Stop deze opdracht</button></form>
  <p><a href="/internal/v1/dashboard">Terug naar cockpit</a></p>
</main><script>
const chat=document.getElementById('chat'),form=document.getElementById('form'),input=document.getElementById('text'),send=document.getElementById('send'),stop=document.getElementById('stop');
let activeRequests=0;
function forgetControl(node,messageId,userNode){const forget=document.createElement('button');forget.type='button';forget.textContent='Vergeet deze beurt';forget.addEventListener('click',async()=>{forget.disabled=true;try{const response=await fetch('/internal/v1/dashboard/conversation/erase',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({message_id:messageId})});const data=await response.json();if(!response.ok||!data||data.contract!=='EvaDashboardConversationErasure/v1')throw new Error('unavailable');if(userNode)userNode.textContent='Deze beurt is verwijderd.';node.textContent='Deze beurt is verwijderd.';}catch(_error){forget.disabled=false;forget.textContent='Wissen lukte nog niet — probeer opnieuw';}});node.append(document.createElement('br'),forget);}
function message(role,text,messageId=null,userNode=null){const node=document.createElement('div');node.className='message '+role;node.textContent=text;if(role==='eva'&&messageId){forgetControl(node,messageId,userNode);}if(userNode)userNode.after(node);else chat.append(node);node.scrollIntoView({block:'end'});return node;}
function state(text,error=false){const node=document.createElement('div');node.className='state'+(error?' error':'');node.textContent=text;chat.append(node);node.scrollIntoView({block:'end'});return node;}

async function readReplyStream(response, onDelta) {
  if(!response.ok || !response.body || !response.headers.get('content-type')?.includes('application/x-ndjson')) throw new Error('stream unavailable');
  const reader=response.body.getReader(), decoder=new TextDecoder();
  let buffer='', size=0;
  try {
    while(true) {
      const {value,done}=await reader.read();
      if(value) {size+=value.byteLength;if(size>1048576)throw new Error('stream too large');}
      buffer+=decoder.decode(value,{stream:!done});
      let boundary;
      while((boundary=buffer.indexOf('\\n'))>=0) {
        const line=buffer.slice(0,boundary);buffer=buffer.slice(boundary+1);
        if(!line.trim())continue;
        const data=JSON.parse(line);
        if(data.contract==='EvaTextDelta/v1' && typeof data.text==='string')onDelta(data.text);
        else if(data.contract==='EvaInternalGroundedReply/v1' && typeof data.text==='string' && typeof data.message_id==='string')return data;
        else if(data.contract==='EvaTextStreamError/v1' && data.code==='provider_rate_limited')throw new Error('provider_rate_limited');
        else throw new Error('stream interrupted');
      }
      if(done)throw new Error('stream ended without saved reply');
    }
  } finally {await reader.cancel().catch(()=>{});reader.releaseLock();}
}
async function submitMessage(text,clearInput=true){
  const shownText=/^\\/(?:kluis|wachtwoord)(?:@\\w+)?(?:\\s|$)/iu.test(text.trim())?'/kluis [geheim versleuteld naar kluis]':text;
  activeRequests++;const userNode=message('user',shownText);if(clearInput){input.value='';input.focus();}send.disabled=activeRequests>=8;
  const pending=state('Eva denkt na…');userNode.after(pending);let draft='';
  try {
    const response=await fetch('/internal/v1/dashboard/conversation/respond',{
      method:'POST',headers:{'content-type':'application/json','accept':'application/x-ndjson'},body:JSON.stringify({text})});
    const receipt=response.ok ? response.headers.get('X-Eva-Input-Receipt') : null;
    if(receipt && receipt.length<=120)pending.textContent=receipt;
    const data=await readReplyStream(response,delta=>{
      draft+=delta;pending.className='message eva';pending.textContent=draft+'\\n\\nEva schrijft…';
    });
    if(data.response_mode==='silent') {pending.remove();forgetControl(userNode,data.message_id,null);}
    else {const saved=message('eva',data.text,data.message_id,userNode);pending.replaceWith(saved);}
    userNode.dataset.messageId=data.message_id;window.dispatchEvent(new Event('eva-reply-saved'));
  } catch(_error) {
    pending.textContent=(draft?draft+'\\n\\n':'')+(_error.message==='provider_rate_limited'?'De modelprovider weigert momenteel aanvragen wegens een gebruiks- of snelheidslimiet. Er is geen nieuw antwoord beschikbaar.':'Dit antwoord is niet bevestigd. Bekijk de taakstatus voordat je een opdracht opnieuw verstuurt.');
    pending.classList.add('error');
  } finally {activeRequests--;send.disabled=activeRequests>=8;}
}
form.addEventListener('submit',async event=>{
  event.preventDefault();const text=input.value.trim();if(!text||activeRequests>=8)return;
  await submitMessage(text);
});
stop.addEventListener('click',async()=>{
  stop.disabled=true;
  try {await submitMessage('Stop deze opdracht.',false);}
  finally {stop.disabled=false;}
});
</script>""" + "<script>" + DASHBOARD_WORK_RETURN_CLIENT_JS + "</script>" + "<script>" + DASHBOARD_CONVERSATION_WORK_JS + "</script>" + "<script>" + AGENTMAIL_REVIEW_CLIENT + "</script>" + """<script src="/internal/v1/dashboard/conversation/voice-client.js" defer></script></body></html>
"""


def grounded_reply_wire(reply: GroundedReply, *, buffered_dashboard: bool = False) -> dict[str, Any]:
    contract = "EvaDashboardGroundedReply/v1" if buffered_dashboard else "EvaInternalGroundedReply/v1"
    return {"contract": contract, "conversation_id": reply.conversation_id,
            "evidence_memory_ids": list(reply.evidence_memory_ids), "generated_at": reply.generated_at,
            "message_id": reply.message_id, "provider": reply.provider,
            "text": reply.text, "text_sha256": reply.text_sha256,
            **({"response_mode": "silent"} if not buffered_dashboard and reply.response_mode == "silent" else {})}


def room_observer(turn: ConversationTurn, member: str | None, settings: Callable[[], Any]) -> Callable[[], str | None]:
    def resolve() -> str | None:
        from eva.application.household_usage import room_member

        if not member or member != turn.principal_id.removeprefix("household-member:"):
            return None
        return room_member(settings().state_file, turn.principal_id, turn.conversation_id)
    return resolve


def schedule_reply_observation(
    tasks: BackgroundTasks, runtime: Any, reply: GroundedReply, start: float,
    room: Callable[[], str | None] | None = None,
) -> None:
    """Measure at completion, then write daily totals after sending the reply."""
    ledger = getattr(runtime, "_household_observation", None)
    if ledger is None:
        return
    elapsed_ms = (time.perf_counter() - start) * 1000

    def record() -> None:
        try:
            principal = room() if room else "owner-jaap"
            ledger.record_turn(principal_id=principal, channel="room" if room else "cockpit",
                               model_usage=reply.model_usage, elapsed_ms=elapsed_ms)
        except Exception:
            pass  # Telemetry cannot suppress other post-response work.

    tasks.add_task(record)


def dashboard_stream_response(runtime: Any, text: str) -> StreamingResponse:
    """Stream the existing owner turn without a second call or client-owned scope."""
    queue: SimpleQueue[tuple[str, Any]] = SimpleQueue()
    tasks = BackgroundTasks()

    def run() -> None:
        turn = None
        stage = "respond"
        try:
            with silent_completion_scope(), stream_conversation_text(lambda delta: queue.put(("delta", delta))):
                turn, reply = runtime.dashboard_turn(text)
            if not isinstance(turn, ConversationTurn) or not isinstance(reply, GroundedReply):
                raise ValueError("owner conversation result is invalid")
            queue.put(("final", reply))
            stage = "after_response"
            runtime.after_response(turn, reply)
        except Exception as error:
            if stage == "respond":
                queue.put(("error", "provider_rate_limited" if isinstance(error, ConversationModelRateLimited) else None))
                obs_ledger = getattr(runtime, "_household_observation", None)
                if obs_ledger is not None:
                    try:
                        obs_ledger.record_runtime_fault(critical=False)
                    except Exception:
                        pass
            try:
                # dashboard_turn can fail before returning its server-bound turn.
                _record_stream_failure(error, turn if isinstance(turn, ConversationTurn) else None, stage)
            except Exception:
                pass  # The terminal stream record must survive a logging failure.

    def events() -> Iterator[bytes]:
        start = time.perf_counter()
        Thread(target=run, name="eva-owner-text-stream", daemon=True).start()
        while True:
            kind, value = queue.get()
            payload = ({"contract": "EvaTextDelta/v1", "text": value} if kind == "delta"
                       else grounded_reply_wire(value) if kind == "final"
                       else {"contract": "EvaTextStreamError/v1", **({"code": value} if value else {})})
            line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
            if kind == "final":
                schedule_reply_observation(tasks, runtime, value, start)
            yield line
            if kind != "delta":
                return

    return StreamingResponse(events(), background=tasks, media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no", "X-Eva-Input-Receipt": RECEIVED_INPUT_TEXT})


def conversation_stream_response(runtime: Any, turn: ConversationTurn,
                                 recent: tuple[RecentConversationMessage, ...], *, observe_room: Callable[[], str | None] | None = None) -> StreamingResponse:
    queue: SimpleQueue[tuple[str, Any]] = SimpleQueue()
    tasks = BackgroundTasks()

    def run() -> None:
        stage = "respond"
        try:
            with silent_completion_scope(), stream_conversation_text(lambda delta: queue.put(("delta", delta))):
                reply = runtime.respond(turn, recent)
            queue.put(("final", reply))
            stage = "after_response"
            runtime.after_response(turn, reply)
        except Exception as error:
            # Preserve the terminal contract even if the diagnostic sink fails.
            if stage == "respond":
                queue.put(("error", "provider_rate_limited" if isinstance(error, ConversationModelRateLimited) else None))
                obs_ledger = getattr(runtime, "_household_observation", None)
                if obs_ledger is not None:
                    try:
                        obs_ledger.record_runtime_fault(critical=False)
                    except Exception:
                        pass
            try:
                _record_stream_failure(error, turn, stage)
            except Exception:
                pass

    def events() -> Iterator[bytes]:
        start = time.perf_counter()
        Thread(target=run, name="eva-text-stream", daemon=True).start()
        while True:
            kind, value = queue.get()
            payload = ({"contract": "EvaTextDelta/v1", "text": value} if kind == "delta"
                       else grounded_reply_wire(value) if kind == "final"
                       else {"contract": "EvaTextStreamError/v1", **({"code": value} if value else {})})
            line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
            if kind == "final" and observe_room:
                schedule_reply_observation(tasks, runtime, value, start, room=observe_room)
            yield line
            if kind != "delta":
                return

    return StreamingResponse(events(), background=tasks, media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no",
                 "X-Eva-Input-Receipt": RECEIVED_INPUT_TEXT})


__all__ = [
    "DASHBOARD_CONVERSATION_HTML",
    "conversation_stream_response",
    "grounded_reply_wire",
]

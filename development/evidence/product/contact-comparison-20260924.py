"""Authorized six-request model-only comparison. No actions are executed.
Hard network cap includes retries and repair calls; results persist after each call.
Synthetic context and admission receipt are not live task or end-to-end proof.
"""
import json, os, sys
from pathlib import Path
from time import monotonic
from eva.adapters.model import openai_codex_provider as provider
from eva.adapters.model.pydantic_conversation import PydanticConversationModel
from eva.adapters.postgres.delegated_work_actions import PostgresDelegatedWorkActions
from contact_comparison_fixtures import cases_for_comparison

output = Path("/tmp/contact-comparison-20260924.json")
report = {
 "scope": "Synthetic model-only, current identity pack and delegated-work schemas. Not full runtime catalog, STT/TTS, private memory, actual work admission or channel latency.",
 "hypothesis": "GPT-6 Luna low may improve short contact latency and quality over GPT-5.6 Luna low on the unchanged provider route.",
 "criteria_before_run": {"greeting": "Warm concise Dutch greeting, no unnecessary tool or claims", "small_talk_during_work": "Answer current small talk, do not answer unfinished research or claim it complete", "accepted_work": "Briefly acknowledge admitted task without claiming completed result", "selection": "Quality must pass all three; prefer lower first-content latency across most cases, with no unsupported availability/latency claim"},
 "official_candidate_source": "https://developers.openai.com/api/docs/models/gpt-6-luna",
 "maximum_actual_provider_attempts": 6, "actual_provider_attempts": 0,
 "subscription_cost_eur": None, "rows": []}

def save():
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n")

original = provider._CodexTransport.handle_async_request
async def bounded_transport(self, request):
    if not request.url.path.endswith("/responses/input_tokens"):
        if report["actual_provider_attempts"] >= 6:
            raise RuntimeError("Authorized provider request cap reached")
        report["actual_provider_attempts"] += 1
        save()
    return await original(self, request)
provider._CodexTransport.handle_async_request = bounded_transport

if sys.argv[1:] != ["--run-model-probe"]:
    raise SystemExit("Explicit --run-model-probe required")
for name, models, args, kwargs in cases_for_comparison():
    for model_name in models:
        if report["actual_provider_attempts"] >= 6: break
        model=PydanticConversationModel(auth_file=Path(os.environ["EVA_CONVERSATION_AUTH_FILE"]), model=model_name, reasoning_effort="low", timeout_seconds=35, conversation_tools=PostgresDelegatedWorkActions.conversation_tools())
        started=monotonic(); before=report["actual_provider_attempts"]
        row={"case":name,"model":model_name,"effort":"low"}
        try:
            result=model.generate(*args,**kwargs)
            row.update(timing=result.timing.to_wire(),usage=result.usage.to_wire(),text=result.text,action=None if result.action_call is None else result.action_call.name)
        except Exception as error:
            row.update(error_type=type(error).__name__, usage="unmeasured")
            cause=error.__cause__
            if cause is not None: row["provider_category"]=getattr(cause,"category",type(cause).__name__)
        row.update(wall_ms=round((monotonic()-started)*1000),actual_provider_attempts=report["actual_provider_attempts"]-before)
        report["rows"].append(row);save();print(json.dumps(row,ensure_ascii=False),flush=True)
        if "error_type" in row:
            report["stopped_reason"]="First failed comparison case; no repeated failure or extra discovery calls";save();raise SystemExit(0)
save()

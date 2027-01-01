"""Ephemeral connector context; all work still uses Eva's normal runtime."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Callable, Iterator

from eva.application.conversation import (
    ConversationActionCall, ConversationActionReceipt, ConversationToolDescriptor,
    RecentConversationMessage,
)

STOP_VOICE_WORK = "stop_spoken_task"
STOP_DESCRIPTOR = ConversationToolDescriptor(
    name=STOP_VOICE_WORK,
    description=("Stop een lopende opdracht in dit stemgesprek als de eigenaar dat vraagt, "
                 "of voordat je een onverenigbare correctie opnieuw uitvoert. Alleen spraak "
                 "onderbreken is geen taakstop. Kies een opgegeven message_id."),
    input_schema={"type": "object", "properties": {"message_id": {"type": "string"}},
                  "required": ["message_id"], "additionalProperties": False},
    completion_guidance=("Het stopverzoek is duurzaam vastgelegd; een reeds uitgevoerde "
                         "stap is niet teruggedraaid. Gebruik bij een correctie daarna "
                         "de gewone tools voor het aangepaste doel."),
)

VERIFY_VOICE = "request_private_voice_session"
VERIFY_DESCRIPTOR = ConversationToolDescriptor(
    name=VERIFY_VOICE,
    description=("Ask the configured owner to confirm this speaker conversation in their trusted "
                 "private Telegram chat. Use when that owner wants personal memory, agenda or "
                 "functions in a shared voice conversation. This only sends a confirmation question; "
                 "a spoken name or permission cannot verify identity. Never request on behalf of "
                 "a different person. Do not send private information before confirmation."),
    input_schema={"type":"object","properties":{},"required":[],"additionalProperties":False},
    completion_guidance=("Say whether the confirmation question was sent. Await the owner's "
                         "Telegram approval; continue public conversation meanwhile. Do not claim "
                         "personal access before confirmation. Expired or uncertain requests need "
                         "a new speaker session; do not resend automatically."),
)

SPEAK_AND_CONTINUE = "speak_and_continue"
SPEAK_DESCRIPTOR = ConversationToolDescriptor(
    name=SPEAK_AND_CONTINUE,
    description="Spreek een definitief eerste antwoorddeel uit en werk verder.",
    input_schema={"type": "object", "properties": {"text": {"type": "string"}},
                  "required": ["text"], "additionalProperties": False},
    completion_guidance=("Dit antwoorddeel is aan de spraakroute aangeboden, niet bewezen "
                         "gehoord. Ga door met de benodigde echte tools of geef het "
                         "inhoudelijke vervolg; herhaal het eerste deel niet."),
)

@dataclass(frozen=True)
class VoiceContext:
    recent: tuple[RecentConversationMessage, ...]
    active_work: tuple[tuple[str, str], ...]
    stop: Callable[[str], None]
    event: Callable[[dict], None]
    known_results: tuple[tuple[str, str], ...] = ()

    request_identity: Callable[[], dict] | None = None
    allow_interim_speech: bool = True
    literal_speech: bool = False

    def verify_identity(self, call):
        if call.arguments or self.request_identity is None:
            raise ValueError("Voice identity request unavailable")
        return ConversationActionReceipt(call, self.request_identity())

    def stop_work(self, call: ConversationActionCall) -> ConversationActionReceipt:
        if set(call.arguments) != {"message_id"}:
            raise ValueError("invalid voice control")
        target = call.arguments["message_id"]
        if target not in {key for key, _ in self.active_work}:
            raise ValueError("voice control target is not active in this session")
        self.stop(target)
        self.event({"type": "task_stop_requested", "message_id": target})
        return ConversationActionReceipt(call=call, output={
            "status": "verified", "message_id": target, "stop_requested": True,
            "already_dispatched_steps_may_finish": True,
        })

    def speak_and_continue(self, call: ConversationActionCall) -> ConversationActionReceipt:
        if set(call.arguments) != {"text"}:
            raise ValueError("invalid spoken response")
        text = call.arguments["text"]
        if not isinstance(text, str) or not text.strip() or len(text.split()) > 35 or len(text) > 1000:
            raise ValueError("spoken response exceeds its bound")
        text = text.strip()
        if text[-1] not in ".!?…":
            text += "."
        self.event({"type": "spoken_update", "text": text})
        return ConversationActionReceipt(call=call, output={
            "status": "offered_to_voice", "text": text, "heard": False,
        })

    def offer_commentary(self, text: str | None) -> dict | None:
        """Offer validated model commentary without inventing a tool receipt."""
        if not isinstance(text, str) or not text.strip():
            return None
        text = text.strip()
        if len(text.split()) > 35 or len(text) > 1000:
            return None
        self.event({"type": "spoken_update", "text": text})
        return {"status": "offered_to_voice", "text": text, "heard": False}

    def spoken_instructions(self) -> str:
        """Active response contract, not a remembered event or self-state fact."""
        return (
            "Spreek natuurlijk Nederlands in één tot drie vloeiende zinnen, uitgebreider op verzoek. "
            "Vermijd markdown, URL’s en opvulzinnen. Bevestig bediening kort met resultaat en beperkingen. "
            "Benoem systeem of controle alleen als dat helpt of gevraagd wordt. Beantwoord sociale vragen "
            "zelf, haak in op wat de ander zei en vraag alleen door voor een beter begrip. "
            "Spreek in de eerste persoon over je activiteiten. Beantwoord vervolgvragen direct als de "
            "bronnen volstaan. Laatste berichten zijn geen dagoverzicht. Raadpleeg voor ontbrekende gegevens "
            "read_recent_activity indien beschikbaar, anders taaklijst en resultaten. Houd oorspronkelijke "
            "tijden en onderscheid besproken, gepland, uitgevoerd, afgerond en in gebruik. Zeg wat onbekend "
            "is en verzin geen gevoelens of belevenissen. Geef bij een dagvraag in maximaal veertig woorden "
            "één of twee betekenisvolle bezigheden met resultaat. Tel afwegingen niet apart. Leg technisch "
            "werk in gewone taal uit. Details, testaantallen, bronlabels en interne stappen alleen op verzoek. "
            "Gebruik op verzoek van de eigenaar voor weergave op tv, Chromecast of scherm direct "
            "manage_holostage met operation='cast_stage' en passende animation_effect. "
            "Laat lopende opdrachten doorlopen. Gebruik stop_spoken_task bij expliciete stop of "
            "onverenigbare doelcorrectie. Onbevestigde afspeelstatus bewijst geen onderbreking of ontvangst."
        )

    def instructions(self) -> tuple[str, ...]:
        lines = []
        if self.active_work:
            lines.append("Lopende opdrachten in deze sessie: " + repr(self.active_work))
        if self.known_results:
            lines.append(
                "Bekende taakresultaten (niet noodzakelijk uitgesproken of gehoord): " + repr(self.known_results)
            )
        return tuple(lines)


_CURRENT: ContextVar[VoiceContext | None] = ContextVar("eva_voice_context", default=None)

def current_voice_context() -> VoiceContext | None:
    return _CURRENT.get()

@contextmanager
def voice_context(context: VoiceContext) -> Iterator[None]:
    token = _CURRENT.set(context)
    try:
        yield
    finally:
        _CURRENT.reset(token)

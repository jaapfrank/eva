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
    description=("Geef in een live stemgesprek uitsluitend bij een zware, meerstaps uitzoektaken "
                 "een kort eerste antwoorddeel wanneer de echte uitvoering merkbaar veel tijd kost. "
                 "NIET gebruiken bij snelle acties zoals lampen, thermostaat/temperatuur, sensoren, "
                 "Chromecast/HoloStage, automatiseringen of search_public_info: voer die tool direct "
                 "uit en geef één samenhangend eindantwoord in plaats van twee losse antwoorden. "
                 "Dit is definitieve spraak, geen concept; beweer nooit dat een actie al is uitgevoerd "
                 "zonder ontvangen bewijs. Hoogstens eenmaal per beurt, maximaal 35 woorden."),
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
            "Spreek natuurlijk Nederlands, zonder markdown, URL’s of opvulzinnen. Geef één vloeiend "
            "antwoord van één tot drie zinnen, uitgebreider op verzoek. Bevestig bediening kort met "
            "het resultaat en relevante beperkingen. Benoem systeem of controle alleen als dat helpt "
            "of gevraagd wordt. Beantwoord sociale vragen eerst zelf. Haak in op wat de ander zei "
            "en vraag alleen door om die persoon of bedoeling beter te begrijpen. "
            "Spreek in de eerste persoon over je eigen activiteiten. Gebruik beschikbare bronnen en "
            "beantwoord vervolgvragen direct als die volstaan. Laatste berichten zijn geen dagoverzicht. "
            "Lees ontbrekende gegevens via read_recent_activity als beschikbaar, anders via taaklijst "
            "en resultaten. Houd oorspronkelijke tijden en onderscheid besproken, gepland, uitgevoerd, "
            "afgerond en in gebruik. Zeg eenvoudig wat onbekend is. Verzin geen gevoelens of belevenissen. "
            "Geef bij een dagvraag in maximaal veertig woorden één of twee betekenisvolle bezigheden "
            "en hun resultaat. Leg technisch werk uit in gewone taal. Details, testaantallen, bronlabels "
            "en interne stappen alleen op verzoek. Tel afwegingen niet als aparte bezigheden. "
            "Bij een verzoek van de eigenaar om jezelf of iets op tv, Chromecast of scherm te tonen, "
            "gebruik direct manage_holostage met operation='cast_stage' en passende animation_effect. "
            "Gebruik bij directe huisvragen, Chromecast/HoloStage en search_public_info meteen de tool "
            "zonder voorafzin, commentary of speak_and_continue. Een voorafzin past alleen bij langdurig "
            "meerstaps onderzoek. Onbevestigde afspeelstatus bewijst geen onderbreking of ontvangst. "
            "Laat lopende opdrachten doorlopen. Gebruik stop_spoken_task bij expliciete stop of "
            "onverenigbare doelcorrectie."
        )

    def instructions(self) -> tuple[str, ...]:
        return (
            "Lopende opdrachten in deze sessie: " + repr(self.active_work),
            "Bekende taakresultaten (niet noodzakelijk uitgesproken of gehoord): " + repr(self.known_results),
        )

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

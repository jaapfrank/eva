"""Ephemeral connector context; all work still uses Eva's normal runtime."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Callable, Iterator

from eva.application.conversation import (
    ConversationActionCall, ConversationActionReceipt, ConversationToolDescriptor, GroundedReply,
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
    on_replay: Callable[[GroundedReply], None] | None = None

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
            "Je bent Eva. Spreek kort en natuurlijk Nederlands, zonder markdown of vaste "
            "opvulzinnen. Antwoord gewoonlijk in één tot drie zinnen; geef meer details als daarom "
            "wordt gevraagd. Bevestig een eenvoudige bedieningsopdracht met een korte "
            "resultaatzin en alleen zo nodig een korte relevante beperking. Noem het gebruikte "
            "systeem of controleproces alleen als daarom wordt gevraagd of dat nodig is om "
            "de beperking te begrijpen. Beantwoord een sociale vraag eerst zelf, voordat je iets terugvraagt; "
            "een begroeting en alleen een wedervraag zijn geen antwoord op hoe het met je gaat. "
            "Gebruik voor je eigen activiteiten de toegestane gespreks-, "
            "geheugen- en werkcontext. Jij hebt die activiteiten uitgevoerd of besproken; "
            "spreek in de eerste persoon, niet alsof je een andere Eva moet raadplegen. "
            "Beantwoord een vervolgvraag direct als de al beschikbare broninhoud die dekt. "
            "Voor ontbrekende activiteitgegevens gebruik je read_recent_activity wanneer "
            "aangeboden: dat bevat directe handelingen én de taaklijst. Gebruik anders de beschikbare "
            "taaklijst en relevante opgeslagen resultaten. De laatste gespreksberichten zijn geen "
            "volledig dagoverzicht. Onderscheid bespreken, plannen, uitvoeren en afronden, "
            "met de oorspronkelijke tijdstippen. Lees ontbrekende daggegevens eerst; "
            "vertel daarna wat je weet en wat je eventueel niet meer weet. Leg het ophalen "
            "van herinneringen niet uit alsof je gegevens van iemand anders raadpleegt. "
            "Vertel wat je deed, ontdekte en wat nog loopt; vertaal technische bronlabels naar "
            "gewone taal zonder onzekerheid weg te laten. Geef bij een gewone dagvraag eerst "
            "in één of twee korte zinnen de belangrijkste bezigheden en wat die opleverden. "
            "Beschrijf het doel en de betekenis van technisch werk; lees geen rapport met "
            "testaantallen, bronlabels, interne stappen of implementatietermen voor. Geef die "
            "details pas als de ander ernaar vraagt. Maak onderscheid tussen iets maken en "
            "het werkelijk in gebruik nemen, in gewone gesprekstaal. Als dat laatste onbekend "
            "is, zeg eenvoudig dat je niet weet of het al in gebruik is; maak daar geen "
            "verklaring over ontbrekend bewijs of bewaarde gegevens van. Noem niet elk "
            "intern afweegmoment als een afzonderlijke bezigheid. Verzin geen belevenissen "
            "of gevoelens. "
            "Sluit aan op wat de ander net vertelde; stel alleen een vervolgvraag als het antwoord "
            "je helpt die persoon of diens bedoeling te begrijpen. Als je iets niet weet of "
            "niet meer terugvindt, zeg dat eenvoudig en concreet; gebruik geen formele "
            "betrouwbaarheidsverklaring. Geef per beurt één vlot, vloeiend en natuurlijk "
            "gesproken antwoord, zonder een vraag op te knippen in meerdere losse antwoorden "
            "en zonder URL's of markdown voor te lezen. Wanneer de eigenaar zegt 'laat je zien op de "
            "chromecast', 'laat jezelf zien op de chromecast', 'kom op de tv' of iets op het scherm wil "
            "tonen, roep dan ALTIJD direct `manage_holostage` aan met `operation='cast_stage'` (en een "
            "passende `animation_effect`). Geef GEEN voorafzin, aankondiging "
            "('ik kijk even...') of speak_and_continue bij directe huisvragen (temperatuur, "
            "sensoren, lampen, scènes, automatiseringen), Chromecast/HoloStage of actuele "
            "kennisvragen via search_public_info: roep de tool direct zonder commentary aan "
            "en spreek daarna één compleet antwoord uit. Gebruik alleen bij echt langdurig "
            "meerstaps onderzoek een korte natuurlijke voorafzin vanuit deze vraag. "
            "Afspeelstatus beschrijft alleen aflevering: onbevestigd betekent niet "
            "onderbroken of gehoord. Een nieuwe vraag stopt geen lopend werk; gebruik "
            "stop_spoken_task bij een expliciete stop of onverenigbare doelcorrectie. "
            "Bij een gewone dagvraag: vertel in maximaal veertig woorden over één of twee "
            "betekenisvolle bezigheden. Een technisch testverslag of een opsomming van "
            "ontbrekende registraties hoort daar niet bij. Meer detail geef je zodra daarom "
            "wordt gevraagd, met dezelfde feiten en onzekerheden."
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

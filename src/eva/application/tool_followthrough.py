"""Reconsider an unsupported access denial or a premature answer after tool discovery."""
from __future__ import annotations

import re
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace

from eva.application.background_execution import background_execution_namespace
from eva.application.conversation import ConversationModelResult
from eva.application.tool_discovery import (
    DISCOVERY_GUIDANCE,
    INVENTORY_MARKER,
    discovery_only,
    inventory_answer,
)

# This detects a draft about Eva's own access. It never interprets a user
# command, selects an effect or grants access to a service.
_DENIAL = re.compile(
    r"^(?:(?:sorry|helaas|nee)[,!. ]+)?(?:ik heb (?:hier |nu |nog |zelf |momenteel )*geen "
    r"(?:directe? )?(?:toegang|koppeling|tool|verbinding)|"
    r"ik kan (?:hier |nu |zelf |momenteel )*niet (?:bij|inloggen|verbinden|zien|uitlezen|ophalen)|"
    r"ik kan [^?.!\n]{1,90} niet (?:openen|bereiken|ophalen|uitlezen|raadplegen|bekijken|uitvoeren)|"
    r"i (?:do not|don['’]t) have (?:direct )?access|i (?:cannot|can['’]t) access)\b", re.IGNORECASE)
_EXPLAIN = re.compile(
    r"\b(?:alleen (?:maar )?(?:uitleg(?:gen)?|beschrijven|vertellen|een voorbeeld)|"
    r"(?:nog )?(?:niets|niks) (?:uitvoeren|aanpassen|doen|opstarten|starten|koppelen|wijzigen)|"
    r"(?:nog |nu )?niet (?:uitvoeren|starten|opstarten|koppelen|beginnen)|"
    r"zonder (?:iets )?(?:uit te voeren|te starten|te wijzigen)|"
    r"just explain|do (?:nothing|not (?:start|run|execute)))\b", re.IGNORECASE)
_QUESTION = re.compile(r"(?:welk[e]?|waar(?:mee|voor|van|op|in)?|wie|wat|wanneer|hoeveel|"
                       r"which|what|whose|when)\s+[^!?\n.;,]{1,214}\?", re.IGNORECASE)
_LEADS = ("ik kan ", "ik heb ", "sorry", "helaas", "nee", "i can", "i don", "i do ")


@contextmanager
def _hold_draft(sink_var, parts_var):
    """Keep a possible access denial private. Ordinary prose streams immediately."""
    sink, parts = sink_var.get(), parts_var.get()
    buffered = []
    released = False

    def emit(chunk):
        nonlocal released
        if not released:
            buffered.append(chunk)
            chunk = "".join(buffered)
            prefix = chunk.lstrip().casefold()
            if len(prefix) < 200 and any(lead.startswith(prefix) or prefix.startswith(lead) for lead in _LEADS):
                return
            if _DENIAL.match(prefix[:200]):
                return
            released = True
            buffered.clear()
        if parts is not None:
            parts.append(chunk)
        sink(chunk)

    from eva.application.conversation import stream_conversation_text
    with stream_conversation_text(emit):
        yield
    if buffered and not _DENIAL.match("".join(buffered).strip()[:200]):
        released = True
        emit("".join(buffered))


_RECHECK = (
    "Een eerdere aanname over je toegang is nog niet gecontroleerd. Beoordeel de oorspronkelijke vraag. "
    "Alleen als een hulpmiddel nodig is, zoek met discover_tools op enkele zakelijke trefwoorden, zonder "
    "persoonsgegevens. Respecteer toestemming, beveiliging en afwijzingen. Een vraag over mogelijkheden "
    "geeft geen toestemming om werk te starten. Antwoord direct als er geen actie nodig is."
)
_CHECK = (
    "Je hebt alleen hulpmiddelen gevonden. Controleer het oorspronkelijke doel opnieuw. "
    "Als er uitvoering is gevraagd, kies nu een nog toegestane vervolgstap en controleer de uitkomst. "
    "Zoek niet opnieuw naar hetzelfde. Een beschrijving is geen uitvoeringsbewijs."
)
_DETAIL = (
    " Ontbreekt er één onmisbaar gegeven of een keuze van de gebruiker, stel dan alleen de korte "
    "verduidelijkingsvraag zonder een uitvoering te suggereren. Ga bij uitleg, een voorbeeld of een "
    "vraag naar mogelijkheden nooit over tot uitvoering."
)


@dataclass
class ToolReview:
    """One private turn only. Never replay a previous call or save a model draft."""
    enabled: bool
    explain: bool = False
    denied: bool = False
    checked: bool = False
    listing: bool = False

    @classmethod
    def for_turn(cls, turn, *, private):
        active = bool(private and turn.audience.kind == "private_person"
                        and turn.audience.principal_id == turn.principal_id
                        and turn.conversation_id.startswith(("dashboard:", "telegram:"))
                        and not turn.conversation_id.startswith("telegram:-")
                        and turn.project_id is None and turn.media_context is None
                        and turn.observation_binding is None and turn.reply_context is None
                        and background_execution_namespace(turn) is None)
        return cls(active, active and bool(_EXPLAIN.search(turn.text)))

    def authorized(self, names: tuple[str, ...]) -> tuple[str, ...]:
        if self.explain:
            return tuple(name for name in names if name in {"discover_tools", "find_codex_sessions"})
        return names

    def stream(self, sink_var, parts_var, completed, names):
        if (self.enabled and not self.denied and completed is None and "discover_tools" in names
                and sink_var.get() is not None):
            return _hold_draft(sink_var, parts_var)
        return nullcontext()

    def instructions(self, completed, receipts) -> tuple[str, ...]:
        self.listing = bool(self.enabled and receipts and completed is receipts[-1]
                            and discovery_only(receipts))
        if self.listing and self.explain:
            return ("Je mag alleen uitleg geven. Als de gebruiker een lijst vroeg, antwoord met exact "
                    + INVENTORY_MARKER + ". Voer geen handelingen uit.",)
        if self.listing:
            return ((_CHECK,) if self.checked else ()) + (DISCOVERY_GUIDANCE + _DETAIL,)
        if self.denied and completed is None:
            return (_RECHECK,)
        return ()

    def assess(self, draft: ConversationModelResult, completed, receipts, available, *,
               published: int) -> ConversationModelResult | None:
        """Return None only for a bounded new decision, never to repeat an effect."""
        text = (draft.text or "").strip()
        if (self.enabled and not self.denied and not published and not receipts and completed is None
                and "discover_tools" in available and _DENIAL.match(text[:200])):
            self.denied = True
            return None
        if not self.listing:
            if self.enabled and INVENTORY_MARKER in text:
                return replace(draft, text=text.replace(INVENTORY_MARKER, "").strip()
                               or "Welke mogelijkheden wil je bekijken?")
            return draft
        if text == INVENTORY_MARKER:
            answer = inventory_answer(receipts)
            if answer is not None:
                return replace(draft, text=answer)
        if _QUESTION.fullmatch(text) and INVENTORY_MARKER not in text:
            return draft
        if self.explain:
            return replace(draft, text=inventory_answer(receipts) or
                           "Ik heb alleen gekeken welke mogelijkheden er zijn. Er is niets gestart.")
        if not self.checked and available:
            self.checked = True
            return None
        # A second unsupported claim cannot be published as a completed action.
        answer = inventory_answer(receipts)
        return replace(draft, text=(answer + " " if answer else "") +
                       "Ik heb alleen de mogelijkheden bekeken. De uitvoering is nog niet bevestigd.")

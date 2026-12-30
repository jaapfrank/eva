"""Reconsider an unsupported access denial or a premature answer after tool discovery."""
from __future__ import annotations

import re
from contextlib import contextmanager

from eva.application.action_claims import CHANGE_LEADS, PROMISE_LEADS, change_claim, commitment
from eva.application.task_runtime import engine

ToolReview = engine().ToolReview


# This detects a draft about Eva's own access. It never interprets a user
# command, selects an effect or grants access to a service.
_DENIAL = re.compile(
    r"^(?:(?:sorry|helaas|nee)[,!. ]+)?(?:ik heb (?:hier |nu |nog |zelf |momenteel )*geen "
    r"(?:directe? |passende |geschikte )?(?:toegang|koppeling|tool|verbinding|vaardigheid|hulpmiddel)|"
    r"(?:(?:dat|dit) kan ik|ik kan (?:dit|dat)) (?:hier |nog |zelf |nu )*niet(?=[.!]|$| (?:uitvoeren|berekenen|maken)\b)|"
    r"ik kan (?:hier |nu |zelf |momenteel )*niet (?:bij|inloggen|verbinden|zien|uitlezen|ophalen)|"
    r"ik kan (?:[^?.!\n]{1,90} )?(?:niet|geen) (?:[^?.!\n]{1,80} )?"
    r"(?:openen|bereiken|ophalen|uitlezen|raadplegen|bekijken|inzien|uitvoeren|berekenen|bedienen|afspelen|tonen|maken)|"
    r"(?:ik mag (?:[^.!?\n]{1,90} )?|(?:dit|dat) mag ik (?:hier |nu )*)niet "
    r"(?:zeggen|vertellen|delen|tonen|voorlezen|laten zien|ophalen|inzien|bekijken|raadplegen|uitlezen)|"
    r"ik kan (?:er|daar|hier) (?:nu |even |zelf |momenteel )*niet bij|"
    r"i (?:do not|don['’]t) have (?:direct )?access|i (?:cannot|can['’]t) access)\b", re.IGNORECASE)
_EXPLAIN = re.compile(
    r"\b(?:alleen (?:maar )?(?:uitleg(?:gen)?|beschrijven|vertellen|een voorbeeld)|"
    r"(?:nog )?(?:niets|niks) (?:uitvoeren|aanpassen|doen|opstarten|starten|koppelen|wijzigen)|"
    r"(?:nog |nu )?niet (?:uitvoeren|starten|opstarten|koppelen|beginnen)|"
    r"zonder (?:iets )?(?:uit te voeren|te starten|te wijzigen)|"
    r"just explain|do (?:nothing|not (?:start|run|execute)))\b", re.IGNORECASE)
_QUESTION = re.compile(r"(?:welk[e]?|waar(?:mee|voor|van|op|in)?|wie|wat|wanneer|hoeveel|"
                       r"which|what|whose|when)\s+[^!?\n.;,]{1,214}\?", re.IGNORECASE)
_LEADS = ("ik mag ", "dat mag ik ", "dit mag ik ", "ik kan ", "ik heb ", "dat kan ik ", "dit kan ik ", "sorry", "helaas", "nee", "i can", "i don", "i do ")


_ELSE = re.compile(r"\b(?:anders|zo niet|otherwise)[,:\s]+$", re.I)
_CONDITION = re.compile(r"\b(?:als|indien|zodra|wanneer|alleen bij|if|when)\b", re.I)


def _explanation_only(text: str) -> bool:
    """Do not turn the inactive branch of a condition into a global prohibition."""
    for match in _EXPLAIN.finditer(text):
        before = text[:match.start()]
        if (match[0].casefold() in {"niets doen", "niks doen", "do nothing"}
                and _ELSE.search(before) and _CONDITION.search(before)):
            continue
        return True
    return False


@contextmanager
def _hold_draft(sink_var, parts_var, denials, promises, after_read, changes):
    """Keep a possible access denial or bare work claim private until review."""
    leads = (_LEADS if denials else ()) + (PROMISE_LEADS if promises else ())
    if changes:
        leads += CHANGE_LEADS + PROMISE_LEADS
    sink, parts = sink_var.get(), parts_var.get()
    pending = engine().DraftStream(leads, after_read, changes)
    denial = _DENIAL.match if denials else None

    def publish(chunk):
        if parts is not None:
            parts.append(chunk)
        sink(chunk)

    def emit(chunk):
        for part in pending.feed(chunk, denial):
            publish(part)

    from eva.application.conversation import stream_conversation_text
    with stream_conversation_text(emit):
        yield
    buffered = pending.finish()
    text = buffered.strip()
    if buffered and not (denials and _DENIAL.match(text[:200]) or changes and change_claim(text)
                         or promises and commitment(text, after_read=after_read)):
        publish(buffered)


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

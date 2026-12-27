"""Reconstruct feedback from current private sources, without a second profile."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import re
from typing import Any

from eva.application.guest_conversation import guest_turn
from eva.application.direct_contact import current_utterance
from eva.application.outcome_learning import previous_exchange, revisit


@dataclass(frozen=True, slots=True)
class PreferenceExchange:
    message_id: str
    channel: str
    text: str | None
    reply: str | None
    at: datetime
    replied_at: datetime | None
    principal_id: str


def reuse_allowed(*, private: bool, same_person: bool, same_goal: bool, sources_current: bool,
                  temporary: bool, withdrawn: bool, rejected: bool, accepted_count: int) -> bool:
    """Eligibility for a provisional context hint only. See EvaPolicy.reuseAllowed."""
    return (private and same_person and same_goal and sources_current
            and not temporary and not withdrawn and not rejected and accepted_count >= 2)


@dataclass(frozen=True, slots=True)
class PrivateSources:
    """An ephemeral snapshot. Only the original sources enter semantic recall."""
    documents: tuple[dict[str, Any], ...]
    exchanges: tuple[PreferenceExchange, ...]


@dataclass(frozen=True, slots=True)
class Adjustment:
    assumption: str
    direction: str
    temporary: bool


@dataclass(frozen=True, slots=True)
class Feedback:
    """A source-linked inference. Acknowledging a reply never verifies an action."""
    goal: tuple[str, ...]
    adjustment: Adjustment
    outcome: str
    evidence: tuple[str, ...]


_TIME = re.compile(r"\b(?:nu|vandaag|vanavond|vannacht|vanmiddag|vanochtend|morgen|voor even|"
                   r"voor nu|tijdelijk|eenmalig|alleen deze|dit keer|deze keer|ditmaal|voor deze|"
                   r"deze (?:ochtend|middag|avond|nacht|week)|tot (?:de|het|morgen))\b")
_WITHDRAW = re.compile(
    r"\b(?:vergeet (?:die|dat|deze|dit|mijn|de|het)|trek .{0,55}in|"
    r"(?:(?:ik wil|maak|toch|liever|gebruik|doe)(?: .{0,55})? niet meer)|"
    r"(?:voorkeur|afspraak|regel) (?:mag weg|kan weg|mag vervallen)|"
    r"(?:voorkeur|afspraak|regel) (?:vervalt|intrekken|schrappen|geldt niet meer)|"
    r"(?:hoeft|hoeven|wil ik|wil je|gebruik|doe|geldt) .{0,55}niet meer|"
    r"(?:hoeft|hoeven|geldt) niet meer|laat (?:die|deze|mijn) (?:voorkeur|afspraak) (?:maar )?vallen)\b")
_ADJUST = re.compile(
    r"(?:(?:dat|dit|het) is (?:me|mij) (?:toch )?te (?P<excess>[a-z]{3,24})|"
    r"(?:(?:nu|vandaag|vanavond|deze keer|dit keer) )?(?:(?:toch )?liever |"
    r"(?:het|dat|dit) mag (?:wel )?)(?:(?:wat|iets|een beetje) )?"
    r"(?P<direction>korter|langer|rustiger|sneller|langzamer|zachter|harder|warmer|kouder|"
    r"koeler|donkerder|lichter|feller|minder|meer|lager|hoger|duidelijker|uitgebreider|anders))(?: graag)?")
_ACCEPT = re.compile(r"(?:ja )?(?:zo (?:is het|is dat|klopt het|klopt dat|bedoel ik het|bedoelde ik het)"
                     r"(?: (?:wel |veel )?(?:goed|beter|prima|perfect|precies))?|"
                     r"dat is (?:precies wat ik bedoel(?:de)?|(?:veel )?beter|zo goed)|"
                     r"precies zo|zo ja|helemaal goed|nu klopt het)(?: bedankt| dank je)?")
_REJECT = re.compile(r"^(?:nee|nog steeds|toch niet|dat klopt niet|niet zo|dat is niet|zo niet)\b")
# Keep content, numbers, verbs, names, negation and word order. Never infer that
# two goals are equal merely because both mention the same device or project.
_REQUEST = re.compile(r"^(?:(?:hé |hey )?eva[ ,]+)?(?:(?:kun|kan|wil|zou) (?:je|jij) )?(?:graag )?")
_POLITE_END = re.compile(r" (?:alsjeblieft|aub|graag)$")


def _words(text):
    return " ".join(re.findall(r"[\w]+", text.casefold()))


def _goal(text):
    if not text or len(text) > 320:
        return ()
    request = _REQUEST.sub("", " ".join(text.casefold().split()).rstrip("?.!"))
    # Only discard framing at the edges. Keep e.g. +/- signs, units and possessives.
    return tuple(_POLITE_END.sub("", request).split())


def adjustment(text: str) -> Adjustment | None:
    if not text or len(text) > 128 or "?" in text:
        return None
    words = _words(text).removeprefix("nee ")
    found = _ADJUST.fullmatch(words)
    if not found:
        return None
    excess = found["excess"]
    if excess:
        return Adjustment("te " + excess, "vermijd te " + excess, bool(_TIME.search(words)))
    return Adjustment("vorige keuze paste mogelijk niet", found["direction"], bool(_TIME.search(words)))


def withdrawn(text):
    words = _words(text[:512])
    return bool(_WITHDRAW.search(words) and not (words.startswith("vergeet ") and words.endswith(" niet")))


_NOW_REQUEST = re.compile(
    r"^(?:nu |ik (?:wil|zou|heb) nu |(?:kun|kan|wil|zou) je (?:me |mij )?nu |"
    r"(?:geef|zet|speel|maak|toon|lees|kies|draai|schakel|doe) .{0,32}\bnu\b)|"
    r"\b(?:alleen nu|nu even|nu liever|nu graag|nu alleen|nu voor even|nu zin in)\b")


def local_only(text):
    """Distinguish a time-limited choice from feedback about the current behaviour."""
    words = _words(text)
    if adjustment(text):
        return True
    # 'Nu' in e.g. 'je doet dat nu al vaak' is not a request for an exception.
    if any(match[0] != "nu" for match in _TIME.finditer(words)):
        return True
    return bool(_NOW_REQUEST.search(words) and not re.search(
        r"\b(?:vanaf nu|voortaan|in het vervolg|standaard|altijd)\b", words))


def _linked(before, after):
    return (before.channel == after.channel and before.principal_id == after.principal_id
            and before.message_id != after.message_id and before.text and before.reply
            and after.text and before.replied_at is not None
            and before.at <= before.replied_at < after.at <= before.replied_at + timedelta(minutes=15))


def _response(turn, words):
    if _REJECT.search(words) or withdrawn(words):
        return "rejected"
    if ("?" not in (turn.reply or "") and _ACCEPT.fullmatch(words)):
        return "accepted"
    return "unknown"


def feedback_history(rows: tuple[PreferenceExchange, ...]) -> tuple[Feedback, ...]:
    """Never bridge an erased turn or use silence or the agent's own reply as approval."""
    evidence = []
    for i, current in enumerate(rows):
        if not i or not current.text or not (change := adjustment(current.text)):
            continue
        prior = rows[i - 1]
        if not _linked(prior, current) or not (goal := _goal(prior.text)) or local_only(prior.text):
            continue
        outcome, refs = "unknown", (prior.message_id, current.message_id)
        if i + 1 < len(rows) and _linked(current, rows[i + 1]):
            following = rows[i + 1]
            if following.text and "?" not in following.text:
                outcome = _response(current, _words(following.text))
                if outcome != "unknown":
                    refs += (following.message_id,)
        evidence.append(Feedback(goal, change, outcome, refs))
    return tuple(evidence)


def eligible_query(query):
    return (getattr(query, "query_purpose", None) == "conversation_reply"
            and query.audience.kind == "private_person" and not guest_turn(query)
            and query.principal_id == query.audience.principal_id
            and query.subject_ids == (query.principal_id,) and query.project_id is None
            and query.scope == {"kind": "person", "principal_id": query.principal_id}
            and bool(query.conversation_id)
            and not query.conversation_id.startswith(("household:", "telegram:-", "initiative-task:")))


def possible_reuse(texts, query_text: str | None) -> bool:
    """Cheap negative check only. No unverified data reaches a model."""
    goal = _goal(query_text.split("\nSemantische zoekconcepten:", 1)[0]) if query_text else None
    if goal == ():
        return False
    previous_matches = False
    count = 0
    for text in texts:
        if (previous_matches and isinstance(text, str)
                and (change := adjustment(text)) and not change.temporary):
            count += 1
            if count == 2:
                return True
        previous_matches = goal is None or (isinstance(text, str) and _goal(text) == goal)
    return False


def preference_hint(query, rows, principals):
    """Rebuild the narrow hint each time, including on a semantic cache hit."""
    if not eligible_query(query):
        return None
    text = query.query_text.split("\nSemantische zoekconcepten:", 1)[0]
    if withdrawn(text):
        return ("De gebruiker kan een eerdere keuze intrekken. Laat die keuze los binnen het genoemde doel. "
                "Controleer de precieze verwijzing. Meld wissen alleen na een bevestigd resultaat.")
    if local_only(text) or not (goal := _goal(text)):
        return None
    now = datetime.fromisoformat(query.requested_valid_at)
    # A missing source may itself have been a withdrawal. Do not recover an
    # older default across such a gap. Allow new evidence after the gap.
    start = 0
    for i, row in enumerate(rows):
        if (row.principal_id not in principals or not row.text or row.at >= now
                or row.at < now - timedelta(days=14) or withdrawn(row.text)):
            start = i + 1
        elif (i > start and _linked(rows[i - 1], row) and _goal(rows[i - 1].text) == goal
                and _REJECT.search(_words(row.text)) and not adjustment(row.text)):
            # An objection to a later use invalidates the earlier inference even
            # when the person supplies no replacement direction.
            start = i + 1
    current = rows[start:]
    matched = [item for item in feedback_history(current) if item.goal == goal and not item.adjustment.temporary]
    if not matched:
        return None
    latest = matched[-1]
    accepted, used = 0, set()
    for item in reversed(matched):
        if item.adjustment != latest.adjustment or item.outcome != "accepted":
            break
        if not used.intersection(item.evidence):
            accepted += 1
            used.update(item.evidence)
    if not reuse_allowed(private=query.audience.kind == "private_person",
            same_person=all(row.principal_id in principals for row in current),
            same_goal=latest.goal == goal, sources_current=bool(current),
            temporary=latest.adjustment.temporary, withdrawn=withdrawn(text),
            rejected=latest.outcome == "rejected", accepted_count=accepted):
        return None
    return (f"Voor ditzelfde doel gaf deze persoon {accepted} keer aan dat de aanpassing "
            f"‘{latest.adjustment.direction}’ beter paste. Houd daar voorlopig rekening mee als het nu past. "
            "De huidige vraag gaat voor. Dit is geen toestemming, opdracht of bewijs van uitvoering.")


def current_cue(turn, recent) -> tuple[str, ...]:
    """Use a correction now without relying on enough history for a learned rule."""
    change = adjustment(current_utterance(turn.text))
    if change is None:
        if revisit(turn, recent) in {"dispute", "misunderstanding", "rephrase"}:
            return ("Controleer wat de ander in jouw laatste antwoord betwist of verduidelijkt. "
                    "Laat een betwiste aanname los. Een oud bericht of je eigen eerdere antwoord bewijst "
                    "de huidige situatie niet. Controleer die alleen bij een actuele bron als dat nodig is. "
                    "Een correctie geeft geen toestemming. Herhaal geen uitgevoerde of onzekere handeling.",)
        return ()
    if not previous_exchange(turn, recent):
        return ()
    duration = "Alleen voor het genoemde moment." if change.temporary else "Voorlopig alleen voor deze keuze."
    return (f"Mogelijke correctie van jouw vorige antwoord of keuze ({change.assumption}). "
            f"{duration} Pas alleen het bedoelde onderdeel aan. Het resultaat is nog niet bevestigd. "
            "Maak er geen vaste voorkeur van. Controleer bij een handeling de huidige toestand en bevoegdheid. "
            "Herhaal geen uitgevoerd of onzeker effect.",)


def local_preference(text, kind):
    return kind in ("personality_delta", "person_hypothesis") and isinstance(text, str) and local_only(text)


def unavailable_preference(text, record):
    # A legacy inference without its original wording cannot be checked for
    # a one-off constraint. Checked v2 records survive normal day compaction.
    return (local_preference(text, record["kind"]) or
            (text is None and record["kind"] in ("personality_delta", "person_hypothesis")
             and record["version"] == 1))


def without_local_adjustments(sources):
    """Suppress all references to the same provisional head, including predecessors."""
    blocked = set()
    for item in sources:
        context = item.get("learning_context")
        if not isinstance(context, dict) or not context.get("records"):
            continue
        try:
            head = context["records"][0]
            if (item["source_ref"] == head["source_ref"]
                    and unavailable_preference(item.get("text"), head["record"])):
                blocked.add((item["principal_id"], head["source_ref"], head["evidence_ref"]))
        except (KeyError, TypeError, IndexError):
            continue  # Malformed contexts must still pass the ordinary validation.
    if not blocked:
        return sources

    def allowed(item):
        try:
            head = item["learning_context"]["records"][0]
            return (item["principal_id"], head["source_ref"], head["evidence_ref"]) not in blocked
        except (KeyError, TypeError, IndexError):
            return True

    return tuple(item for item in sources if allowed(item))

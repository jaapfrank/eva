"""Induce bounded decision rules from typed results. Never execute learned text."""
from __future__ import annotations

from dataclasses import dataclass
import re

from eva.application.direct_contact import _SPEAKER
from eva.application.task_runtime import engine

# Shared, fixed patterns for PostgreSQL and the current private turn. These
# denote a request to revisit context, never consent, facts or a proven error.
# Match only at the start of the utterance. The optional display label
# carries no authority and cannot select a speaker or a previous turn.
_START = rf"^(?:{_SPEAKER.pattern})?(?:nee[, .!]+)?"
_END = r"(?:[ ,.!?]|$)"
REVISIT = {
    "rephrase": _START + r"ik (zei|bedoel|bedoelde|vroeg)" + _END,
    "dispute": (_START + r"(?:(?:dat |dit |het )?(?:klopt (?:echt )?niet|is onjuist|is fout|"
                r"is (?:helemaal )?niet (?:waar|zo)|werkt niet)|"
                r"(?:er (?:is|was|ligt|lag|staat|stond|zit|loopt|zijn|waren|liggen|staan)|"
                r"[, ]*(?:en )?(?:daarbij|bovendien|toch|daar|hier) (?:was|is|lag|ligt|stond|staat) er) "
                r"(?:(?:hier|daar|nu|toch|echt|helemaal) ){0,3}(?:geen|niemand|niets|niks))" + _END),
    "misunderstanding": (_START + r"(?:(?:je|jij) (?:begrijpt|snapt|hoort|verstaat) (?:me|mij|het) "
                          r"(?:(?:weer|nog steeds|helemaal) )?(?:niet|verkeerd)|"
                          r"(?:(?:je hebt|jij hebt) (?:me|mij|het|dat) (?:weer )?)?"
                          r"(?:(?:verkeerd|niet goed) (?:begrepen|gehoord|verstaan)|misverstaan)|"
                          r"dat (?:zei|bedoelde) ik niet)" + _END),
    "adjustment": (_START + r"((dat|dit|het) is (me|mij) (toch )?te [a-z]+|"
                   r"((nu|vandaag|vanavond|deze keer|dit keer) (toch )?liever |"
                   r"(dat|dit|het) mag (wel )?)(wat|iets|een beetje) ([a-z]+er|anders))( |,|[.?!]|$)"),
}
FAILURE_FIELDS = ("ok", "success", "isError", "status", "returncode", *REVISIT)


def previous_exchange(turn, recent):
    """Only the last intact pair from the current, already scoped journal."""
    return engine().previous_exchange(turn, recent)


def clarification_signal(text: str) -> str | None:
    """A phrasing cue alone. Linking a correction also requires an intact exchange."""
    return next((key for key, pattern in REVISIT.items()
                 if re.search(pattern, text.strip(" "), re.I)), None)


def revisit(turn, recent):
    signal = clarification_signal(turn.text)
    return signal if signal and previous_exchange(turn, recent) else None


CATALOG = frozenset({"discover_tools", "discover_connector_tools", "manage_connected_services",
                     "discover_network_and_vault", "list_reusable_procedures"})


def negative_fields(result):
    return engine().service_fields(result) or ()


def receipt_failures(receipt):
    return engine().receipt_failures(receipt)


def only_discovery(receipt):
    return engine().only_discovery(receipt, CATALOG)


@dataclass(frozen=True)
class Case:
    # Feature values are a field name or two small counters, never provider text.
    kind: str
    negative: bool
    fields: tuple[str, ...] = ()
    calls: int = 0
    limit: int = 0
    # Local replay ordinal only. Keep all receipts of one request on the same side.
    group: int | None = None


def service_case(data):
    """Only unambiguous service assertions provide labels. Ignore arbitrary JSON data."""
    fields = engine().service_fields(data)
    return None if fields is None else Case("service", bool(fields), fields)


def predict(case, policy):
    return engine().outcome_predict(case, policy)


def empty():
    return {"fields": [], "pressure": []}


def valid(policy):
    return engine().outcome_valid(policy, FAILURE_FIELDS)


def evolve(cases, reference) -> tuple[dict, int, int]:
    return engine().outcome_evolve(cases, reference, FAILURE_FIELDS)


def validated_evolution(cases, reference):
    return engine().outcome_validate(cases, reference, FAILURE_FIELDS)

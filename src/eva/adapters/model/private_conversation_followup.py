"""One optional, low-urgency thought about an admitted private exchange."""

from typing import Any

from eva.adapters.local_tokenizer import native_text

ORIENTATION_GUIDANCE = (
    " private_orientation_context onderscheidt een werkelijk gekozen vervolgmoment "
    "of nieuwe bronuitkomst van open_orientation. Bij open_orientation is het "
    "verleden een geschiedenis om van te leren, geen opdracht om de laatste "
    "afgeronde vraag opnieuw te beoordelen. Zichtbare afgeronde of geblokkeerde "
    "projecten kiezen geen actueel doel voor jou. Alleen concluderen dat een "
    "afgerond onderzoek geen herhaling nodig heeft, beoordeelt nog niet welke "
    "andere informatie, mogelijkheid of ontwikkeling nu zinvol kan zijn. "
    "Oriënteer je dan breder vanuit jouw rol als huisgenoot en de beschikbare "
    "kennis, of onderzoek een concreet ontbrekend inzicht met de bestaande "
    "toegelaten middelen. Oude proefvoorwaarden en assistentinstellingen zijn "
    "geen volledig beeld van het gezinsleven. De selectie blijft onvolledig; "
    "verzin geen bewonerswens of behoefte. Een onderbouwde pauze blijft geldig, "
    "zonder verplichte taak, bronkeuze of bericht. Bij chosen_attention, "
    "pending_attention of source_followup behoud je juist de oorspronkelijke "
    "bronvraag en voortgang; een nog niet vervallen moment is geen reden voor "
    "tussentijds herhaalonderzoek. "
)


def followup_instructions(name: str, character: str, contact_allowed: bool, *, revisit=False) -> str:
    return native_text().review_followup(name, character, contact_allowed, revisit)


def _clock_context(context):
    return native_text().review_clock_context(context)


def allowed_followup(arguments: dict[str, Any], contact_allowed: bool, *, context=None, revisit=False) -> bool:
    return native_text().review_followup_allowed(arguments, contact_allowed, context, revisit)


def prepare_followup(body: dict[str, Any], name: str, character: str, contact_allowed: bool,
                     context: dict | None, *, revisit=False) -> None:
    """Expose the current exchange and only its bounded, verified context."""
    native_text().review_prepare_followup(body, name, character, contact_allowed, context, revisit)


def prepare_family_contact(body, name, character, context, *, revisit=False):
    native_text().review_prepare_family(body, name, character, context, revisit)

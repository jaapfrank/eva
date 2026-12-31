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
    return native_text().review_clock(context)


def allowed_followup(arguments: dict[str, Any], contact_allowed: bool, *, context=None, revisit=False) -> bool:
    return native_text().review_allowed(arguments, contact_allowed, context, revisit)


def _limit_followup_tools(body, *, may_schedule: bool) -> None:
    """Describe only choices accepted by allowed_followup. Keep all required keys."""
    tools = body.get("tools", ())
    if len(tools) != 1 or tools[0].get("name") != "submit_sensory_decision":
        return  # Standalone context previews carry no decision tool.
    tool = tools[0]
    params = tool["parameters"]
    fields = params["properties"].copy()
    fields["initiative"] = {"type": "null"}
    fields["feedback_application"] = {"type": "null"}
    fields["disposition"] = dict(fields["disposition"], description="Volg de contactgrens voor deze afweging.")
    fields["reason"] = dict(fields["reason"], description="Korte afweging zonder privégegevens of verborgen redeneerketen.")
    fields["urgency"] = dict(fields["urgency"], description="0 bij silence, 1 bij respond.")
    if may_schedule:
        attention = fields["next_attention"]
        fields["next_attention"] = dict(
            attention, description="Alleen bij silence een passend moment vóór review_until, anders null.",
            properties=dict(attention["properties"], source_event_id={"type": "null"}),
        )
    else:
        fields["next_attention"] = {"type": "null"}
    body["tools"] = [dict(tool, description="Beslis of één kort privébericht past. Geen nieuw werk.",
                          parameters=dict(params, properties=fields))]


def prepare_followup(body: dict[str, Any], name: str, character: str, contact_allowed: bool,
                     context: dict | None, *, revisit=False) -> None:
    native_text().review_prepare(body, name, character, contact_allowed, context, revisit, False)
    _limit_followup_tools(body, may_schedule=contact_allowed and not revisit)


def prepare_family_contact(body, name, character, context, *, revisit=False):
    native_text().review_prepare(body, name, character, False, context, revisit, True)
    _limit_followup_tools(body, may_schedule=not revisit and "review_until" in context["family_moment"])

"""Keep a multi-screen form together from model selection to private scheduling."""
from copy import deepcopy
from dataclasses import replace

import pytest
from jsonschema import validate
from pydantic_ai.profiles.openai import OpenAIJsonSchemaTransformer

from eva.application.conversation import ConversationActionInputRejected
from eva.operations.website_action import direct_edit, validate_action
from tests.application.test_repeating_work_schema import SITE, bound as bound, call, turn

LABEL = {"field": "Projectnaam", "value": "Avondmarkt"}
COLOUR = {"field": "Kleur", "value": "Blauw"}
NOTE = {"field": "Opmerking", "value": "Verplaatst"}
STEPS = {"steps": [LABEL, COLOUR, NOTE]}
TEXT = f"Zet op {SITE} de projectnaam op Avondmarkt, de kleur op Blauw en de opmerking op Verplaatst en sla op."


@pytest.mark.parametrize("channel", ["dashboard:sample", "telegram:123"])
def test_group_is_one_typed_operation_and_one_receipt(bound, channel):
    route, service, entries = bound
    person = replace(turn(channel), text=TEXT)
    args = {"task": TEXT, "website_url": SITE, "website_action": STEPS}
    request = call(None, run_at=None, **args)
    tool = next(t for t in route.conversation_tools(include_digital=True)
                if t.name == "schedule_digital_work")
    schema = OpenAIJsonSchemaTransformer(deepcopy(tool.input_schema), strict=True).walk()
    validate(request.arguments, schema)
    original = deepcopy(request.arguments)
    assert route.execute(person, request) == route.execute(person, request)
    assert request.arguments == original == entries[0].payload["data"]["arguments"]
    assert service.execute.call_count == 1
    assert service.execute.call_args.kwargs["schedule"] == args


@pytest.mark.parametrize("action", [
    {"steps": None}, {"steps": LABEL}, {"steps": []}, {"steps": [LABEL]},
    {"steps": [LABEL, COLOUR], **NOTE}, {"steps": [LABEL, None]},
    {"steps": [LABEL, COLOUR, dict(COLOUR, field="kleur")]},
    {"steps": [LABEL, dict(COLOUR, field="Wachtwoord")]},
    {"steps": [LABEL, dict(COLOUR, value="")]},
    {"steps": [LABEL, dict(COLOUR, selector="#overrule")]},
    {"steps": [LABEL, dict(COLOUR, value="Verplaatst"), dict(NOTE, value="Blauw")]},
    {"steps": [LABEL, dict(COLOUR, value="Avondmarkt")]},
    {"steps": [dict(field=str(i), value="x") for i in range(9)]},
    {"steps": [dict(field=str(i), value="🌊" * 400) for i in range(8)]},
])
def test_bad_combination_never_enters_history(bound, action):
    route, service, entries = bound
    request = call(None, task=TEXT, run_at=None, website_url=SITE, website_action=action)
    with pytest.raises(ConversationActionInputRejected):
        route.execute(replace(turn(), text=TEXT), request)
    assert not entries and not service.execute.called


@pytest.mark.parametrize("message", [
    TEXT.replace("de kleur", "de prijs"),
    TEXT.replace("Blauw", "blauw"),
    TEXT.replace("Avondmarkt", "Avondmarktje"),
    TEXT.replace("Blauw", "de opmerking Blauw"),
    TEXT.replace(SITE, SITE + "/anders"), TEXT + " Ook op https://elders.example.org/x.",
    TEXT + " Ga niet opslaan.", TEXT + " Alleen controleren.",
])
def test_every_assignment_needs_independent_evidence(message):
    with pytest.raises(ValueError):
        validate_action(SITE, STEPS, message)


@pytest.mark.parametrize("message", [
    TEXT.replace("Zet", "Controleer"), TEXT.replace("Zet", "Als het kan, zet"),
    TEXT.replace("Blauw", "Blauw of Rood"), TEXT.replace("Blauw", "Blauw maar vraag eerst"),
    TEXT.replace("Blauw", "Blauw met wit"), TEXT.replace(", de", "\nde"),
    TEXT.replace("Zet", "Zet na mijn akkoord"), TEXT.replace("Zet", "Pas na mijn goedkeuring"),
    TEXT.replace("Zet", "Zet morgen om acht uur"), TEXT.replace("Zet", "Zet zodra ik het zeg"),
    TEXT + " Wacht nog even.", TEXT.replace("Zet", "Bijvoorbeeld, zet"),
])
def test_ambiguous_request_requires_local_review(message):
    assert not direct_edit(message, SITE, STEPS)


@pytest.mark.parametrize("suffix", [" en vraag eerst bevestiging", " na mijn akkoord", " zodra ik het zeg"])
def test_value_cannot_hide_a_consent_condition(suffix):
    note = dict(NOTE, value="Verplaatst" + suffix)
    message = TEXT.replace("Verplaatst", note["value"])
    assert not direct_edit(message, SITE, {"steps": [LABEL, COLOUR, note]})
    assert not direct_edit(message, SITE, note)


def test_separate_checkboxes_and_different_field_order():
    assert direct_edit(TEXT, SITE, {"steps": list(reversed(STEPS["steps"]))})
    action = {"steps": [dict(field="Groot", value="true"), dict(field="Compact", value="false")]}
    assert direct_edit(f"Zet op {SITE} Groot aan en Compact uit.", SITE, action)
    with pytest.raises(ValueError):
        validate_action(SITE, action, f"Zet op {SITE} Groot uit en Compact aan.")

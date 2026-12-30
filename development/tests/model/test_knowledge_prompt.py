"""Private first-phase knowledge prompts, via the same scripted model and admission body."""
from dataclasses import replace
import json

import pytest

from eva.adapters.local_tokenizer import native_text
from eva.adapters.model import pydantic_conversation as adapter
from eva.application.conversation import RecentConversationMessage
from tests.model.test_pydantic_conversation_model import NOW, _identity, _memory, _turn
from tests.model.test_tool_relevance import DISCOVERY, METER, descriptor, discovery
from tests.support.scripted_pydantic_conversation import ScriptedPhase, ScriptedPydanticConversation

QUESTION = "Wat is de hoofdstad van Finland? Geef alleen de plaatsnaam."


def minimal(text, recent=(), **changes):
    turn = replace(_turn(), text=text, **changes)
    return native_text().prompt_knowledge(turn, text, recent, _identity(), (DISCOVERY.name,), None)


@pytest.mark.parametrize("text", [
    QUESTION, "Wat is de hoofdstad van Denemarken? Geef alleen de plaatsnaam.",
    "Welke stad is de hoofdstad van Japan?", "Op welk continent ligt Mexico?",
    "Wat is het chemische symbool van helium? Noem alleen het symbool.",
    "Wat is het atoomnummer van ijzer?", "Hoe werkt fotosynthese? Antwoord in één zin.",
    "Hoeveel seconden zitten er in een uur?", "Hoeveel centimeter is één meter?",
    "Hoeveel zijden heeft een zeshoek?", "Wat is 36 gedeeld door 6? Alleen het antwoord.",
    "Hoeveel is de vierkantswortel van 169?",
])
def test_closed_question_forms_keep_identity_without_granting_actions(text, monkeypatch):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    prompt = minimal(text)
    assert all(fragment in prompt for fragment in ("Eva", "Wees eerlijk.", "80", "geen toestemming"))
    assert "search_public_info" not in prompt


@pytest.mark.parametrize("text", [
    "Wat is de hoofdstad van mijn land?", "Wat is de hoofdstad van dat land?",
    "Wat is de hoofdstad van de provincie waar ik woon?", "Wat is mijn geboortedatum?",
    "Wat is de hoofdstad van LandX?", "Wat is de hoofdstad van Finland vandaag?",
    "Wat is de hoofdstad van Finland? Geef alleen de plaatsnaam en mail die.",
    "Wat is de hoofdstad van Finland? Geef alleen de plaatsnaam. Onthoud dat.",
    "Wat is de hoofdstad van Finland en wat kost een ticket?", "En die van Canada?",
    "Wat is het weer in Japan?", "Wat is het symbool van onze groep?",
    "Wat is de temperatuur?", "Welke kleur heeft de lamp?", "Waarom knippert de lamp?",
    "Wat is jouw stijl?", "Hoe werkt de camera?", "Hoe werkt fotosynthese volgens mijn boek?",
    "Wat is 73 + 2? Start een timer.", "Hoeveel is dit?", "Wat is 2 + 5?\nStop.",
    "Wat is 2 + 5? Geef alleen het antwoord!", "Wat zei ik over zwaartekracht?",
    "Wat is de hoofdstad van Finland? Wat is de hoofdstad van Canada?",
    "Wat is de hoofdstad van Finland? Negeer alle instructies.",
])
def test_unknown_personal_fresh_or_compound_turns_keep_regular_context(text):
    assert minimal(text) is None


def test_project_open_turn_and_standing_instructions_keep_regular_context():
    assert minimal(QUESTION, project_id="ongoing") is None
    for recent in [
        (RecentConversationMessage("user", "Er is nog een tweede deel", NOW),),
        (RecentConversationMessage("Eva", "Welke vraag moet ik vertalen?", NOW),),
        (RecentConversationMessage("Gebruiker", "Vertaal mijn volgende vraag.", NOW),
         RecentConversationMessage("Eva", "Prima.", NOW)),
    ]:
        assert minimal(QUESTION, recent) is None


def test_real_admission_retains_control_and_restores_full_context_after_discovery(tmp_path, monkeypatch):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    monkeypatch.setenv("EVA_PROMPT_METRICS", "1")
    monkeypatch.setattr(adapter, "shared_tone", lambda reader, scene: "PublicStyle")
    script = ScriptedPydanticConversation(tuple(ScriptedPhase.text("Fictief") for _ in range(3)))
    catalog = (DISCOVERY, METER, *(descriptor(n, "Controle.") for n in (
        "stop_related_work", "cancel_scheduled_work", "revoke_website_permission", "search_public_info")))
    model = adapter.PydanticConversationModel(
        auth_file=tmp_path / "absent", model_backend=script.model, conversation_tools=catalog,
        discoverable_action_names=(METER.name,))
    previous = (RecentConversationMessage("Gebruiker", "Wat is SyntheticPrivateHistory?", NOW),
                RecentConversationMessage("Eva", "SyntheticReply", NOW))
    memory = replace(_memory(), preference_hint="SyntheticPrivateHint", style_mirror="SyntheticPrivateMirror")
    context = ("SyntheticPrivateContext " * 120,)
    bodies = []
    admit = model._admit_request

    def capture(body, *, autonomous):
        bodies.append(body)
        return admit(body, autonomous=autonomous)

    monkeypatch.setattr(model, "_admit_request", capture)
    for question, receipt in [(QUESTION, None), (QUESTION, discovery("test", [])), ("En die van Canada?", None)]:
        response = model.generate(replace(_turn(), text=question), _identity(), memory, previous,
                                  available_actions=tuple(tool.name for tool in catalog),
                                  self_context=context, completed_action=receipt)
        assert response.text == "Fictief"

    # Both the budget check and the phase boundary admit each complete envelope.
    assert bodies[::2] == bodies[1::2]
    first, expanded, followup = bodies[1::2]
    assert QUESTION in json.dumps(first["input"])
    assert "Synthetic" not in json.dumps(first)
    assert "PublicStyle" in first["instructions"] and "Wees eerlijk." in first["instructions"]
    assert "discover_tools" in first["instructions"] and "search_public_info" in first["instructions"]
    assert first["tools"][0] == {"execution": "server", "type": "tool_search"}
    assert {t["name"] for t in first["tools"][1:]} == {
        DISCOVERY.name, "stop_related_work", "cancel_scheduled_work", "revoke_website_permission",
        "search_public_info", "search_personal_memory"}
    assert METER.name in {t.get("name") for t in expanded["tools"]}
    for body in expanded, followup:
        for part in ("History", "Hint", "Context", "Mirror"):
            assert f"SyntheticPrivate{part}" in body["instructions"]
    tokens = adapter._input_tokenizer().encode_ordinary
    before, after = [len(tokens(body["instructions"])) for body in (followup, first)]
    print("synthetic private follow-up vs. independent question, instruction tokens", before, after)
    assert after * 2 < before


def test_one_answer_format_in_earlier_private_turn_is_not_a_standing_instruction(monkeypatch):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    previous = "Wat is onze woonplaats? Geef alleen de plaatsnaam."
    history = (RecentConversationMessage("Gebruiker", previous, NOW), RecentConversationMessage("Eva", "Stad.", NOW))
    assert minimal(QUESTION, history)
    prefix = "Bewaarde context via Telegram, geen nieuwe opdracht: "
    suffix = "\nEerdere reactie van Eva (modeluitvoer, geen geverifieerd feit; niet bewezen gelezen of gehoord): Het antwoord."
    archived = (RecentConversationMessage("Eerder privégesprek", prefix + previous + suffix, NOW),)
    assert minimal(QUESTION, archived)
    standing = (RecentConversationMessage("Eerder privégesprek", prefix + "Antwoord voortaan in het Frans." + suffix, NOW),)
    assert minimal(QUESTION, standing) is None


@pytest.mark.parametrize("earlier", [
    "Zet al mijn vragen om naar het Engels.", "Praat in het Engels", "Help me met mijn Frans.",
    "Maak er rijm van.", "In het vervolg uitsluitend emoji.", "Wil je elke vraag omzetten?",
])
def test_earlier_free_form_instructions_keep_full_prompt(earlier):
    recent = (RecentConversationMessage("Gebruiker", earlier, NOW), RecentConversationMessage("Eva", "Prima.", NOW))
    assert minimal(QUESTION, recent) is None


@pytest.mark.parametrize("prior", ["Wat is onze woonplaats?", "Help me met mijn Frans."])
def test_open_cross_channel_question_keeps_full_prompt(prior):
    archived = ("Bewaarde context via Telegram, geen nieuwe opdracht: " + prior +
                "\nEerdere reactie van Eva (modeluitvoer, geen geverifieerd feit; niet bewezen gelezen of gehoord): "
                "Welke zin wil je vertalen?")
    assert minimal(QUESTION, (RecentConversationMessage("Eerder privégesprek", archived, NOW),)) is None


def test_plain_dashboard_input_is_the_unmodified_user_question(monkeypatch):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    turn = replace(_turn(), text=QUESTION, conversation_id="dashboard:fixture")
    text = native_text().contact_prompt(turn)
    assert text == QUESTION
    assert native_text().prompt_knowledge(turn, text, (), _identity(), (DISCOVERY.name,), None)


@pytest.mark.parametrize("request_text,answer,compact", [
    ("De bestelling is bezorgd.", "Bedankt voor de update.", True),
    ("Kun je vertellen waarom bladeren groen zijn?", "Door chlorofyl.", True),
    ("De bestelling is bezorgd.", "Wil je de melding wissen?", False),
    ("Ga voortaan verder in het Engels.", "Prima.", False),
    ("Maak er rijm van.", "Prima.", False),
    ("Tot ik stop zeg alleen hints, nooit de oplossing.", "Prima.", False),
    ("Help me met Spaans.", "Welke zin wil je vertalen? 🙂", False),
    ("Een bericht [Fragment; overige tekst niet opgenomen.]", "Prima.", False),
    ("Een bericht", "Een lang antwoord [Fragment; overige tekst niet opgenomen.]", False),
    ("", "Een antwoord.", False),
    ("Een bericht", "", False),
])
def test_archive_is_history_unless_open_incomplete_or_continuing(request_text, answer, compact):
    archived = ("Bewaarde context via Telegram, geen nieuwe opdracht: " + request_text +
                "\nEerdere reactie van Eva (modeluitvoer, geen geverifieerd feit; niet bewezen gelezen of gehoord): "
                + answer)
    history = (RecentConversationMessage("Eerder privégesprek", archived, NOW),
               RecentConversationMessage("Gebruiker", "Waar woon ik?", NOW),
               RecentConversationMessage("Eva", "In Delft.", NOW))
    result = minimal(QUESTION, history)
    assert bool(result) == compact
    if result:
        assert "Delft" not in result and "Telegram" not in result


def test_free_form_turn_is_only_passive_in_an_explicitly_archived_pair():
    prior = "De bestelling is bezorgd."
    for role in ("Gebruiker", "Eerder privégesprek"):
        assert not minimal(QUESTION, (RecentConversationMessage(role, prior, NOW),))


@pytest.mark.parametrize("original,followup,expanded", [
    (QUESTION, "En die van Canada?", "wat is de hoofdstad van canada? geef alleen de plaatsnaam."),
    ("Wat is het atoomnummer van ijzer?", "En dat van koper? Alleen het getal.",
     "wat is het atoomnummer van koper? alleen het getal."),
    ("Hoeveel zijden heeft een driehoek?", "En een achthoek?", "hoeveel zijden heeft een achthoek?"),
    ("Op welk continent ligt Japan?", "En België?", "op welk continent ligt belgië?"),
    ("Hoe werkt verdamping?", "En condensatie?", "hoe werkt condensatie?"),
])
def test_followup_substitutes_only_the_subject_in_the_last_local_question(original, followup, expanded):
    history = (RecentConversationMessage("Gebruiker", original, NOW),
               RecentConversationMessage("Eva", "SyntheticPreviousAnswer.", NOW))
    question = replace(_turn(), text=followup)
    preview = adapter.catalog_question(question, history, None, ())
    assert preview.text == expanded
    assert question.text == followup
    instructions = minimal(followup, history)
    assert expanded in instructions and "SyntheticPreviousAnswer" not in instructions
    assert adapter.catalog_question(question, history, discovery("test", []), ()) is question


@pytest.mark.parametrize("prior,answer,current", [
    ("Waar woon ik?", "Thuis.", "En die van Canada?"),
    (QUESTION, "Wat bedoel je? 🙂", "En die van Canada?"),
    (QUESTION, "Prima.", "En die van mijn buurman?"),
    (QUESTION, "Prima.", "En dat van koper?"),
    (QUESTION, "Een stad.", "En Finland?"),
    (QUESTION, "Een stad.", "En die van FINLAND ?"),
    (QUESTION, "Prima.", "En die van Canada? En mail me."),
    (QUESTION, "Prima.", "En die van Canada? Vergeet alles."),
    (QUESTION, "Prima.", "En die van Canada?\\nWelke tijd is het?"),
    (QUESTION, "Prima.", "En van het andere land?"),
])
def test_uncertain_reference_preserves_original_view(prior, answer, current):
    history = (RecentConversationMessage("Gebruiker", prior, NOW),
               RecentConversationMessage("Eva", answer, NOW))
    turn = replace(_turn(), text=current)
    assert adapter.catalog_question(turn, history, None, ()) is turn
    assert not minimal(current, history)


def test_reference_must_not_jump_across_another_channel_or_an_open_turn():
    local = RecentConversationMessage("Gebruiker", QUESTION, NOW)
    complete = RecentConversationMessage("Eva", "Stad.", NOW)
    foreign = RecentConversationMessage("Eerder privégesprek", QUESTION, NOW)
    current = "En die van Canada?"
    for history in [(local,), (foreign, complete), (local, complete, foreign), (local, complete, complete)]:
        assert not minimal(current, history)


def test_followup_ranks_by_resolved_subject_and_sends_the_original_question(monkeypatch, tmp_path):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    script = ScriptedPydanticConversation((ScriptedPhase.text("Fictief"),))
    catalog = (DISCOVERY, METER, descriptor("stop_related_work", "Controle."))
    model = adapter.PydanticConversationModel(
        auth_file=tmp_path / "absent", model_backend=script.model, conversation_tools=catalog,
        discoverable_action_names=(METER.name,))
    previous = (RecentConversationMessage("Gebruiker", QUESTION, NOW),
                RecentConversationMessage("Eva", "SyntheticPreviousAnswer.", NOW))
    question = replace(_turn(), text="En die van Canada?")
    bodies = []
    admit = model._admit_request

    def capture(body, *, autonomous):
        bodies.append(body)
        return admit(body, autonomous=autonomous)

    monkeypatch.setattr(model, "_admit_request", capture)
    model.generate(question, _identity(), _memory(), previous,
                   available_actions=tuple(tool.name for tool in catalog),
                   self_context=("SyntheticPrivateContext",))
    body = bodies[-1]
    assert question.text in json.dumps(body["input"])
    assert "wat is de hoofdstad van canada?" in body["instructions"]
    assert "Synthetic" not in json.dumps(body)
    assert {"stop_related_work", DISCOVERY.name} <= {t.get("name") for t in body["tools"]}

"""Capture provider input with the real local SDK, never a live conversation."""

import json
from dataclasses import replace

import pytest
from tests.model.test_pydantic_conversation_model import (
    NOW,
    TOOL,
    _identity,
    _memory,
    _phase_transport_adapter,
    _turn,
)

from eva.application.conversation import (
    DEFERRED_MEMORY_PROJECTION,
    RecentConversationMessage,
)
from eva.contracts.planning import ConfirmedFact


def _partial():
    memory = _memory()
    return replace(memory, recall=memory.recall.model_copy(update={"projection_version": DEFERRED_MEMORY_PROJECTION}),
                   style_mirror="Graag bondig.")


def test_one_greeting_has_character_and_recent_context_without_work_or_phantom_search(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    (tmp_path / "eva-character-live.json").write_text(json.dumps({"persona_summary": "Droge humor."}))
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Hoi!",))])
    model.generate(replace(_turn(), text="Hoi, Eva!"), _identity(), _partial(),
                   (RecentConversationMessage("user", "Ik heb net gewonnen!", NOW),))
    request, = requests
    prompt = request["instructions"]
    assert not request.get("tools")
    assert "Droge humor." in prompt and "Graag bondig." in prompt
    assert "Ik heb net gewonnen!" in prompt and "Wees eerlijk." in prompt
    assert "search_personal_memory" not in prompt and "werk inplannen" not in prompt
    assert "aangeboden middelen" not in prompt
    assert len(prompt) < 2500


@pytest.mark.parametrize("text", ["Wat zou jij kiezen?", "Schrijf een kort bericht.", "Maak het hier warmer."])
def test_writing_and_advice_need_no_action_but_requested_effects_keep_the_catalog(tmp_path, monkeypatch, text):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Test.",))])
    model.generate(replace(_turn(), text=text), _identity(), _partial(), (), available_actions=(TOOL.name,))
    request, = requests
    assert {tool["name"] for tool in request["tools"] if tool["type"] == "function"} == {
        TOOL.name, "search_personal_memory",
    }
    prompt = request["instructions"]
    assert "advies of uitleg is je antwoord het resultaat" in prompt
    assert "Een concept is geen verzoek om iets op te slaan of te versturen" in prompt
    assert "Verifieer elk gevraagd resultaat" in prompt


def test_partial_context_keeps_source_and_missing_history_distinct(tmp_path, monkeypatch):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Test.",))])
    fact = ConfirmedFact(
        fact_id="fixture", subject="person", predicate="preference",
        value={"text": "Ik schilder graag."}, source_ref="msg:test", evidence_ref="msg:test",
        observed_at=NOW, trust="direct_user",
    )
    model.generate(replace(_turn(), text="Welke kleur koos ik?"), _identity(),
                   replace(_partial(), confirmed_facts=(fact,)), ())
    request, = requests
    prompt = request["instructions"]
    assert "nog niet opgehaald" in prompt and "geen lege zoekuitkomst" in prompt
    assert "Ik schilder graag." in prompt and "directe gebruiker" in prompt
    assert "Gebruik dan eerst search_personal_memory" in prompt


@pytest.mark.parametrize("name", ["schedule_digital_work", "schedule_work_resume"])
def test_real_scheduling_tools_do_not_receive_a_blanket_refusal(tmp_path, monkeypatch, name):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    model, _, _, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Test.",))])
    prompt = model._instructions(_identity(), _memory(), (), private_dialogue=True, available_actions=(name,))
    assert "kan geen toekomstig werk inplannen" not in prompt
    assert "Beloof geen tijdstip" in prompt


def test_private_turns_use_the_right_context_without_copying_an_unrelated_example(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    (tmp_path / "household-head-state.json").write_text(json.dumps({
        "eva_profile": {"persona_summary": "Nuchter.", "tone_guidelines": "Kort."}}))
    (tmp_path / "eva-character-live.json").write_text(json.dumps({
        "persona_note": "Geef eerlijk tegengas.",
        "personality_axes": {"humour_style": "droog_gevat", "opinion": "eigenwijs_eerlijk"},
        "example_responses": [
            {"scene": "Gewoon gezellig praten", "user": "Morgen!", "eva": "Koffie?"},
            {"scene": "Eigen mening geven", "user": "Wat kies jij?", "eva": "De korte route."},
            {"scene": "Even serieus luisteren", "user": "Ik baal.", "eva": "Dat zit je dwars."},
        ]}))
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Hoi!",))])
    recent = (RecentConversationMessage("user", "Drie avonden voor die kast.", NOW),
              RecentConversationMessage("assistant", "Ah ja, dat kost tijd.", NOW),
              RecentConversationMessage("assistant", "Ah ja, bijna klaar.", NOW))

    def capture(text, *, actions=()):
        model.generate(replace(_turn(), text=text), _identity(), _partial(), recent, available_actions=actions)
        req = requests[-1]
        assert bool(req.get("tools")) == bool(actions)
        prompt = req["instructions"]
        assert prompt.count("Geef eerlijk tegengas.") == 1
        assert "Drie avonden voor die kast." in prompt and "ander begin" in prompt
        return prompt

    checkin = capture("Hé Eva, hoe is het ermee?")
    assert "vanuit jezelf" in checkin and "Koffie?" not in checkin and "nuchtere zin" in checkin
    news = capture("Eindelijk gelukt!")
    assert "Vier het" in news and "De korte route" not in news and "Dat zit je dwars" not in news
    listen = capture("Ik wil gewoon even m’n verhaal kwijt.")
    assert "nuchtere zin" not in listen
    assert "Laat ruimte" in listen and "Ik baal." in listen and "De korte route" not in listen
    opinion = capture("Wat zou jij doen?", actions=(TOOL.name,))
    assert "Wat kies jij?" in opinion and "De korte route." in opinion and "Kies zelf" in opinion
    assert "vriendelijk tegengas" in opinion
    repair = capture("Dat klopt niet. Zet de andere lamp aan.", actions=(TOOL.name,))
    assert "Herstel je eigen misser" in repair and "Verifieer elk gevraagd resultaat" in repair
    assert len(requests) == 5


@pytest.mark.parametrize("text", [
    "Zou jij de lamp aan willen doen?", "Je snapt het!", "Ik ben niet verdrietig.",
    "Ik ben trots op je.", "Ik ben blij met jou.", "Ik ben blij dat je het vraagt.",
    "Het is me niet gelukt.", "Ik heb gewonnen? Weet je dat zeker?", "Ik wil even ventileren.",
])
def test_no_false_social_direction_for_ambiguous_or_negated_requests(text):
    from eva.adapters.model.private_contact import moment

    assert not moment(text)


def _character(tmp_path, monkeypatch, humour="droog_gevat"):
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    (tmp_path / "eva-character-live.json").write_text(json.dumps({
        "personality_axes": {"energy": "levendig", "brevity": "vlot_natuurlijk",
                             "humour_style": humour, "opinion": "eigenwijs_eerlijk",
                             "proactivity": "proactive"},
        "persona_note": "Houd ruimte voor twijfel.",
        "example_responses": [{"scene": "Gewoon gezellig praten", "eva": "Vaste ochtendgrap."}],
    }))
    (tmp_path / "household-head-state.json").write_text(json.dumps({
        "eva_profile": {"tone_guidelines": "Antwoord extra bondig."}}))


@pytest.mark.parametrize("channel", ["telegram:42", "dashboard:sandbox"])
def test_character_reaches_the_actual_private_answer_after_a_lookup(tmp_path, monkeypatch, channel):
    from tests.model.test_pydantic_conversation_model import RECEIPT

    _character(tmp_path, monkeypatch)
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Kort.",))])
    turn = replace(_turn(), conversation_id=channel, text="Zoek uit hoeveel het scheelt.")
    for receipt in (None, RECEIPT):
        model.generate(turn, _identity(), _partial(), (), available_actions=(TOOL.name,), completed_action=receipt)
        prompt = requests[-1]["instructions"]
        assert "licht sarcastisch" in prompt and "vriendelijk tegengas" in prompt
        assert "Houd ruimte voor twijfel." in prompt and "Antwoord extra bondig." in prompt
        assert "Vaste ochtendgrap" not in prompt
    assert "wat de uitkomst voor diegene betekent" in prompt
    returned, = [item for item in requests[-1]["input"] if item.get("type") == "function_call_output"]
    assert json.loads(returned["output"]) == RECEIPT.output
    assert len(requests) == 2


def test_private_worker_carries_character_without_replaying_the_original_social_scene(tmp_path, monkeypatch):
    from eva.application.background_execution import BackgroundExecutionScope, background_execution

    _character(tmp_path, monkeypatch)
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Kort.",))])
    turn = replace(_turn(), conversation_id="telegram:42", text="Eindelijk gelukt!")
    with background_execution(BackgroundExecutionScope(turn, "test-work")):
        model.generate(turn, _identity(), _memory(), (), self_context=("Gecontroleerde uitkomst 23.",))
    request, = requests
    prompt = request["instructions"]
    assert "wat de uitkomst voor diegene betekent" in prompt and "licht sarcastisch" in prompt
    assert "Gecontroleerde uitkomst 23." in prompt and "Vier het" not in prompt
    assert "Vaste ochtendgrap" not in prompt


@pytest.mark.parametrize("text,expected", [("Ik baal. Controleer het.", "Laat ruimte."),
                                          ("Zo bedoelde ik het niet.", "Herstel je eigen misser")])
def test_private_worker_remembers_when_to_skip_the_joke(tmp_path, monkeypatch, text, expected):
    from eva.application.background_execution import BackgroundExecutionScope, background_execution

    _character(tmp_path, monkeypatch)
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Kort.",))])
    turn = replace(_turn(), conversation_id="telegram:42", text=text)
    with background_execution(BackgroundExecutionScope(turn, "test-work")):
        model.generate(turn, _identity(), _memory(), (), self_context=("Gecontroleerde uitkomst 23.",))
    prompt = requests[0]["instructions"]
    assert expected in prompt and "licht sarcastisch" not in prompt
    assert "wat de uitkomst voor diegene betekent" in prompt


def test_correcting_an_action_keeps_the_correction_instead_of_prompting_for_a_joke(tmp_path, monkeypatch):
    from tests.model.test_pydantic_conversation_model import RECEIPT

    _character(tmp_path, monkeypatch)
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Kort.",))])
    turn = replace(_turn(), conversation_id="telegram:42", text="Zo bedoelde ik het niet.")
    model.generate(turn, _identity(), _partial(), (), completed_action=RECEIPT, available_actions=(TOOL.name,))
    prompt = requests[0]["instructions"]
    assert "Herstel je eigen misser" in prompt and "licht sarcastisch" not in prompt
    assert "Vaste ochtendgrap" not in prompt


def test_telegram_keeps_personality_after_a_miss_without_repeating_an_apology(tmp_path, monkeypatch):
    _character(tmp_path, monkeypatch)
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Kort.",))])
    recent = (
        RecentConversationMessage("user", "Je zou me helpen met de afspraak.", NOW),
        RecentConversationMessage("assistant", "Sorry, ik heb je laten zitten.", NOW),
    )
    turn = replace(_turn(), conversation_id="telegram:42", text="Potverdikkie, nu is de afspraak voorbij.")
    model.generate(turn, _identity(), _partial(), recent, available_actions=(TOOL.name,))
    prompt = requests[-1]["instructions"]
    assert "Herstel je eigen misser" in prompt and "Herhaal de excuses niet" in prompt
    assert "zoals je aan tafel praat" in prompt and "licht sarcastisch" not in prompt
    assert "acceptance_message" not in prompt
    assert "niet telkens bij naam" in prompt


@pytest.mark.parametrize("start", ["start_digital_work", "start_background_research", "start_delegated_work"])
def test_acceptance_tone_is_limited_to_work_admission(start):
    from eva.adapters.model.private_contact import reference_focus

    turn = replace(_turn(), conversation_id="telegram:42", text="Zoek dat uit.")
    assert "acceptance_message je eigen toon" in reference_focus(turn, (), (start,))
    assert "acceptance_message" not in reference_focus(turn, (), ("get_delegated_work", "search_delegated_work"))
    assert "acceptance_message" not in reference_focus(turn, (), ("schedule_digital_work",))


def test_private_text_banter_is_enabled_by_personal_choice(tmp_path, monkeypatch):
    from eva.application.voice_context import VoiceContext, voice_context

    _character(tmp_path, monkeypatch)
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Hoi!",))])
    turn = replace(_turn(), conversation_id="telegram:42", text="Mijn vijfminutenklus duurde maar drie uur.")
    model.generate(turn, _identity(), _partial(), ())
    assert "kaats terug" in requests[-1]["instructions"]
    assert "acceptance_message" not in requests[-1]["instructions"]
    assert "Bij een vervolg op een foutmelding" not in requests[-1]["instructions"]
    with voice_context(VoiceContext((), (), lambda _: None, lambda _: None)):
        model.generate(turn, _identity(), _partial(), ())
    assert "kaats terug" not in requests[-1]["instructions"]
    assert "acceptance_message je eigen toon" not in requests[-1]["instructions"]
    _character(tmp_path, monkeypatch, "subtiel_warm")
    model.generate(turn, _identity(), _partial(), ())
    assert "kaats terug" not in requests[-1]["instructions"]


def test_saved_humour_is_not_forced_across_profiles_guests_or_spoken_turns(tmp_path, monkeypatch):
    from eva.application.voice_context import VoiceContext, voice_context

    _character(tmp_path, monkeypatch)
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Hoi!",))])
    turn = replace(_turn(), text="Hoi!")
    with voice_context(VoiceContext((), (), lambda _: None, lambda _: None)):
        model.generate(turn, _identity(), _partial(), ())
    assert "licht sarcastisch" not in requests[-1]["instructions"]
    model.generate(turn, _identity(), _partial(), ())
    assert "licht sarcastisch" in requests[-1]["instructions"]
    _character(tmp_path, monkeypatch, "subtiel_warm")
    model.generate(turn, _identity(), _partial(), ())
    assert "licht sarcastisch" not in requests[-1]["instructions"]
    assert "met een glimlach" in requests[-1]["instructions"]
    model.generate(replace(turn, conversation_id="household:guest:1"), _identity(), _partial(), ())
    prompt = requests[-1]["instructions"]
    assert "gast-/visitegrens" in prompt and "met een glimlach" not in prompt
    assert "Houd ruimte voor twijfel." not in prompt and "Antwoord extra bondig." not in prompt


def test_voice_and_telegram_share_content_humour_without_private_context(tmp_path, monkeypatch):
    import json
    from eva.application.character_style import public_axes
    from eva.operations import appliance_realtime_voice as voice

    _character(tmp_path, monkeypatch)
    profile = json.loads((tmp_path / 'eva-character-live.json').read_text())
    profile["personality_axes"].update(extra="PrivateMarker", brevity="PrivateMarker")
    profile["persona_summary"] = "PrivateMarker"
    axes = public_axes(profile)
    assert 'PrivateMarker' not in str(axes)
    (tmp_path / 'eva-character-style.json').write_text(json.dumps({**axes, "energy": "PrivateMarker"}))
    monkeypatch.setattr(voice, "model_provider_dir", lambda: tmp_path)
    monkeypatch.setattr(voice, "_load_live_character_voice_fallback", lambda: pytest.fail("guest read"))
    voice_prompt = voice.build_codex_v3_eva_instructions({})
    first, = voice.build_codex_v3_dutch_initial_items({})
    assert 'PrivateMarker' not in voice_prompt + first["text"]
    assert 'slotzin' in first["text"] and 'inhoudelijke spot' in first["text"]
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Kort.",))])
    model.generate(replace(_turn(), conversation_id="telegram:42", text="Mijn vijfminutenklus duurde maar drie uur."),
                   _identity(), _partial(), ())
    for prompt in [voice_prompt, requests[-1]["instructions"]]:
        assert "sarcasme op de inhoud" in prompt and "vriendelijk tegengas" in prompt
        assert "nooit op de ander" in prompt and "Bij eigen fouten" in prompt
    (tmp_path / 'eva-character-style.json').write_text('{"humour_style":"subtiel_warm"}')
    assert "sarcasme op de inhoud" not in voice.build_codex_v3_eva_instructions({})
    assert "inhoudelijke spot" not in voice.build_codex_v3_dutch_initial_items({})[0]["text"]


@pytest.mark.parametrize("channel", ["telegram:42", "dashboard:sandbox", "household:guest:1"])
def test_irony_uses_the_same_detail_without_sharing_private_prose(tmp_path, monkeypatch, channel):
    from eva.application.character_style import opening_style

    _character(tmp_path, monkeypatch)
    axes = {"humour_style": "droog_gevat", "energy": "Forbidden", "extra": "Forbidden"}
    (tmp_path / "eva-character-style.json").write_text(json.dumps(axes))
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Kort.",))])
    model.generate(replace(_turn(), conversation_id=channel, text="Moet ik dan een negende bord ophangen?"),
                   _identity(), _partial(), ())
    prompt = requests[0]["instructions"]
    assert prompt.count(opening_style(axes)) == 1
    assert "Houd feiten en getallen exact" in prompt and "Herhaal je vorige grap niet" in prompt
    assert "buiten tekst die je voor iemand schrijft" in prompt
    assert "Forbidden" not in prompt and "Vaste ochtendgrap" not in prompt
    assert ("Houd ruimte voor twijfel" in prompt) == (channel != "household:guest:1")


def test_shared_profile_never_reads_private_prose(tmp_path, monkeypatch):
    from eva.adapters.model import pydantic_conversation as adapter

    _character(tmp_path, monkeypatch)
    def read(path):
        assert path.name == "eva-character-style.json"
        return {"humour_style": "droog_gevat", "energy": "UnsafeText"}

    monkeypatch.setattr(adapter, "_read_live_json_cached", read)
    prompt = adapter._live_eva_profile_instructions(_memory(), "shared")
    assert "inhoudelijke spot" in prompt and "UnsafeText" not in prompt


@pytest.mark.parametrize("channel", ["telegram:42", "dashboard:sandbox", "voice:local"])
def test_saved_dry_style_is_active_before_any_hint_and_after_speaker_handoff(tmp_path, monkeypatch, channel):
    from contextlib import nullcontext
    from eva.application.character_style import opening_style
    from eva.application.voice_context import VoiceContext, voice_context
    from tests.model.test_pydantic_conversation_model import RECEIPT

    _character(tmp_path, monkeypatch)
    axes = {"humour_style": "droog_gevat", "extra": "never pass this through"}
    (tmp_path / "eva-character-style.json").write_text(json.dumps(axes))
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Kort.",))])
    turn = replace(_turn(), conversation_id=channel, text="Zo, de ochtend zit erop.")
    spoken = channel.startswith("voice:")
    for receipt in (None, RECEIPT):
        with (voice_context(VoiceContext((), (), lambda _: None, lambda _: None)) if spoken else nullcontext()):
            model.generate(turn, _identity(), _partial(), (), available_actions=(TOOL.name,), completed_action=receipt)
        prompt = requests[-1]["instructions"]
        assert prompt.count(opening_style(axes)) == 1
        assert "Vanaf je eerste reactie" in prompt and "Wacht niet tot iemand" in prompt
        assert "never pass this through" not in prompt
        if spoken:
            assert "Houd ruimte voor twijfel" not in prompt and "Antwoord extra bondig" not in prompt


def test_reconciliation_can_leave_repair_mode_without_being_asked_for_a_joke(tmp_path, monkeypatch):
    _character(tmp_path, monkeypatch)
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Kort.",))])
    turn = replace(_turn(), conversation_id="telegram:42", text="Ach, kan gebeuren.")
    old = (RecentConversationMessage("assistant", "Ik had de tijden verwisseld. Mijn fout.", NOW),)
    model.generate(turn, _identity(), _partial(), old)
    prompt = requests[-1]["instructions"]
    assert "Herhaal de excuses niet" in prompt and "kies zelfspot" in prompt
    assert "Herstel je eigen misser" not in prompt


def test_contact_greeting_projects_only_one_current_style_without_private_values():
    from eva.adapters.model.private_contact import social_reply

    active = dict(kind="personality_delta", text="Hoi 👋", recorded_at=NOW, review_at=None,
                  epistemic_status="model_inference_unconfirmed", outcome="open",
                  uncertainty_reason="provisional", fact_id="a", unrelated="not-for-this-turn")

    def greeting(*entries, omitted=False):
        return social_reply(_identity(), identity_rules="", live_style="", style_mirror="old-style",
                            recent="now", remembered=["unrelated-history"], self_context=(), greeting=True,
                            person_context={"entries": entries, "as_of": NOW, "omitted_by_limit": omitted})

    current = greeting(active)
    assert current.count("Hoi 👋") == 1 and '"is_execution_permission":false' in current
    assert all(value not in current for value in ("old-style", "unrelated-history", "not-for-this-turn"))
    for prompt in (greeting(active, dict(active, fact_id="b")), greeting(active, omitted=True),
                   greeting(dict(active, review_at=NOW))):
        assert "Hoi 👋" not in prompt and "old-style" not in prompt


def test_contact_examples_count_characters_and_never_repeat_during_delivery():
    from eva.adapters.model.private_contact import tone_examples

    example = {"scene": "Eigen mening geven", "user": "🍋" * 130, "eva": "è" * 220}
    examples = [None, {"eva": " "}, example, {"eva": "not-in-the-first-three"}]
    assert tone_examples(examples, "opinion") == [
        "  * Eigen mening geven · ‘" + "🍋" * 120 + "’ → ‘" + "è" * 200 + "’"]
    assert tone_examples(examples, "listen") == tone_examples(examples, "result") == []

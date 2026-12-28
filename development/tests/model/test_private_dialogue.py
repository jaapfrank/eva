"""Inspect real provider requests without sending any conversation off the machine."""

import json
from dataclasses import replace

from eva.application.conversation import RecentConversationMessage
from tests.model.test_pydantic_conversation_model import (
    NOW,
    RECEIPT,
    TOOL,
    _identity,
    _memory,
    _phase_transport_adapter,
    _turn,
)


def test_private_reply_distinguishes_thanks_from_consent_to_a_proposal(tmp_path, monkeypatch):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    model, _, requests, _ = _phase_transport_adapter(
        tmp_path, monkeypatch, [("final_answer", ("Graag.",))],
    )
    model.generate(
        replace(_turn(), text="Mooi, dank je."),
        _identity(),
        _memory(),
        (RecentConversationMessage("user", "Welke kleur zou jij kiezen?", NOW),
         RecentConversationMessage("Eva", "Blauw, dat geeft hier wat rust.", NOW)),
    )

    request, = requests
    prompt = request["instructions"]
    assert "Mooi, dank je." in json.dumps(request["input"])
    assert "Blauw, dat geeft hier wat rust." in prompt
    assert "Zeg wat jij zou kiezen en waarom" in prompt
    assert "Gebruik een herinnering alleen als die hier iets verandert" in prompt
    assert "bedankje of bevestiging achteraf kort, zonder taakoverzicht" in prompt
    assert "direct voorafgaande voorstel is een uitvoeringsverzoek" in prompt


def test_private_correction_keeps_progress_and_checks_uncertain_effects(tmp_path, monkeypatch):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    model, _, requests, _ = _phase_transport_adapter(
        tmp_path, monkeypatch, [("final_answer", ("De wijziging is aangenomen.",))],
    )
    model.generate(
        replace(_turn(), text="Alleen de overkapping, de rest stond al goed."),
        _identity(),
        _memory(),
        (),
        available_actions=(TOOL.name,),
        completed_action=RECEIPT,
    )

    request, = requests
    prompt = request["instructions"]
    assert "Behoud bij een correctie het doel en wat al klopt" in prompt
    assert "Onderzoek eerst de aangeboden middelen" in prompt
    assert "een andere toegestane route naar hetzelfde doel" in prompt
    assert "Herhaal geen poging ongewijzigd" in prompt
    assert "Controleer een onzekere wijziging zonder haar opnieuw uit te voeren" in prompt
    assert "Verifieer elk gevraagd resultaat" in prompt
    assert "Gestart is niet afgerond" in prompt
    assert "Behoud bij een blokkade de voortgang en benoem precies wat nog ontbreekt" in prompt
    assert any(tool.get("name") == TOOL.name for tool in request["tools"])
    inputs = [item for item in request["input"] if item.get("call_id") == RECEIPT.call.call_id]
    assert [item["type"] for item in inputs] == ["function_call", "function_call_output"]
    assert json.loads(inputs[1]["output"]) == RECEIPT.output


def test_wall_continuation_points_to_the_local_pair_even_after_a_lookup(tmp_path, monkeypatch):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    model, _, requests, _ = _phase_transport_adapter(
        tmp_path, monkeypatch, [("final_answer", ("Waarover zal ik je mailen?",))],
    )
    recent = (
        RecentConversationMessage("Eva via privé-Telegram", "Ik kan de oude printer testen.", NOW),
        RecentConversationMessage("Gebruiker", "Even koffie.", NOW, source_turn_sha256="b" * 64),
        RecentConversationMessage("Eva", "Koffietijd?", NOW, source_turn_sha256="b" * 64),
    )
    model.generate(
        replace(_turn(), conversation_id="dashboard:fixture", text="Doe dat en mail het naar mij."),
        _identity(), _memory(), recent, available_actions=(TOOL.name,), completed_action=RECEIPT,
    )
    prompt = requests[0]["instructions"]
    assert "vorige lokale uitwisseling is beurt 1" in prompt
    assert "zonder een ander onderwerp voor te stellen" in prompt
    assert "b" * 64 not in prompt


def test_disputed_observation_is_not_reused_as_current_evidence(tmp_path, monkeypatch):
    from eva.application.preference_feedback import current_cue

    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    model, _, requests, _ = _phase_transport_adapter(
        tmp_path, monkeypatch, [("final_answer", ("Dan trek ik die melding in.",))],
    )
    recent = (
        RecentConversationMessage("Gebruiker", "Wie staat er voor de deur?", NOW, source_turn_sha256="a" * 64),
        RecentConversationMessage("Eva", "Er is een pakket.", NOW, source_turn_sha256="a" * 64),
    )
    turn = replace(_turn(), conversation_id="dashboard:fixture", text="Nee, er is geen pakket.")
    model.generate(turn, _identity(), _memory(), recent, self_context=current_cue(turn, recent))
    request, = requests
    prompt = request["instructions"]
    assert "Nee, er is geen pakket." in json.dumps(request["input"])
    assert "Herstel je eigen misser" in prompt
    assert "betwiste aanname" in prompt and "actuele bron" in prompt and "geen toestemming" in prompt
    assert "vorige lokale uitwisseling is beurt 1" in prompt


def test_a_clipped_or_unconfirmed_turn_never_becomes_a_verified_local_proposal():
    from eva.adapters.model.private_contact import reference_focus

    turn = replace(_turn(), conversation_id="dashboard:fixture", text="Ja, ga door.")
    user = RecentConversationMessage("Gebruiker", "En de vergelijking?", NOW, source_turn_sha256="a" * 64)
    answer = RecentConversationMessage("Eva", "Zal ik de twee offertes vergelijken?", NOW,
                                       source_turn_sha256="a" * 64)
    for context in [(answer,), (user, replace(answer, playback_status="interrupted")),
                    (user, replace(answer, source_turn_sha256="b" * 64)),
                    (user, replace(answer, occurred_at="2029-01-02T11:00:00Z")),
                    (user, answer, replace(user, role="Eva via privé-Telegram", source_turn_sha256=None))]:
        assert "onbevestigd" in reference_focus(turn, context)
    assert "beurt 1" in reference_focus(turn, (user, answer))
    assert "start_digital_work" not in reference_focus(turn, (user, answer))
    focus = reference_focus(turn, (user, answer), ("start_digital_work", "start_background_research"))
    assert "Kies één start_digital_work".lower() in focus.lower()
    assert "gewenste bezorging" in focus
    assert reference_focus(replace(turn, conversation_id="telegram:fixture"), (user, answer)) == ""


def test_draft_is_discoverable_for_a_request_to_mail_without_expanding_access():
    from eva.adapters.model.tool_namespaces import direct_candidates
    from eva.providers.agentmail_drafts import DRAFT_ACTION, DRAFT_DESCRIPTOR

    text = "Wil je de inventarisatie naar mijn eigen e-mailadres mailen?"
    tools = {DRAFT_ACTION: DRAFT_DESCRIPTOR}
    assert DRAFT_ACTION in direct_candidates(text, tools, (DRAFT_ACTION,), None)
    assert not direct_candidates(text, tools, (), None)
    assert not direct_candidates("Welke mailtjes zijn binnengekomen?", tools, (DRAFT_ACTION,), None)

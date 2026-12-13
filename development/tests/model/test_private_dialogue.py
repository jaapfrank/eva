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

"""Verify prompt-cache prefix stability across Core turns and multi-step phases (#10)."""
from __future__ import annotations

from dataclasses import replace

import pytest

from eva.application.conversation import (
    DEFERRED_MEMORY_PROJECTION,
    ConversationActionCall,
    ConversationActionReceipt,
    RecentConversationMessage,
)
from tests.model.test_pydantic_conversation_model import (
    NOW,
    _adapter,
    _identity,
    _memory,
    _turn,
)
from tests.support.scripted_pydantic_conversation import (
    ScriptedCall,
    ScriptedPydanticConversation,
    ScriptedPhase,
)


def test_memory_search_tool_appended_last_so_tool_prefix_stays_stable_across_phases(tmp_path, monkeypatch):
    """Removing search_personal_memory after phase 0 must not shift tools[0..N-1]."""
    scripted = ScriptedPydanticConversation(
        (
            ScriptedPhase.deferred(
                ScriptedCall(
                    "call-1",
                    "create_bounded_durable_goal",
                    {
                        "goal_summary": "Check status",
                        "wake_kind": "timer",
                        "wake_at": "2026-10-14T10:00:00Z",
                        "deliverable": "short status",
                    },
                )
            ),
            ScriptedPhase.text("Klaar."),
        )
    )
    model = _adapter(tmp_path, scripted)
    seen_catalogs: list[list[str]] = []
    orig_body = model._phase_admission_body

    def _spy_body(*args, **kwargs):
        tools = kwargs.get("tools") or ()
        seen_catalogs.append([str(t["name"]) for t in tools])
        return orig_body(*args, **kwargs)

    monkeypatch.setattr(model, "_phase_admission_body", _spy_body)
    actions = ("create_bounded_durable_goal", "cancel_active_durable_goal")

    phase0 = model.generate(
        _turn(),
        _identity(),
        _memory(),
        (),
        available_actions=actions,
    )
    assert phase0.action_call is not None
    receipt = ConversationActionReceipt(phase0.action_call, {"status": "verified"})

    model.generate(
        _turn(),
        _identity(),
        _memory(),
        (),
        available_actions=actions,
        completed_action=receipt,
    )

    assert len(seen_catalogs) >= 2
    p0_tools, p1_tools = seen_catalogs[0], seen_catalogs[-1]
    assert p0_tools[-1] == "search_personal_memory"
    assert "search_personal_memory" not in p1_tools
    assert p0_tools[:-1] == p1_tools


def test_multiphase_instructions_keep_shared_prefix_through_recent_timeline(tmp_path):
    """Per-phase action_guidance must appear after recent history, never before durable_self."""
    scripted = ScriptedPydanticConversation((ScriptedPhase.text("unused"),))
    model = _adapter(tmp_path, scripted)
    identity = _identity()
    memory = _memory()
    recent = (RecentConversationMessage("user", "Laat onze agenda zien.", NOW),)
    actions = ("create_bounded_durable_goal", "cancel_active_durable_goal")
    self_ctx = ("Actieve context voor deze beurt.",)

    instr_p0 = model._instructions(
        identity,
        memory,
        recent,
        available_actions=actions,
        completed_action=None,
        self_context=self_ctx,
    )
    receipt_p1 = ConversationActionReceipt(
        ConversationActionCall("c1", "create_bounded_durable_goal", {}),
        {"status": "verified"},
    )
    instr_p1 = model._instructions(
        identity,
        memory,
        recent,
        available_actions=actions,
        completed_action=receipt_p1,
        self_context=self_ctx,
    )
    receipt_p2 = ConversationActionReceipt(
        ConversationActionCall("c2", "cancel_active_durable_goal", {}),
        {"status": "verified"},
    )
    instr_p2 = model._instructions(
        identity,
        memory,
        recent,
        available_actions=actions,
        completed_action=receipt_p2,
        self_context=self_ctx,
    )

    marker = "Recente gesprekstijdlijn:\n"
    prefix_p0 = instr_p0.split(marker, 1)[0] + marker + instr_p0.split(marker, 1)[1].split("\n\n", 1)[0]
    prefix_p1 = instr_p1.split(marker, 1)[0] + marker + instr_p1.split(marker, 1)[1].split("\n\n", 1)[0]
    prefix_p2 = instr_p2.split(marker, 1)[0] + marker + instr_p2.split(marker, 1)[1].split("\n\n", 1)[0]

    assert prefix_p0 == prefix_p1 == prefix_p2
    assert "De afspraak en precies één wake-conditie staan nu duurzaam vast." in instr_p1
    assert "De actieve afspraak is duurzaam geannuleerd." in instr_p2


@pytest.mark.parametrize("mirror", [None, "Houd het kort."])
def test_static_prefix_before_style_mirror_is_identical_across_deferred_and_retrieved_memory(tmp_path, mirror):
    """Static rules, identity, and person-context instructions must precede deferred-dependent blocks."""
    scripted = ScriptedPydanticConversation((ScriptedPhase.text("unused"),))
    model = _adapter(tmp_path, scripted)
    identity = _identity()
    retrieved = replace(_memory(), style_mirror=mirror)
    deferred = replace(
        retrieved,
        recall=retrieved.recall.model_copy(
            update={"projection_version": DEFERRED_MEMORY_PROJECTION}
        ),
    )

    instr_deferred = model._instructions(identity, deferred, ())
    instr_retrieved = model._instructions(identity, retrieved, ())

    split_marker = ("Duurzame stijlspiegel (afgeleid; verse correcties gaan voor):\n"
                    if mirror else "Relevante herinneringen:\n")
    for prompt in (instr_deferred, instr_retrieved):
        assert prompt.count(split_marker) == 1
        assert ("Duurzame stijlspiegel (" in prompt) == bool(mirror)
    assert instr_deferred.split(split_marker, 1)[0] == instr_retrieved.split(split_marker, 1)[0]
    assert "Interpretaties blijven voorlopig." in instr_deferred.split(split_marker, 1)[0]
    assert "Historisch geheugen is nog niet opgehaald" in instr_deferred
    assert "Historisch geheugen is nog niet opgehaald" not in instr_retrieved


def test_empty_unexpected_model_behavior_after_verified_action_recovers_as_plain_text(tmp_path):
    """After a verified tool action, an empty UnexpectedModelBehavior retries tool-free (#50)."""
    from types import SimpleNamespace
    from typing import Any

    from pydantic_ai.exceptions import UnexpectedModelBehavior
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import AgentInfo, DeltaToolCalls, FunctionModel

    seen_tool_counts: list[int] = []

    async def _stream_handler(
        _messages: list[Any], info: AgentInfo
    ):
        tool_count = len(info.model_request_parameters.function_tools)
        seen_tool_counts.append(tool_count)
        if len(seen_tool_counts) == 1:
            raise UnexpectedModelBehavior("empty final completion after verified tool")
        yield "De lamp op de gang boven staat aan!"

    def _sync_handler(_messages: list[Any], info: AgentInfo) -> ModelResponse:
        tool_count = len(info.model_request_parameters.function_tools)
        seen_tool_counts.append(tool_count)
        if len(seen_tool_counts) == 1:
            raise UnexpectedModelBehavior("empty final completion after verified tool")
        return ModelResponse(parts=[TextPart("De lamp op de gang boven staat aan!")])

    _ = DeltaToolCalls
    fn_model = FunctionModel(_sync_handler, stream_function=_stream_handler)
    model = _adapter(tmp_path, SimpleNamespace(model=fn_model))  # type: ignore[arg-type]
    receipt = ConversationActionReceipt(
        ConversationActionCall(
            "call-ha-1",
            "create_bounded_durable_goal",
            {"goal_summary": "Gang boven aan"},
        ),
        {"status": "verified"},
    )
    res = model.generate(
        _turn(),
        _identity(),
        _memory(),
        (),
        available_actions=("create_bounded_durable_goal",),
        completed_action=receipt,
    )
    assert res.text == "De lamp op de gang boven staat aan!"
    assert seen_tool_counts == [1, 0]

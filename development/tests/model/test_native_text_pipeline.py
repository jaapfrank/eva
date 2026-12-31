"""Native provider, authorized catalog and retrieval boundaries."""
import json
from random import Random
from types import MappingProxyType, SimpleNamespace

import pytest

from eva.adapters.model import openai_codex_provider as provider
from eva_text_rs import compact_catalog, direct_tools
from eva.adapters.projection import hindsight


def _frame(kind, **fields):
    payload = json.dumps(dict(type=kind, **fields), ensure_ascii=False)
    return b"data: " + payload.encode("utf-8") + b"\r\n\r\n"


def _done(**usage):
    return _frame("response.completed", response=dict(
        status="completed", error=None, output=[{"text": "omitted"}] * 500, usage=usage))


@pytest.mark.parametrize("cut", [1, 13, 4096, 100000])
def test_native_stream_keeps_the_same_receipt_across_chunks(cut):
    payload = (b": ignore\r\n" + _frame("response.output_item.added", item=dict(
        type="message", id="日本", phase="final_answer")) +
        _frame("response.output_text.delta", delta="🌍 café") +
        _done(input_tokens=8, output_tokens=5, total_tokens=13,
              input_tokens_details=dict(cached_tokens=4)).rstrip() + b"\n\ndata: [DONE]")
    actual = provider._RawSseUsageAttestor()
    receipt = provider.RawUsageAttestation(8, 5, 13)
    end = payload.index(b"\n\ndata: [DONE]") + 1
    for pos in range(0, len(payload), cut):
        actual.feed(payload[pos:pos + cut])
        assert actual.terminal == (receipt if pos + cut >= end else None)
    seen = actual.terminal
    assert actual.finish() == receipt
    assert seen is actual.terminal
    assert actual.cached_tokens == 4
    assert actual.event_counts == dict(sse_events=3, text_deltas=1, tool_argument_deltas=0,
                                       reasoning_deltas=0, completed_events=1)


@pytest.mark.parametrize("wire", [
    b"data: [1,2,3]\n", b"data: {bad}\n", b"data: \xff\n",
    _done(input_tokens=True, output_tokens=2, total_tokens=3),
    _done(input_tokens=2, output_tokens=-1, total_tokens=1),
    _done(input_tokens=2, output_tokens=2, total_tokens=9),
    _frame("response.completed", response=dict(status="failed", usage={})),
    _frame("response.completed", response=dict(status="completed", error={}, usage={})),
    _done(input_tokens=1, output_tokens=1, total_tokens=2) + _frame("response.output_text.delta"),
])
def test_malformed_provider_data_never_produces_a_receipt(wire):
    instance = provider._RawSseUsageAttestor()
    with pytest.raises(provider.CodexProviderError, match="protocol"):
        instance.feed(wire)
    assert instance.terminal is None


def test_completion_without_newline_and_late_error_invalidate_authority():
    attestor = provider._RawSseUsageAttestor()
    attestor.feed(_done(input_tokens=2, output_tokens=1, total_tokens=3).rstrip())
    assert attestor.terminal is None
    assert attestor.finish().total_tokens == 3
    with pytest.raises(provider.CodexProviderError):
        attestor.feed(_frame("response.completed"))
    assert attestor.terminal is None
    with pytest.raises(provider.CodexProviderError):
        attestor.finish()


def test_selection_preserves_authorized_order_and_unicode_semantics():
    def rank(query, tools):
        return direct_tools(query, tools, tuple(tools), None, (), "", (), (), False)

    assert rank("abc\u1c89", {"abc": SimpleNamespace(description="")}) == ["abc"]
    rng = Random(31)
    descriptions = ["hôtel fiets", "HOTEL FIETS", "fiets hôtel", "日本語の文章",
                    "Straße", "bonnen", "kalender"]
    catalog = {f"tool_{i}": SimpleNamespace(description=text) for i, text in enumerate(descriptions)}
    for _ in range(120):
        names = rng.sample(list(catalog), rng.randrange(len(catalog) + 1))
        available = {name: catalog[name] for name in names}
        if rng.randrange(2):
            available = MappingProxyType(available)
        assert rank("HOTEL fiets", available) == [
            name for name in names if name in {"tool_0", "tool_1", "tool_2"}
        ]
        assert rank("strasse 日本語の文章", available) == [
            name for name in names if name in {"tool_3", "tool_4"}
        ]
        assert rank("tool_5", available) == (["tool_5"] if "tool_5" in names else [])


def test_native_query_preserves_edges_and_unicode_boundaries():
    rng = Random(401)
    samples = ["🚲" * 511, "a" * 24000, "korte vraag", "試験\n" * 170, "e\u0301" * 999,
               "<|endoftext|>" * 900, "tel " * 499, "tel " * 500]
    samples.extend("".join(rng.choices("A中文🙂👍è \n🇳🇱؟", k=1200)) for _ in range(30))
    encoding = hindsight._recall_tokenizer()
    for sample in samples:
        answer = hindsight._bounded_recall_query(sample)
        assert len(encoding.encode_ordinary(answer)) <= 500
        tokens = encoding.encode_ordinary(sample)
        if len(tokens) <= 500:
            assert answer == sample
        else:
            head = encoding.decode_bytes(tokens[:246]).decode("utf-8", errors="ignore")
            tail = encoding.decode_bytes(tokens[-246:]).decode("utf-8", errors="ignore")
            assert answer == head + "\n…\n" + tail


@pytest.mark.parametrize("separator", [b"\r", b"\n", b"\r\n"])
@pytest.mark.parametrize("pattern", ["duplicate", "failure", "phase"])
def test_optional_sse_space_cannot_hide_a_contradiction(separator, pattern):
    done = _done(input_tokens=2, output_tokens=1, total_tokens=3)
    if pattern == "duplicate":
        wire = done + done.replace(b"data: ", b"data:")
    elif pattern == "failure":
        wire = _frame("response.failed").replace(b"data: ", b"data:") + done
    else:
        def message(phase):
            return _frame("response.output_item.added", item=dict(id="same", type="message", phase=phase))

        wire = message("commentary").replace(b"data: ", b"data:") + message("final_answer") + done
    wire = wire.replace(b"\r\n", separator)
    instance = provider._RawSseUsageAttestor()
    with pytest.raises(provider.CodexProviderError, match="protocol"):
        for byte in wire:
            instance.feed(bytes([byte]))
        instance.finish()
    assert instance.terminal is None


def test_private_catalog_defers_only_unmatched_specialists_until_discovery():
    names = ("discover_tools", "read_workspace_document", "get_document_project",
             "stop_document_project", "speak_and_continue", "custom_extension", "gateway_tool")
    deferred = frozenset({"gateway_tool"})
    preferred = frozenset({"read_workspace_document", "not_authorized"})
    offered, guidance = compact_catalog(names, deferred, (), preferred)
    assert offered == (names[0], names[1], *names[3:6])
    assert "get_document_project" in guidance
    assert "read_workspace_document" in guidance
    assert "not_authorized" not in guidance
    # A local schema must return even if the gateway reports zero hits.
    receipt = SimpleNamespace(call=SimpleNamespace(name="discover_tools"), result=[])
    assert compact_catalog(names, deferred, (receipt,), preferred) == (names, "")
    receipt.call.name = "speak_and_continue"
    assert compact_catalog(names, deferred, (receipt,), preferred)[0] == names[:-1]
    assert compact_catalog(names, deferred, (), None)[0] == names[:-1]
    assert compact_catalog(names, frozenset(), (), preferred) == (names, "")
    assert compact_catalog(names[1:], deferred, (), preferred) == (names[1:], "")


def test_connector_only_catalog_keeps_local_specialists_direct():
    names = ("connect_service", "manage_connected_services", "discover_connector_tools",
             "use_connector_tool", "get_document_project", "gateway_tool")
    offered, _ = compact_catalog(names, frozenset({"gateway_tool"}), (), frozenset())
    assert offered == names[:-1]


def test_background_catalog_follows_selection_and_reopens_without_restoring_revoked_tools():
    names = ("discover_tools", "use_connector_tool", "save_work_progress", "a", "b", "c")
    deferred = frozenset({"a", "b", "c"})

    def menu(*actions, allowed=names, background=True):
        history = tuple(SimpleNamespace(call=SimpleNamespace(name=name), output={"status": "verified"})
                        for name in actions)
        return compact_catalog(allowed, deferred, history, None, background=background)[0]

    search = "discover_tools"
    assert menu(search, "save_work_progress") == names
    assert menu(search, "a") == names[:4]
    assert menu(search, "a", search) == names
    assert menu(search, "a", search, "b") == names[:5]
    assert menu(search, "a", "use_connector_tool", "save_work_progress") == names[:4]
    assert menu(search, "a", allowed=names[:3] + ("b",)) == names[:3]
    assert menu(search, "a", background=False) == names


def test_worker_without_general_search_keeps_local_providers_after_connector_read():
    local = ("home_assistant_request", "read_home_assistant_inventory", "list_reusable_procedures",
             "resolve_reusable_procedure", "designate_reusable_procedure")
    connectors = ("connect_service", "discover_connector_tools", "manage_connected_services", "use_connector_tool")
    actions = (*connectors, *local, "save_work_progress", "gateway_extra")
    hidden = frozenset((*local, "gateway_extra"))
    def menu(*names):
        receipts = tuple(SimpleNamespace(call=SimpleNamespace(name=name)) for name in names)
        return compact_catalog(actions, hidden, receipts, None, background=True)[0]

    assert menu() == actions[:-1]
    assert menu("discover_connector_tools") == actions
    assert menu("discover_connector_tools", "use_connector_tool") == actions[:-1]
    assert menu("use_connector_tool", "discover_connector_tools") == actions


def test_private_specialists_return_after_discovery_without_dropping_controls():
    from eva.providers.home_assistant_policy import (
        API_SOURCE_GUIDANCE, DIRECT_EFFECT_GUIDANCE, LOCAL_SOURCE_GUIDANCE, visible_guidance,
    )
    names = ("discover_tools", "schedule_digital_work", "cancel_scheduled_work",
             "stop_related_work", "cronjob_manage", "home_assistant_request", "set_home_assistant_light")
    hidden = frozenset(names[-2:])
    tools, note = compact_catalog(names, hidden, (), frozenset())
    assert tools == (names[0], names[2], names[3])
    assert "schedule_digital_work" in note
    context = ("state", LOCAL_SOURCE_GUIDANCE, DIRECT_EFFECT_GUIDANCE, API_SOURCE_GUIDANCE)
    assert visible_guidance(context, tools) == ("state",)
    preferred, _ = compact_catalog(names, hidden, (), frozenset({names[1], names[-1]}))
    assert names[1] in preferred and names[-1] in preferred
    assert visible_guidance(context, preferred) == ("state", DIRECT_EFFECT_GUIDANCE)
    receipt = SimpleNamespace(call=SimpleNamespace(name="discover_tools"), result=[])
    restored, _ = compact_catalog(names, hidden, (receipt,), frozenset())
    assert restored == names and visible_guidance(context, restored) == context
    assert compact_catalog(names, hidden, (), frozenset(), background=True)[0] == names[:-2]


def test_private_question_uses_discovery_without_dropping_authority_or_active_controls():
    from eva.adapters.model.tool_namespaces import phase_catalog
    from eva.application.independent_work import DIGITAL_WORK_GUIDANCE

    names = ("discover_tools", "start_digital_work", "search_public_info", "control_or_read_smart_home",
             "stop_related_work", "revoke_website_permission", "custom", "gateway_tool")
    hidden = frozenset({"gateway_tool"})
    context = ("active task", DIGITAL_WORK_GUIDANCE)
    turn = SimpleNamespace(conversation_id="dashboard:fixture", text="Wat betekent dit?", reply_context=None, media_context=None, project_id=None)
    def phase(receipts=(), preferred=frozenset()):
        return phase_catalog(names, hidden, receipts, preferred, False, context, turn)
    offered, guide, kept = phase()
    assert offered == (names[0], names[2], *names[4:7])
    assert kept == ("active task",) and "start_digital_work" in guide
    assert phase(preferred=frozenset({names[1]}))[2] == context
    receipt = SimpleNamespace(call=SimpleNamespace(name="discover_tools"), result=[])
    assert phase((receipt,)) == (names, "", context)
    turn.reply_context = "follow up"
    assert phase()[0] == names[:-1]

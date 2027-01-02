"""Model and native provider presentation of fictional, already authorized tools."""
from dataclasses import replace
import json

import httpx2
import pytest

from eva.adapters.model.openai_codex_provider import _codex_compatible_request
from eva.adapters.model.pydantic_conversation import PydanticConversationModel
from eva.adapters.model.tool_namespaces import presentation_rules
from eva.application.conversation import (
    ConversationActionCall, ConversationActionReceipt, ConversationToolDescriptor,
)
from tests.model.test_pydantic_conversation_model import _identity, _memory, _turn
from tests.support.scripted_pydantic_conversation import (
    ScriptedCall, ScriptedPhase, ScriptedPydanticConversation,
)


def descriptor(name, description):
    return ConversationToolDescriptor(name, description, {
        "type": "object", "properties": {}, "required": [], "additionalProperties": False,
    })


DISCOVERY = descriptor("discover_tools", "Zoek beschikbare tools.")
METER = descriptor("zeta_measure", "Meet het debiet van de filtratiepomp.")
REVOKED = descriptor("private_measure", "Lees het geheime debiet van de filtratiepomp.")
GITHUB = descriptor("beheer_github_issues", "Bekijk of meld privacy-veilige GitHub issues.")
ENGINEERING = descriptor("voer_systeem_en_engineering_uit", "Toegang tot de lokale ontwikkelomgeving.")
OTHER = tuple(descriptor(f"other_{n}", "Lees de carnavalskalender.") for n in range(25))
CATALOG = (DISCOVERY, GITHUB, ENGINEERING, *OTHER, METER, REVOKED)
ALLOWED = tuple(d.name for d in CATALOG if d is not REVOKED)


def discovery(query, rows):
    return ConversationActionReceipt(ConversationActionCall("find", DISCOVERY.name, {"query": query}),
        {"status": "verified", "result": {"ok": True, "tools": rows}})


def phase(tmp_path, monkeypatch, text, *, completed=None, prior=(), expected=None, retained=(), allowed=ALLOWED):
    response = (ScriptedPhase.deferred(ScriptedCall("measure", expected, {}))
                if expected else ScriptedPhase.text("Een fictief antwoord."))
    script = ScriptedPydanticConversation((response,))
    model = PydanticConversationModel(auth_file=tmp_path / "absent.json", model_backend=script.model,
        conversation_tools=CATALOG, discoverable_action_names=tuple(d.name for d in CATALOG[1:]))
    projected = []
    original = model._run_pydantic_phase

    def capture(**kwargs):
        # Exercise the provider's actual request projection, without opening a connection.
        body = {"model": "fixture", "stream": True, "store": False,
                "instructions": "Test", "input": [{"role": "user", "content": text}],
                "tools": list(kwargs["tools"])}
        req = httpx2.Request("POST", "https://example.invalid/responses", json=body)
        wire = _codex_compatible_request(req, namespace_functions=True)
        projected.append(json.loads(wire.content)["tools"])
        return original(**kwargs)

    monkeypatch.setattr(model, "_run_pydantic_phase", capture)
    result = model.generate(replace(_turn(), text=text), _identity(), _memory(), (),
                            available_actions=allowed, completed_action=completed, prior_actions=prior)
    capture_record, = script.captures
    tools, = projected
    selected = tuple(n for n in allowed if n in (DISCOVERY.name, expected, *retained))
    assert capture_record.offered_tool_names == selected
    assert tuple(t["name"] for t in tools if t["type"] == "function") == selected
    assert REVOKED.name not in repr(tools) and REVOKED.name not in (capture_record.instructions or "")
    assert METER.name not in presentation_rules()[1]
    if expected:
        assert result.action_call is not None and result.action_call.name == expected
        direct, = [t for t in tools if t.get("name") == expected]
        assert direct["defer_loading"] is False
        assert direct["parameters"] == METER.input_schema
    else:
        assert result.action_call is None
    return tools


def test_unknown_extension_after_24_unrelated_names_is_direct_on_the_first_request(tmp_path, monkeypatch):
    tools = phase(tmp_path, monkeypatch, "Wat is het debiet van de filtratiepomp?", expected=METER.name)
    assert OTHER[0].name not in repr(tools)


@pytest.mark.parametrize("query,rows", (
    ("zeta_measure", []),
    ("filtratiepomp", [{"name": GITHUB.name}]),
    ("pompdruk", [{"name": METER.name, "guide_nl": "Toont de pompdruk.", "parameters": {"unsafe": True}}]),
))
def test_local_match_uses_only_registered_schema_and_keeps_native_fallback(tmp_path, monkeypatch, query, rows):
    tools = phase(tmp_path, monkeypatch, "En nu de meting.", completed=discovery(query, rows),
                  expected=METER.name)
    assert "unsafe" not in repr(tools)
    if rows:
        assert rows[0]["name"] in repr(tools)
        assert OTHER[0].name not in repr(tools)
    else:
        assert {"type": "tool_search"} in tools
        assert any(item["name"] == OTHER[0].name and item["defer_loading"] is True
                   for group in tools for item in group.get("tools", ()))


@pytest.mark.parametrize("text,unrelated", (
    ("Bekijk het netwerk", GITHUB.name),
    ("Tot hoe laat moet ik morgen werken?", ENGINEERING.name),
    ("Welk weer wordt het?", None),
))
def test_weak_hits_and_empty_discovery_do_not_guess_a_tool(tmp_path, monkeypatch, text, unrelated):
    phase(tmp_path, monkeypatch, text)
    rows = [{"name": unrelated}] if unrelated else []
    tools = phase(tmp_path, monkeypatch, text, completed=discovery(text, rows))
    assert {"type": "tool_search"} in tools
    if unrelated:
        assert unrelated in repr(tools) and METER.name not in repr(tools)
    else:
        assert any(item["name"] == METER.name for group in tools for item in group.get("tools", ()))


def test_matched_but_revoked_or_invented_names_never_become_available(tmp_path, monkeypatch):
    receipt = discovery("filtratiepomp", [{"name": REVOKED.name}, {"name": "unknown_injected_tool"}])
    tools = phase(tmp_path, monkeypatch, "Lees het debiet.", completed=receipt,
                  allowed=tuple(name for name in ALLOWED if name != METER.name))
    assert "unknown_injected_tool" not in repr(tools) and METER.name not in repr(tools)


def measured(name=METER.name):
    return ConversationActionReceipt(ConversationActionCall("done_" + name, name, {}),
                                     {"status": "verified", "result": {"ok": True}})


def test_second_goal_leaves_the_first_verified_tool_visible_without_replaying_it(tmp_path, monkeypatch):
    text = "Meet het debiet van de filtratiepomp en controleer ook de GitHub issues."
    phase(tmp_path, monkeypatch, text, completed=measured(), expected=GITHUB.name, retained=(METER.name,))
    phase(tmp_path, monkeypatch, text, prior=(measured(),), completed=measured(GITHUB.name),
          retained=(GITHUB.name, METER.name))
    # No receipt from another turn is necessary or consulted.
    phase(tmp_path, monkeypatch, "Kun je iets voor me doen?")


def test_after_discovery_both_verified_tools_and_native_fallback_remain(tmp_path, monkeypatch):
    prior = (discovery("filtratiepomp", []), measured())
    tools = phase(tmp_path, monkeypatch, "Ga door.", prior=prior, completed=measured(GITHUB.name),
                  retained=(GITHUB.name, METER.name))
    assert {"type": "tool_search"} in tools
    assert OTHER[0].name in repr(tools)


def test_selected_search_result_stops_resending_unused_schemas_and_can_search_again(tmp_path, monkeypatch):
    prior = (discovery("filtratiepomp", [{"name": METER.name}]),)
    selected = measured()
    tools = phase(tmp_path, monkeypatch, "Ga door.", prior=prior, completed=selected, retained=(METER.name,))
    assert OTHER[0].name not in repr(tools)
    assert [t["name"] for t in tools] == [DISCOVERY.name, METER.name]

    # Reopen even on a miss, but never restore a grant that has since been revoked.
    search = replace(discovery("extra", []), call=ConversationActionCall("again", DISCOVERY.name, {"query": "extra"}))
    restored = phase(tmp_path, monkeypatch, "Ga door.", prior=(*prior, selected), completed=search,
                     allowed=tuple(n for n in ALLOWED if n != METER.name))
    assert {"type": "tool_search"} in restored and OTHER[0].name in repr(restored)
    assert METER.name not in repr(restored)
    assert len(json.dumps(tools)) < len(json.dumps(restored)) / 2


def test_failed_selection_keeps_search_and_does_not_repeat_the_action(tmp_path, monkeypatch):
    prior = (discovery("filtratiepomp", [{"name": METER.name}]),)
    failure = replace(measured(), output={"status": "verified", "result": {"ok": False}})
    tools = phase(tmp_path, monkeypatch, "Ga door.", prior=prior, completed=failure)
    assert {"type": "tool_search"} in tools and OTHER[0].name in repr(tools)


def test_verified_followup_keeps_only_live_actions_controls_and_current_preferences():
    from eva.adapters.model.tool_namespaces import phase_catalog

    turn = replace(_turn(), conversation_id="dashboard:sample", text="Wat is het debiet?")
    names = (DISCOVERY.name, METER.name, GITHUB.name, "read_workspace_document",
             "start_digital_work", "stop_related_work", "custom_extension", OTHER[0].name)
    deferred = frozenset({METER.name, GITHUB.name, OTHER[0].name})
    preferred = frozenset({GITHUB.name, REVOKED.name})
    args = (names, deferred, (measured(),), preferred, False, (), turn)

    offered, guidance, _, followup = phase_catalog(*args, with_followup=True)
    assert followup is True
    assert offered == (DISCOVERY.name, METER.name, GITHUB.name, "stop_related_work", "custom_extension")
    assert "Do not repeat" in guidance and REVOKED.name not in guidance
    assert len(phase_catalog(*args)) == 3

    revoked = tuple(name for name in names if name != METER.name)
    offered, _, _, followup = phase_catalog(revoked, *args[1:], with_followup=True)
    assert METER.name not in offered and followup is False


@pytest.mark.parametrize("receipt", (
    discovery("pomp", []),
    replace(discovery("pomp", []), output={"status": "failed"}),
    replace(discovery("pomp", []), output={"status": "verified", "action_admitted": False,
                                           "result": {"tools": [{"name": METER.name}]}}),
    replace(measured(), output={"status": "verified", "result": {"ok": False}}),
    replace(measured(), output={"status": "verified", "operation_kind": "invoke", "external_state_verified": False}),
    replace(measured(), output={"status": "verified", "action_admitted": False}),
    replace(measured(), output={"status": "verified", "verification_conflict": True}),
    measured("discover_connector_tools"),
))
def test_ordinary_followup_never_replaces_discovery_or_failure_recovery(receipt):
    from eva.adapters.model.tool_namespaces import phase_catalog

    turn = replace(_turn(), conversation_id="dashboard:sample")
    names = (*ALLOWED, "discover_connector_tools", "read_workspace_document")
    args = (names, frozenset(ALLOWED[1:]), (measured(), receipt), frozenset(), False, (), turn)
    offered, guidance, context, followup = phase_catalog(*args, with_followup=True)
    assert followup is False
    assert (offered, guidance, context) == phase_catalog(*args)
    if receipt.call.name == DISCOVERY.name:
        assert offered == names


def test_failed_local_read_is_not_pinned_by_an_older_success_after_recovery():
    from eva.adapters.model.tool_namespaces import phase_catalog

    reader = "read_workspace_document"
    turn = replace(_turn(), conversation_id="dashboard:sample")
    read = measured(reader)
    history = (read, replace(measured(), output={"status": "failed"}),
               replace(read, output={"status": "failed"}), discovery("pomp", [{"name": METER.name}]))
    args = ((*ALLOWED, reader), frozenset(ALLOWED[1:]), history, frozenset(), False, (), turn)
    offered, _, _, compact = phase_catalog(*args, with_followup=True)
    assert not compact and reader not in offered


def test_scoped_search_keeps_requested_schemas_and_compact_verified_history():
    from eva.adapters.model.tool_namespaces import phase_catalog

    turn = replace(_turn(), conversation_id="dashboard:sample")
    hit = discovery("pomp", [{"name": METER.name}])
    for history in ((hit,), (hit, measured())):
        args = (ALLOWED, frozenset(ALLOWED[1:]), history, frozenset(), False, (), turn)
        offered, guidance, context, compact = phase_catalog(*args, with_followup=True)
        assert compact and offered == (DISCOVERY.name, METER.name)
        assert (offered, guidance, context) == phase_catalog(*args)


def test_scoped_discovery_keeps_live_actions_controls_and_new_hits_only():
    from eva_text_rs import compact_catalog

    controls = ("stop_related_work", "cancel_scheduled_work", "control_or_read_smart_home", "custom_extension")
    names = (*ALLOWED, *controls, "save_workspace_document")
    deferred = frozenset((*ALLOWED[1:], *controls[:3]))

    def offered(*receipts):
        return compact_catalog(names, deferred, receipts, frozenset())[0]

    first = discovery("pomp", [{"name": METER.name}, {"name": REVOKED.name}])
    second = discovery("issues", [{"name": GITHUB.name}])
    assert offered(first) == (DISCOVERY.name, METER.name, *controls)
    assert offered(first, second) == (DISCOVERY.name, GITHUB.name, *controls)
    assert offered(first, measured(), second) == (DISCOVERY.name, GITHUB.name, METER.name, *controls)
    assert offered(first, discovery("extra", [])) == names


@pytest.mark.parametrize("output", (
    {"status": "failed", "result": {"tools": [{"name": METER.name}]}},
    {"status": "verified", "result": {"ok": False, "tools": [{"name": METER.name}]}},
    {"status": "verified", "result": {"tools": [{"name": METER.name}, {}]}},
    {"status": "verified", "result": {"tools": "invalid"}},
    {"status": "verified", "result": {"tools": [{"name": REVOKED.name}]}},
))
def test_unusable_discovery_restores_current_grants(output):
    from eva_text_rs import compact_catalog

    receipt = replace(discovery("pomp", []), output=output)
    assert compact_catalog(ALLOWED, frozenset(ALLOWED[1:]), (receipt,), frozenset()) == (ALLOWED, "")


def test_selected_schema_retains_other_proven_actions_and_controls_without_affecting_voice_or_projects():
    from types import SimpleNamespace
    from eva.adapters.model.tool_namespaces import phase_catalog
    from eva.application.voice_context import VoiceContext, voice_context

    names = (*ALLOWED, "stop_related_work", "custom")
    deferred = frozenset(ALLOWED[1:])
    receipts = (measured(GITHUB.name), discovery("filtratiepomp", [{"name": METER.name}]), measured())
    turn = SimpleNamespace(text="Ga door.", reply_context=None, media_context=None, project_id=None)

    def offered():
        return phase_catalog(names, deferred, receipts, frozenset({METER.name}), False, (), turn)[0]

    assert offered() == (DISCOVERY.name, GITHUB.name, METER.name, "stop_related_work", "custom")
    with voice_context(VoiceContext((), (), lambda _: None, lambda _: None)):
        assert offered() == names
    for field in ("reply_context", "media_context", "project_id"):
        setattr(turn, field, "context")
        assert offered() == names
        setattr(turn, field, None)


@pytest.mark.parametrize("output", (
    {"status": "failed"},
    {"status": "verified", "result": {"ok": False}},
    {"status": "verified", "operation_result": {"success": False}},
    {"status": "verified", "recoverable_read_error": True},
))
def test_later_failure_supersedes_verified_history_and_text(tmp_path, monkeypatch, output):
    failure = ConversationActionReceipt(ConversationActionCall("failed", METER.name, {}), output)
    tools = phase(tmp_path, monkeypatch, "Meet het debiet van de filtratiepomp.", prior=(measured(),),
                  completed=failure)
    assert METER.name not in repr(tools)


def test_revoked_tool_does_not_return_via_verified_prior_receipt(tmp_path, monkeypatch):
    allowed = tuple(name for name in ALLOWED if name != METER.name)
    tools = phase(tmp_path, monkeypatch, "Meet het debiet van de filtratiepomp.", prior=(measured(),),
                  completed=measured(GITHUB.name), retained=(GITHUB.name,), allowed=allowed)
    assert METER.name not in repr(tools)


@pytest.mark.parametrize("text,expected", (
    ("Bekijk het netwerk", {"discover_network_and_vault"}),
    ("Welke afspraken staan er in mijn agenda?", {"read_personal_source"}),
    ("Wat staat er op mijn boodschappenlijst?", {"beheer_gezinsbord"}),
    ("Wil je mijn laatst verstuurde e-mail helemaal lezen en beoordelen?", {"read_personal_source"}),
    ("Welke mailtjes zijn binnengekomen?", {"read_personal_source"}),
    ("Bekijk mijn mail en zet de lichten aan", {"read_personal_source", "use_vault_service"}),
    ("Bekijk mijn mail en agenda", {"read_personal_source"}),
    ("Zoek de handleiding in de kennisbank en kijk in mijn agenda",
     {"beheer_gezins_kennisbank", "read_personal_source"}),
    ("Tot hoe laat moet ik morgen werken?", set()),
))
def test_offered_gateway_uses_same_documented_purposes_as_search(text, expected):
    from eva.adapters.model.tool_namespaces import direct_candidates
    from eva.operations.mcp_plugins.catalog import BUILTIN_TOOL_DEFINITIONS

    descriptors = {row["name"]: descriptor(row["name"], row["description"]) for row in BUILTIN_TOOL_DEFINITIONS}
    assert direct_candidates(text, descriptors, tuple(descriptors), None) == expected
    assert not direct_candidates(text, descriptors, (), None)
    without_source = tuple(n for n in descriptors if n != "read_personal_source")
    assert "read_personal_source" not in direct_candidates(text, descriptors, without_source, None)


def test_admission_resolves_optional_providers_once_per_envelope(monkeypatch):
    from eva.adapters.model import tool_namespaces
    calls = []
    original = tool_namespaces._presentation
    def counted():
        calls.append(1)
        return original()

    monkeypatch.setattr(tool_namespaces, "_presentation", counted)
    tools = tuple({"name": f"tool_{i}"} for i in range(120))
    body = PydanticConversationModel._phase_admission_body(prompt="ok", instructions="", tools=tools)
    assert len(calls) == 1
    assert body["tools"][0] == {"execution": "server", "type": "tool_search"}
    assert all(t["defer_loading"] for t in body["tools"][1:])
    with tool_namespaces.direct_tool_hints(frozenset({"tool_0"})):
        second = PydanticConversationModel._phase_admission_body(prompt="ok", instructions="", tools=tools)
    assert len(calls) == 2 and second["tools"][1]["defer_loading"] is False

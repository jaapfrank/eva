"""Public scripted fixtures for the compact catalog and the saved capability path."""
from dataclasses import replace
from datetime import UTC, datetime
import hashlib
import json
from types import SimpleNamespace

import pytest

from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer
from eva.adapters.model.pydantic_conversation import PydanticConversationModel
from eva.application.conversation import (
    ConversationActionReceipt, ConversationToolDescriptor, ConversationTurn,
)
from eva.bootstrap.camera_photo_runtime import CameraPhotoConversationActions
from eva.operations.appliance_mcp_gateway import dispatch_hub_tool
from eva.operations.mcp_plugins import UniversalIntegrationHub
from eva.operations.mcp_plugins.catalog import BUILTIN_TOOL_DEFINITIONS
from tests.model.test_pydantic_conversation_model import _identity, _memory, _turn
from tests.support.scripted_pydantic_conversation import ScriptedCall, ScriptedPhase, ScriptedPydanticConversation


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.delenv("EVA_PROCEDURE_EXECUTION_CLIENT_FILE", raising=False)
    instance = UniversalIntegrationHub(tmp_path)
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(instance.mp_dir))
    return instance


@pytest.mark.parametrize("query,first", [
    ("issues GitHub overzicht", "beheer_github_issues"),
    ("slaap_consolidatie_en_fase5b", "beheer_werkgeheugen_en_skills"),
    ("AIDE² broncode", "aide2_zelfontwikkeling_en_herstel"),
    ("wandscherm", "beheer_wandscherm"),
    ("beheer_github_issues", "beheer_github_issues"),
])
def test_local_search_ranks_names_terms_and_schema_operations(hub, query, first):
    result = dispatch_hub_tool(hub, "discover_tools", {"query": query})
    assert [row["name"] for row in result["tools"]] == [first]


def test_score_keeps_distinct_unicode_words_and_exact_operation_priority():
    from eva.operations.mcp_plugins.discovery import Search

    search = Search("  CAFÉ cafe 42  ")
    assert search.score("menu", "café", "cafe cafe") == (1, 1, 1)
    assert search.score("menu", "café", "", operations=("cafe cafe 42",)) == (2, 0, 0)
    assert search.score("cafe", "", "", operations=("cafe cafe 42",)) == (3, 0, 0)
    assert Search("42").score("menu", "", "42") is None
    assert Search("42").score("menu", "", "42", substring=True) == (1, 0, 0)


def test_skill_inputs_only_include_literal_identifiers_on_the_second_argument():
    from eva.operations.mcp_plugins.discovery import input_fields

    code = """
def run_capability(ctx, data):
    return data['één'], data.get('één'), data.get('a'), ctx.get('private'), data["not-a-key"], data[key]
def other(ctx, data):
    return data['hidden']
"""
    assert input_fields(code) == "a één"
    assert input_fields("def run_capability(") == ""


def test_catalog_is_inspection_only_and_stable_without_query(hub):
    result = hub.discover_tools_catalog()
    assert [row["name"] for row in result["tools"]] == [t["name"] for t in BUILTIN_TOOL_DEFINITIONS]
    assert hub.discover_tools_catalog("zzxyunknown")["tools"] == []
    assert hub.discover_tools_catalog("overzicht")["count"] > 1
    for tool in BUILTIN_TOOL_DEFINITIONS:
        exact = hub.discover_tools_catalog(tool["name"])
        assert [row["name"] for row in exact["tools"]] == [tool["name"]]


def test_compact_first_request_offers_local_search_and_then_authorized_schema(hub, tmp_path):
    discovery = "discover_tools"
    deferred = "beheer_github_issues"
    hidden = "beheer_werkgeheugen_en_skills"
    descriptors = tuple(ConversationToolDescriptor(
        name=item["name"], description=item["description"], input_schema=item["input_schema"],
        completion_guidance=item["completion_guidance"],
    ) for item in BUILTIN_TOOL_DEFINITIONS if item["name"] in {discovery, deferred, hidden})
    scripted = ScriptedPydanticConversation((
        ScriptedPhase.deferred(ScriptedCall("find", discovery, {"query": "issues overzicht"})),
        ScriptedPhase.deferred(ScriptedCall("read", deferred, {
            "actie": "overzicht", "repo": "test/example", "titel": "", "beschrijving": "",
            "soort": "bug", "prioriteit": "P2-normaal", "issue_nummer": 0,
        })),
    ))
    model = PydanticConversationModel(
        auth_file=tmp_path / "unused.json", model_backend=scripted.model, conversation_tools=descriptors,
        discoverable_action_names=(deferred, hidden),
    )
    actions = (discovery, deferred)
    turn = replace(_turn(), text="Geef me het overzicht van de openstaande GitHub issues van test/example.")
    call = model.generate(turn, _identity(), _memory(), (), available_actions=actions).action_call
    request = scripted.captures[0]
    assert call is not None and request.instructions is not None
    assert discovery in request.offered_tool_names and discovery in request.instructions
    assert deferred in request.instructions and hidden not in request.instructions
    assert "manage_connected_services status" not in request.instructions
    result = dispatch_hub_tool(hub, call.name, dict(call.arguments))
    assert result["tools"][0]["name"] == deferred
    next_call = model.generate(turn, _identity(), _memory(), (), available_actions=actions,
                               completed_action=ConversationActionReceipt(call, result)).action_call
    assert next_call is not None and next_call.name == deferred  # A scripted call only, no GitHub connection.


def _record(hub, cid, **overrides):
    code = "def run_capability(ctx, params): return {'value': 2 * params['x']}"
    data = {"verified": True, "capability_id": cid, "title": "Afronden", "description": "Waarden",
            "python_code": code, "code_sha256": hashlib.sha256(code.encode()).hexdigest(),
            "last_run_at": "2099-01-01T00:00:00Z", **overrides}
    (hub.capabilities_dir / (cid + ".json")).write_text(json.dumps(data))


def _verified(hub, cid, title, description, code=None, cases=None):
    checks = cases or [{"x": n, "_expect": {"value": 2*n}} for n in (2, 5)]
    result = hub.handle_capability_tool({
        "action": "create_or_update", "capability_id": cid, "service_id": "", "title": title,
        "description": description,
        "python_code": code or "def run_capability(ctx, params): return {'value': 2 * params['x']}",
        "params_json": json.dumps({**{k: v for k, v in checks[0].items() if k != "_expect"}, "_checks": checks}),
    }, autonomous=True)
    assert result["ok"] and result["verified"]


def _context(hub, text, principal="owner"):
    actions = CameraPhotoConversationActions(
        lambda: SimpleNamespace(_dashboard_owner_principal_id="owner"),
        buffer_factory=lambda: CameraSnapshotRingBuffer(hub.mp_dir / "camera-snapshots"),
    )
    actions._is_verified_household_member = lambda turn: True
    return "\n".join(actions.active_context(ConversationTurn.private(
        tenant_id="tenant:test", installation_id="install:test", principal_id=principal,
        conversation_id="dashboard:test", message_id="fixture", text=text,
        occurred_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )))


def test_matching_uses_full_metadata_without_filling_context_with_unrelated_skills(hub):
    for i in range(10):
        _record(hub, f"unrelated_{i}")
    _verified(hub, "export_a", "CSV", "Waarden")
    _verified(hub, "export_b", "Afronden", "onderdeel " * 18 + "papierbreedte in mm")
    assert "export_a" in _context(hub, "Kun je de CSV controleren?")
    assert "export_b" in _context(hub, "Bereken de papierbreedte")
    assert "unrelated" not in _context(hub, "Kun je de CSV controleren?")
    assert "build_and_run_capability" not in _context(hub, "Hoe gaat het?")


def test_legacy_skill_matches_its_input_names_but_no_other_source_literals(hub):
    code = "def run_capability(ctx, data): return {'secretlabel': data.get('thickness', 1) * data['width']}"
    _record(hub, "panel", python_code=code, code_sha256=hashlib.sha256(code.encode()).hexdigest())
    assert "panel" not in _context(hub, "width")
    from eva.operations.mcp_plugins.discovery import input_fields
    assert set(input_fields(code).split()) == {"thickness", "width"}
    # A legacy record can be searched manually, but automatic suggestions need real checks.
    _verified(hub, "panel", "Afronden", "Waarden",
              "def run_capability(ctx, params): return {'area': params['width'] * params['thickness']}",
              [{"width": n, "thickness": 2, "_expect": {"area": n*2}} for n in (3, 5)])
    for name in ("width", "thickness"):
        context = _context(hub, name)
        assert "panel" in context and "secretlabel" not in context
    assert "panel" not in _context(hub, "secretlabel")


def test_owner_only_no_invalid_or_external_code_in_automatic_suggestions(hub):
    _verified(hub, "billing", "Omrekening", "Waarden")
    _record(hub, "bad_digest", title="Omrekening", code_sha256="broken")
    _record(hub, "bad_state", title="Omrekening", verified=False)
    _record(hub, "external", title="Omrekening", service_id="private")
    _record(hub, "stateful", title="Omrekening", python_code="def run_capability(ctx, params): return ctx.get_state()",
            code_sha256=hashlib.sha256(b"def run_capability(ctx, params): return ctx.get_state()").hexdigest())
    context = _context(hub, "Omrekening")
    assert "billing" in context and not any(k in context for k in ("bad_", "external", "stateful", "return"))
    assert "billing" not in _context(hub, "Omrekening", "other")


def test_search_then_run_reopens_verified_capability_with_fresh_input(hub):
    def call(action, params, **kwargs):
        return dispatch_hub_tool(UniversalIntegrationHub(hub.runtime_root), "build_and_run_capability",
                                 {"action": action, "params_json": json.dumps(params), **kwargs})

    created = call("create_or_update", {"x": 17, "_checks": [
        {"x": v, "_expect": {"output": v * 3}} for v in (1, 2)]},
        capability_id="multiplier", title="Volume", description="Bereken het volume uit veld x",
        python_code="def run_capability(ctx, params): return {'output': params['x'] * 3}")
    assert created["output"] == {"output": 51}
    _record(hub, "noise")
    _record(hub, "corrupt", title="volume", code_sha256="different")
    assert call("list", {})["count"] == 3
    result = call("list", {"query": "volume bereken"})
    assert [r["capability_id"] for r in result["capabilities"]] == ["multiplier"]
    assert not any(k in str(result["capabilities"]) for k in ("python_code", "regression_cases"))
    assert call("run", {"x": 21}, capability_id=result["capabilities"][0]["capability_id"])["output"] == {"output": 63}


@pytest.mark.parametrize("query,expected", [
    ("Wat staat er deze week op mijn agenda?", "read_personal_source"),
    ("Wanneer is mijn volgende afspraak?", "read_personal_source"),
    ("Welke e-mails heb ik ontvangen?", "read_personal_source"),
    ("Hoe is het weer?", "use_vault_service"),
    ("Hoe warm is het in de woonkamer?", "use_vault_service"),
    ("Wat staat er op onze boodschappenlijst?", "beheer_gezinsbord"),
    ("Welke berekeningen heb je al geleerd?", "build_and_run_capability"),
    ("Welke GitHub issues staan er open?", "beheer_github_issues"),
    ("Wat is het recept voor de soep?", "beheer_gezins_kennisbank"),
    ("Stuur me dagelijks een weerbericht", "beheer_dagelijkse_automatiseringen"),
    ("Maak een dashboard met het weer", "maak_en_publiceer_creatie"),
    ("Pas de agenda op het wandscherm aan", "beheer_wandscherm"),
])
def test_local_source_outranks_incidental_mentions(hub, query, expected):
    result = hub.discover_tools_catalog(query)
    assert result["count"] and result["tools"][0]["name"] == expected
    if expected in ("read_personal_source", "use_vault_service"):
        assert result["count"] == 1

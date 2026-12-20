"""Reproduce the failed hand-off without touching a household, a service or its data."""
import json

import pytest

from eva.operations.aide2_engine import Aide2SelfEvolutionEngine
from eva.operations.aide2_source import prepare_patch
from eva.operations.mcp_plugins import UniversalIntegrationHub


@pytest.fixture
def hub(tmp_path):
    instance = UniversalIntegrationHub(tmp_path / "state")
    instance.aide2 = Aide2SelfEvolutionEngine(runtime_root=tmp_path / "state", repo_root=tmp_path)
    root = instance.aide2.eva_src_root
    (root / "operations").mkdir(parents=True)
    (root / "__init__.py").touch()
    (root / "operations/__init__.py").touch()
    (root / "operations/example.py").write_text("def label():\n    return 'old'\n")
    return instance


def call(hub, patch, test="", live=False):
    return hub.handle_aide2_tool({"actie": "zelf_update_broncode", "doel_pad_of_id": "operations/example.py",
                                  "nieuwe_code_of_json": patch, "test_cases_of_pytest": test, "pas_direct_toe": live})


def test_instruction_has_recoverable_read_then_unique_edit(hub):
    result = call(hub, json.dumps({"mode": "change", "function": "label", "instruction": "new output"}), live=True)
    assert result["status"] == "needs_source_patch" and result["installed"] is False
    matches = hub.handle_aide2_tool(result["next_read"])["matches"]
    assert matches[0]["relative_path"] == "operations/example.py"
    patch = json.dumps({"zoek": "'old'", "vervang": "'new'"})
    assert call(hub, patch, live=True)["status"] == "needs_behavior_test"
    test = "from eva.operations.example import label\ndef test_it():\n    assert label() == 'bad'"
    assert call(hub, patch, test)["status"] == "sandbox_rejected"
    check = call(hub, patch, test.replace("bad", "new"))
    assert check["ok"] and not check["installed"] and check["test_supplied"]
    assert "'old'" in hub.aide2.read_own_source("operations/example.py")["source_excerpt"]


@pytest.mark.parametrize("data", [
    '{"zoek":"", "vervang":"x"}', '{"zoek":"e", "vervang":"x"}', '{"zoek":"old","zoek":"new","vervang":"x"}',
    '{"zoek":"def","vervang":"def"}', '{"zoek":', '[]', '{}', '{"mode":"x"}', '{"operations/a.py":false}',
])
def test_bad_proposal_never_becomes_a_file(hub, data):
    assert call(hub, data, live=True)["status"] == "needs_source_patch"


def test_overlay_read_search_patch_and_dependencies_are_consistent(hub, tmp_path, monkeypatch):
    eng = hub.aide2
    active = tmp_path / "release.py"
    active.write_text("from eva.operations.factor import value\ndef label():\n    return 'current'\n")
    dependency = tmp_path / "factor.py"
    dependency.write_text("value = 7\n")
    eng.active_sources = {"operations/example.py": active, "operations/factor.py": dependency}
    assert eng.read_own_source("operations/example.py")["managed_release"]
    assert eng.search_own_source("current")["match_count"] == 1
    assert eng.search_own_source("old")["match_count"] == 0
    patch = json.dumps({"zoek": "'current'", "vervang": "value"})
    assert call(hub, patch, live=True)["status"] == "managed_release"
    monkeypatch.setenv("EVA_FAKE_CREDENTIAL", "should_not_be_inherited")
    check = call(hub, patch, "import os\nfrom eva.operations.example import label\nassert label()==7 and 'EVA_FAKE_CREDENTIAL' not in os.environ")
    assert check["ok"] and not check["installed"]
    assert prepare_patch(eng, "src/eva/operations/example.py", patch, proposal=True)[1]["status"] == "proposal_base_mismatch"


def test_maps_pr_assets_and_source_boundaries(hub, tmp_path):
    eng = hub.aide2
    for target in ("../outside.py", "/foo.py", "operations/../../outside.py", "application/conversation.py"):
        assert prepare_patch(eng, target, "x = 1")[1]["status"] == "protected_boundary_refused"
    outside = tmp_path / "other.py"
    outside.write_text("unique_private_text")
    (eng.eva_src_root / "operations/link.py").symlink_to(outside)
    assert not eng.read_own_source("operations/link.py")["ok"]
    assert eng.search_own_source("unique_private_text")["match_count"] == 0
    assert prepare_patch(eng, "", '{"a.py":"x=1","src/eva/a.py":"y=2"}')[1]
    assert len(prepare_patch(eng, "", '{"a.py":"x=1","b.py":"y=2"}')[0]) == 2
    asset = {"src/eva/adapters/api/site.js": "const a = 1;"}
    assert prepare_patch(eng, "", json.dumps(asset), proposal=True)[0] == asset

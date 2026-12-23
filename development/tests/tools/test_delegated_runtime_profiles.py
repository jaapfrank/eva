"""A working queue alone does not prove that the owner admitted its release."""
import json
from pathlib import Path
import sys

import pytest

from tools import check_delegated_runtime_profiles as check


@pytest.mark.parametrize("enabled,same,blocked", [(True, False, True), (True, True, False), (False, False, False)])
def test_installed_initiative_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                      capsys: pytest.CaptureFixture[str], enabled: bool,
                                      same: bool, blocked: bool) -> None:
    path = tmp_path / "initiative-mandate.json"
    key = "worker_profile_release_sha256"
    path.write_text(json.dumps({"enabled": enabled, "digital_work": {key: ("a" if same else "b") * 64}}))
    path.chmod(0o600)
    monkeypatch.delenv("EVA_INITIATIVE_MANDATE_FILE", raising=False)
    monkeypatch.setenv("EVA_MCP_AUTONOMY_MANDATE_FILE", str(tmp_path / "other.json"))

    def probe(*_: str) -> dict[str, object]:
        release = {key: "a" * 64}
        report: dict[str, object] = {"digital_work": release}
        exec(check.INITIATIVE_CHECK, {"Path": Path, "json": json, "digital_release": release, "report": report})
        return report

    monkeypatch.setattr(check, "installed_profiles", probe)
    monkeypatch.setattr(sys, "argv", ["check"])
    assert check.main() == int(blocked)
    output = json.loads(capsys.readouterr().out)
    assert output["mismatched_profiles"] == (["initiative_worker_profile"] if blocked else [])
    assert "b" * 64 not in str(output)


@pytest.mark.parametrize("reason", ["disabled", "isolated_drafts", "no_repair_authorization",
                                    "missing_tools", "configured"])
def test_opt_in_repair_preflight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                 capsys: pytest.CaptureFixture[str], reason: str) -> None:
    from types import SimpleNamespace

    path = tmp_path / "initiative-mandate.json"
    release = {"worker_profile_release_sha256": "a" * 64}
    tools = ["manage_own_runtime_repair", "write_programming_file"]
    allowed = ["save_private_draft"] if reason == "isolated_drafts" else tools
    path.write_text(json.dumps({"enabled": reason != "disabled",
        "digital_work": {**release, "capability_ids": allowed},
        "self_repair": {"enabled": reason != "no_repair_authorization", "authorization_source": "PRIVATE"}}))
    path.chmod(0o600)
    monkeypatch.setenv("EVA_INITIATIVE_MANDATE_FILE", str(path))
    monkeypatch.setattr(sys, "argv", ["check", "--require-self-repair"])

    def probe(container: str, role: str, *flags: str) -> dict[str, object]:
        assert flags == ("--require-self-repair",)
        installed = [] if role == "worker" and reason == "missing_tools" else tools
        report: dict[str, object] = {"digital_work": release}
        profile = SimpleNamespace(grant=lambda: SimpleNamespace(capability_ids=installed))
        exec(check.INITIATIVE_CHECK, {"Path": Path, "json": json, "digital_release": release,
                                      "digital_profile": profile, "report": report})
        return report

    monkeypatch.setattr(check, "installed_profiles", probe)
    assert check.main() == int(reason != "configured")
    output = capsys.readouterr().out
    assert "PRIVATE" not in output
    if reason != "configured":
        assert f"worker_repair_{reason}" in json.loads(output)["mismatched_profiles"]


@pytest.mark.parametrize("fault,reason", [
    ("none", None), ("reordered", None),
    ("stale_repair", "worker_repair_invalid_repair_profile"),
    ("stale_both", "initiative_worker_profile"),
    ("missing_installed", "worker_repair_missing_tools"),
    ("missing_required", "worker_repair_invalid_repair_profile"),
    ("null_profile", "worker_repair_invalid_repair_profile"),
    ("extra_tool", "worker_repair_invalid_repair_profile"),
    ("mixed_drafts", "worker_repair_invalid_repair_profile"),
    ("general_capabilities", "worker_repair_invalid_repair_profile"),
    ("maintenance", "worker_repair_invalid_repair_profile"),
    ("blank_authorization", "worker_repair_no_repair_authorization"),
    ("disabled", "worker_repair_no_repair_authorization"),
    ("different_selection", "repair_profile"), ("legacy_worker", "repair_profile"),
])
def test_separate_repair_profile_is_bound_to_the_isolated_draft_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    fault: str, reason: str | None,
) -> None:
    from types import SimpleNamespace

    path = tmp_path / "initiative-mandate.json"
    monkeypatch.setenv("EVA_INITIATIVE_MANDATE_FILE", str(path))
    monkeypatch.setattr(sys, "argv", ["check", "--require-self-repair"])
    key = "worker_profile_release_sha256"
    release = {key: "a" * 64}
    drafts = ["save_private_draft", "save_work_progress"]
    tools = ["manage_own_runtime_repair", "write_programming_file", "use_programming_tool", "read_own_component_source"]

    def probe(container: str, role: str, *flags: str) -> dict[str, object]:
        assert flags == ("--require-self-repair",)
        case = fault if role == "worker" else "none"
        general = {**release, "capability_ids": drafts}
        nested = {**release, "capability_ids": tools}
        repair = {"enabled": case != "disabled", "authorization_source": "PRIVATE", "digital_work": nested}
        data = {"enabled": True, "capabilities": [], "digital_work": general, "self_repair": repair}
        installed = drafts + tools
        if case in {"stale_repair", "stale_both"}:
            nested[key] = "b" * 64
            if case == "stale_both":
                general[key] = nested[key]
        elif case == "missing_installed":
            installed.remove("read_own_component_source")
        elif case == "missing_required":
            nested["capability_ids"] = tools[1:]
        elif case in {"null_profile", "legacy_worker"}:
            general["capability_ids"] = tools
            repair.pop("digital_work")
            if case == "null_profile":
                repair["digital_work"] = None  # An explicit null must never fall back to general work.
        elif case == "extra_tool":
            nested["capability_ids"] = tools + ["save_private_draft"]
        elif case == "mixed_drafts":
            general["capability_ids"] = drafts + ["write_programming_file"]
        elif case == "general_capabilities":
            data["capabilities"] = [{"action_name": "PRIVATE"}]
        elif case == "maintenance":
            data["component_maintenance"] = {"enabled": True}
        elif case == "blank_authorization":
            repair["authorization_source"] = " "
        elif case == "different_selection":
            nested["capability_ids"] = tools[:-1]
        elif case == "reordered":
            nested["capability_ids"] = tools[::-1]
        path.write_text(json.dumps(data))
        path.chmod(0o600)
        profile = SimpleNamespace(grant=lambda: SimpleNamespace(capability_ids=installed))
        report: dict[str, object] = {"digital_work": release}
        exec(check.INITIATIVE_CHECK, {"Path": Path, "json": json, "digital_release": release,
                                      "digital_profile": profile, "report": report})
        return report

    monkeypatch.setattr(check, "installed_profiles", probe)
    assert check.main() == int(reason is not None)
    output = capsys.readouterr().out
    assert "PRIVATE" not in output and "b" * 64 not in output
    differences = json.loads(output)["mismatched_profiles"]
    assert not any(name.startswith("core_repair_") for name in differences)
    if reason is not None:
        assert reason in differences

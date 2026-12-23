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

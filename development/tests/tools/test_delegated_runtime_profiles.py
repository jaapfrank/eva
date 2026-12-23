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

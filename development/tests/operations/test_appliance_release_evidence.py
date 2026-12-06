from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
from typing import Any

import pytest

from eva.operations import appliance_release_evidence as release

ROOT = Path(__file__).resolve().parents[3]
SHA = "1234567890abcdef" * 2 + "12345678"
REPO = {"id": 1324970870}


def run(**changes: object) -> dict[str, object]:
    return {
        "id": 1001, "run_number": 10, "run_attempt": 1, "workflow_id": 437066570,
        "head_sha": SHA, "head_branch": "main", "event": "push",
        "repository": REPO, "head_repository": REPO,
        "status": "completed", "conclusion": "success", **changes,
    }


@pytest.mark.parametrize("changes", [
    {"head_sha": "f" * 40}, {"head_branch": "feature"}, {"event": "pull_request"},
    {"workflow_id": 1}, {"repository": {"id": 123}}, {"head_repository": {"id": 1}},
    {"status": "in_progress", "conclusion": None}, {"conclusion": "failure"}, {"run_attempt": None},
])
def test_bad_proof_never_authorizes_install(changes: dict[str, object]) -> None:
    with pytest.raises(release.ReleaseEvidenceError):
        release.verified_run({"workflow_runs": [run(**changes)]}, SHA)


def test_current_exact_success_only() -> None:
    assert release.verified_run({"workflow_runs": [run()]}, SHA) == 1001
    with pytest.raises(release.ReleaseEvidenceError):
        release.verified_run({"workflow_runs": [run(), run(run_attempt=2, status="queued", conclusion=None)]}, SHA)
    with pytest.raises(release.ReleaseEvidenceError):
        release.verified_run({"workflow_runs": []}, SHA)
    assert release.verified_run({"workflow_runs": [run(status="queued"), run(id=1002, run_attempt=2)]}, SHA) == 1002


def test_transport_timeout_is_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise TimeoutError("synthetic API timeout")

    monkeypatch.setattr(release, "urlopen", unavailable)
    with pytest.raises(release.ReleaseEvidenceError, match="niet bereikbaar"):
        release.require_green_release(SHA)


def test_linux_embedded_verifier_is_identical() -> None:
    update = (ROOT / "deploy/appliance/update-eva.sh").read_text()
    embedded = update.split("<<'EVA_RELEASE_EVIDENCE_PY'\n", 1)[1].split(
        "\nEVA_RELEASE_EVIDENCE_PY\n", 1
    )[0]
    source = (ROOT / "src/eva/operations/appliance_release_evidence.py").read_text()
    assert embedded + "\n" == source


@pytest.mark.parametrize(("payload", "allowed"), [
    ({"workflow_runs": [run()]}, True),
    ({"workflow_runs": [run(), run(run_attempt=2, status="queued", conclusion=None)]}, False),
    ({"workflow_runs": [run(head_sha="f" * 40)]}, False),
    ({"workflow_runs": [run(head_repository={"id": 1})]}, False),
    ({"workflow_runs": []}, False),
])
def test_windows_gate_against_same_evidence(tmp_path: Path, payload: dict[str, object], allowed: bool) -> None:
    pwsh = shutil.which("pwsh")
    if pwsh is None:
        pytest.skip("PowerShell Core is not installed")
    fixture = tmp_path / "github.json"
    fixture.write_text(json.dumps(payload))
    script = tmp_path / "fixture.ps1"
    script.write_text('''
param([string]$Fixture, [string]$Sha, [string]$Updater)
function global:Invoke-RestMethod {
  param($Uri, $Method, [switch]$UseBasicParsing, $MaximumRedirection, $TimeoutSec, $Headers)
  if ($Uri -notlike "https://api.github.com/repos/jaapfrank/eva/actions/workflows/437066570/runs?*head_sha=$Sha*") {
    throw "unexpected test endpoint"
  }
  Get-Content -Raw -LiteralPath $Fixture | ConvertFrom-Json
}
& $Updater -CheckReleaseSha $Sha
''')
    result = subprocess.run(
        [pwsh, "-NoProfile", "-File", str(script), str(fixture), SHA,
         str(ROOT / "deploy/appliance/update-eva-wsl.ps1")],
        capture_output=True, text=True, check=False,
    )
    assert (result.returncode == 0) is allowed, result.stderr

from pathlib import Path
import subprocess
from typing import cast

from fastapi.testclient import TestClient
import pytest

from eva.adapters.api import app as core
from eva.adapters.api import appliance_wizard as wizard
from eva.adapters.api.runtime_source import RUNTIME_SOURCE_PATH, capture_source_commit
from eva.application.appliance_setup import ApplianceSetupPort


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), "-c", "user.name=Eva test", "-c",
         "user.email=eva@example.invalid", *args], text=True,
    ).strip()


@pytest.fixture
def checkout(tmp_path: Path) -> tuple[Path, Path, Path, str]:
    repo = tmp_path / "checkout"
    folder = repo / "src/eva/adapters/api"
    folder.mkdir(parents=True)
    core_file, wizard_file = folder / "app.py", folder / "appliance_wizard.py"
    core_file.write_text("# core one\n")
    wizard_file.write_text("# wizard one\n")
    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "first")
    return repo, core_file, wizard_file, git(repo, "rev-parse", "HEAD")


def test_running_apps_keep_startup_identity_after_checkout_changes(checkout, monkeypatch) -> None:
    repo, core_file, wizard_file, first = checkout
    monkeypatch.setattr(core, "__file__", str(core_file))
    monkeypatch.setattr(wizard, "__file__", str(wizard_file))

    class LocalSetup:
        def client_permitted(self, host: str | None) -> bool:
            return host == "127.0.0.1"

    def core_app():
        return core.create_app(cast(core.MemoryRecallRuntime, object()))

    def wizard_app():
        return wizard.create_appliance_wizard_app(cast(ApplianceSetupPort, LocalSetup()))

    old_core, old_wizard = core_app(), wizard_app()
    core_file.write_text("# core two\n")
    wizard_file.write_text("# wizard two\n")
    git(repo, "commit", "-qam", "second")
    second = git(repo, "rev-parse", "HEAD")
    assert first != second

    for app, sha, health in (
        (old_core, first, "/healthz"), (old_wizard, first, "/pair"),
        (core_app(), second, "/healthz"), (wizard_app(), second, "/pair"),
    ):
        loopback = TestClient(app, client=("127.0.0.1", 50000))
        assert loopback.get(health).status_code == 200
        proof = loopback.get(RUNTIME_SOURCE_PATH)
        assert proof.status_code == 200 and proof.text == sha
        assert proof.headers["Cache-Control"] == "no-store"
        lan = TestClient(app, client=("192.168.10.25", 50000))
        response = lan.get(RUNTIME_SOURCE_PATH, headers={"X-Forwarded-For": "127.0.0.1"})
        assert response.status_code == 404 and not response.text


def test_unproven_install_stays_healthy_without_release_evidence(checkout, monkeypatch) -> None:
    repo, core_file, _, first = checkout
    monkeypatch.setattr(core, "__file__", str(core_file))
    assert capture_source_commit(str(core_file)) == first
    core_file.write_text("# local edit\n")
    core_app = core.create_app(cast(core.MemoryRecallRuntime, object()))
    loopback = TestClient(core_app, client=("127.0.0.1", 50000))
    assert loopback.get("/healthz").json() == {"status": "alive"}
    proof = loopback.get(RUNTIME_SOURCE_PATH)
    assert proof.status_code == 503 and not proof.text
    git(repo, "checkout", "--", str(core_file))
    untracked = core_file.parent / "untracked.py"
    untracked.write_text("# local override\n")
    assert capture_source_commit(str(core_file)) is None
    assert capture_source_commit(str(repo / "site-packages/eva/app.py")) is None
    untracked.unlink()
    monkeypatch.setenv("GIT_DIR", str(repo / "absent"))
    assert capture_source_commit(str(core_file)) == first
    monkeypatch.setenv("PATH", str(repo / "absent"))
    assert capture_source_commit(str(core_file)) is None


@pytest.mark.parametrize("path", ["/internal/v1/dashboard", "/internal/v1/dashboard/conversation"])
def test_dashboard_documents_keep_liveness_separate_from_storage(path):
    available = True
    queried = []
    def database_available():
        queried.append(True)
        return available

    token = "fixture-dashboard-" + "x" * 40
    core_app = core.create_app(cast(core.MemoryRecallRuntime, object()),
                               dashboard_access_token=token, database_available=database_available)
    client = TestClient(core_app)
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get(path).status_code == 401
    assert queried == []
    assert client.get(path, headers=headers).status_code == 200
    available = False
    response = client.get(path, headers=headers)
    assert response.status_code == 503
    assert response.json() == {"detail": "Core conversation storage unavailable"}
    assert response.headers["Cache-Control"] == "no-store"
    assert client.get("/healthz").json() == {"status": "alive"}
    available = True
    assert client.get(path, headers=headers).status_code == 200

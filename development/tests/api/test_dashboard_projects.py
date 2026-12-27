"""Private projects are read only through the bound local owner route."""
from datetime import datetime, UTC
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from eva.adapters.api.dashboard_access import DashboardAccess
from eva.adapters.api.dashboard_work import install_dashboard_work, is_private_work_path
from eva.bootstrap import dashboard_projects as projects
from tests.api.test_dashboard_work import FIXTURE_TOKEN, owner_work_headers

PATH = "/internal/v1/dashboard/work/projects"
HEADERS = owner_work_headers("POST", PATH)


@pytest.fixture()
def client():
    app = FastAPI()
    install_dashboard_work(app, access=DashboardAccess(FIXTURE_TOKEN), runtime=object())
    return TestClient(app, client=("127.0.0.1", 51000))


def test_access_and_selection_are_not_browser_controlled(monkeypatch, client):
    calls = []
    monkeypatch.setattr(projects, "project_overview", lambda runtime: calls.append(1) or {"projects": []})
    assert is_private_work_path(PATH)
    assert client.post(PATH, json={}).status_code == 401
    assert client.post(PATH, json={}, headers=owner_work_headers("POST", PATH + "/other")).status_code == 403
    assert client.post(PATH, json={}, headers={**HEADERS, "origin": "http://other.invalid"}).status_code == 403
    assert client.post(PATH + "?id=other", json={}, headers=HEADERS).status_code == 422
    assert client.post(PATH, json={"path": "/tmp"}, headers=HEADERS).status_code == 422
    assert not calls
    assert client.post(PATH, json={}, headers=HEADERS).headers["cache-control"] == "no-store"
    assert calls == [1]


@pytest.fixture()
def owner(monkeypatch):
    service = SimpleNamespace(owner_principal_id="owner", principal_binding_id="bound",
        validate_authority=lambda turn: None, now=lambda: datetime(2026, 12, 1, tzinfo=UTC))
    monkeypatch.setattr(projects, "owner_turn", lambda runtime: (service, SimpleNamespace(principal_id="owner")))
    monkeypatch.setattr(projects, "_member", lambda *args: ("private", "owner", "", "", "bound"))
    monkeypatch.setattr(projects, "guest_present", lambda: False)
    monkeypatch.setattr(projects, "_preferences", lambda member: {"secret": "never_send"})
    return service


def test_response_has_only_permitted_metadata(monkeypatch, client, owner):
    monkeypatch.setattr(projects, "project_snapshots", lambda *args: [
        {"project_id": "a", "kind": "git", "name": "Alpha", "status": "recent", "branch": "main",
         "path": "never_send", "recent_local_commits": [{"at": "2026-11-30T12:00:00Z",
            "revision": "a" * 12, "subject": "Eerste", "email": "never_send"}]},
        {"project_id": "b", "kind": "outputs", "name": "Beta", "status": "unknown", "path": "never_send"}])
    response = client.post(PATH, json={}, headers=HEADERS)
    assert response.status_code == 200 and "never_send" not in response.text
    a, b = response.json()["projects"]
    assert a["latest"]["subject"] == "Eerste" and "output_count" not in b


def test_guest_or_other_binding_cannot_start_a_read(monkeypatch, owner):
    monkeypatch.setattr(projects, "project_snapshots", lambda *args: pytest.fail("unscoped read"))
    monkeypatch.setattr(projects, "guest_present", lambda: True)
    assert not projects.project_overview(None)["projects"]
    monkeypatch.setattr(projects, "guest_present", lambda: False)
    owner.principal_binding_id = "reassigned"
    assert not projects.project_overview(None)["projects"]


def test_revocation_during_read_clears_the_response(monkeypatch, client, owner):
    monkeypatch.setattr(projects, "project_snapshots", lambda *args: [
        {"project_id": "a", "kind": "outputs", "name": "hidden", "status": "unknown"}])
    states = iter([False, True])
    monkeypatch.setattr(projects, "guest_present", lambda: next(states))
    assert not projects.project_overview(None)["projects"]
    monkeypatch.setattr(projects, "guest_present", lambda: False)
    def revoked(_):
        raise RuntimeError("never_send")
    owner.validate_authority = revoked
    response = client.post(PATH, json={}, headers=HEADERS)
    assert response.status_code == 503 and "never_send" not in response.text and "hidden" not in response.text

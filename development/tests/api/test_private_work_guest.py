"""Owner credentials do not override the cockpit privacy shield."""
import os
from types import SimpleNamespace
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from eva.adapters.api.dashboard_access import DashboardAccess
from eva.adapters.api.dashboard_work import install_dashboard_work
from eva.bootstrap import private_followup
from tests.api.test_dashboard_work import FIXTURE_TOKEN, owner_work_headers, _local_headers


def client_for(callback):
    app = FastAPI()
    install_dashboard_work(app, access=DashboardAccess(FIXTURE_TOKEN),
        runtime=SimpleNamespace(dashboard_delegated_work=callback))
    return TestClient(app, client=("127.0.0.1", 51000))


def call(client, action):
    url = "/internal/v1/dashboard/work"
    if action == "list":
        return client.get(url, headers=owner_work_headers("GET", url))
    if action in {"poll", "history", "ack"}:
        data = {"work_id": "work:1", "operation_id": "a" * 64} if action == "ack" else {}
        return client.post(url + "/return/" + action, headers=_local_headers(action), json=data)
    url += "/" + action
    return client.post(url, headers=owner_work_headers("POST", url), json={"work_id": "work:1"})


@pytest.mark.parametrize("operation", ["list", "get", "result", "resume", "poll", "history", "ack"])
@pytest.mark.parametrize("at_start", [True, False])
def test_shield_before_and_after_private_work(monkeypatch, operation, at_start):
    calls = []
    monkeypatch.setattr(private_followup, "guest_present", lambda: at_start or bool(calls))

    def callback(*args, **kwargs):
        calls.append(args)
        return {"private": "sensitive-source"}

    result = call(client_for(callback), operation)
    assert result.status_code == 403 and "sensitive-source" not in result.text
    assert result.headers["cache-control"] == "no-store"
    assert len(calls) == (0 if at_start else 1)


@pytest.mark.parametrize("before,after", [(True, True), (True, False), (False, True)])
def test_authenticated_halt_stays_available_without_work_details(monkeypatch, before, after):
    calls = []
    monkeypatch.setattr(private_followup, "guest_present", lambda: after if calls else before)

    def callback(operation, work_id):
        calls.append((operation, work_id))
        return {"status": "not_found", "work": {"task": "sensitive-source", "stop_requested": True}}

    reply = call(client_for(callback), "stop")
    assert calls == [("stop", "work:1")]
    assert reply.status_code == 200 and reply.json() == {"operation": "stop", "private_view": False}


@pytest.mark.parametrize("filename", ["model-providers/household-head-state.json", "appliance-state.json"])
@pytest.mark.parametrize("bad", ["{", "[]", "nested", "link", "denied"])
def test_unreadable_privacy_source_is_not_owner_clearance(tmp_path, monkeypatch, filename, bad):
    root = tmp_path / "instance"
    mp = root / "work/model-providers"
    mp.mkdir(parents=True)
    monkeypatch.setenv("EVA_DATA_DIR", str(root))
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(mp))
    path = root / "work" / filename
    calls = []

    def callback(*args):
        calls.append(args)
        return {"private": "sensitive-source"}

    client = client_for(callback)
    assert call(client, "list").status_code == 200
    calls.clear()
    denied = []
    if bad == "link":
        path.symlink_to(tmp_path / "missing")
    elif bad == "nested":
        path.write_text('{"guest_shield":[],"living":[]}')
    elif bad == "denied":
        path.write_text("{}")

        def block_target(reader):
            def read(p, *args, **kwargs):
                if p == path:
                    denied.append(p)
                    raise PermissionError()
                return reader(p, *args, **kwargs)
            return read

        # The household shield opens a checked descriptor. The appliance
        # switch is also checked via pathlib by the legacy state reader.
        monkeypatch.setattr(os, "open", block_target(os.open))
        monkeypatch.setattr(type(path), "read_text", block_target(type(path).read_text))
    else:
        path.write_text(bad)
    response = call(client, "list")
    if bad == "denied":
        assert denied, "the privacy source was never denied"
    assert response.status_code == 403
    assert not calls
    assert call(client, "stop").json() == {"operation": "stop", "private_view": False}
    assert len(calls) == 1


@pytest.mark.parametrize("stage", ["open", "guest", "changed", "revoked"])
def test_work_privacy_checks_binding_without_reading_work(monkeypatch, stage):
    from eva.bootstrap import dashboard_work_context
    checked = []
    monkeypatch.setattr(private_followup, "guest_present",
        lambda: stage == "guest" or (stage == "changed" and bool(checked)))

    def verify(runtime):
        checked.append(True)
        if stage == "revoked":
            raise ValueError("private diagnostic")

    monkeypatch.setattr(dashboard_work_context, "owner_turn", verify)
    client = client_for(lambda *args: pytest.fail("unexpected work access"))
    url = "/internal/v1/dashboard/work/privacy"
    headers = owner_work_headers("POST", url)
    assert client.post(url, json={}).status_code == 401
    assert client.post(url, json={}, headers=owner_work_headers("POST", "/internal/v1/dashboard/work")).status_code == 403
    assert client.post(url + "?owner=other", json={}, headers=headers).status_code == 422
    assert client.post(url, json={"owner": "other"}, headers=headers).status_code == 422
    assert client.post(url, json={}, headers={**headers, "Origin": "https://other.invalid"}).status_code == 403
    reply = client.post(url, json={}, headers=headers)
    assert reply.headers["cache-control"] == "no-store"
    assert reply.status_code == (200 if stage == "open" else 403)
    assert "private diagnostic" not in reply.text
    if stage == "open":
        assert reply.json() == {"state": "private"}
    assert len(checked) == (0 if stage == "guest" else 1)

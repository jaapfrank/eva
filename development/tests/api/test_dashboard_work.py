import hmac

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from eva.adapters.api.dashboard_access import DashboardAccess
from eva.adapters.api.dashboard_work import install_dashboard_work



FIXTURE_TOKEN = "x" * 40


def owner_work_headers(method: str, url: str) -> dict[str, str]:
    pathname = url.partition("?")[0]
    message = f"eva-local-work-route-v1\n{method}\n{pathname}".encode()
    proof = hmac.new(FIXTURE_TOKEN.encode(), message, "sha256").hexdigest()
    return {"Authorization": f"Bearer {FIXTURE_TOKEN}", "X-Eva-Local-Work-Proof": proof}


def test_work_controls_delegate_and_reject_browser_scope():
    calls = []
    class Runtime:
        def dashboard_delegated_work(self, operation, work_id):
            calls.append((operation, work_id))
            return {"contract": "EvaDelegatedWorkOwnerResult/v1", "operation": operation,
                    "work": {"work_id": work_id, "state": "stopped"}}
    app = FastAPI()
    install_dashboard_work(app, access=DashboardAccess(FIXTURE_TOKEN), runtime=Runtime())
    client = TestClient(app, client=("127.0.0.1", 51000))
    url = "/internal/v1/dashboard/work"
    assert client.get(url).status_code == 401
    assert client.get(url, headers={"Authorization": f"Bearer {FIXTURE_TOKEN}"}).status_code == 403
    assert client.post(url + "/result", headers=owner_work_headers("GET", url),
                       json={"work_id": "work:owned"}).status_code == 403
    assert client.get(url, headers=owner_work_headers("GET", url)).status_code == 200
    for operation in ("get", "result", "stop", "resume"):
        response = client.post(url + "/" + operation, headers=owner_work_headers("POST", url + "/" + operation), json={"work_id": "work:owned"})
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
    assert calls == [("list", None)] + [(op, "work:owned") for op in ("get", "result", "stop", "resume")]
    calls.clear()
    assert client.get(url + "?principal_id=other", headers=owner_work_headers("GET", url)).status_code == 422
    for payload in ({"work_id": "owned", "owner": "other"}, {"work_id": []}, {}, {"work_id": ""}):
        assert client.post(url + "/stop", headers=owner_work_headers("POST", url + "/stop"), json=payload).status_code == 422
    assert client.post(url + "/start", headers=owner_work_headers("POST", url + "/start"), json={"work_id": "owned"}).status_code == 422
    assert client.post(url + "/stop?tenant_id=other", headers=owner_work_headers("POST", url + "/stop"), json={"work_id": "owned"}).status_code == 422
    assert not calls


def test_access_denial_and_failure_expose_no_detail():
    class Denied:
        def require_local_work(self, request):
            raise HTTPException(403, "owner required")
    class Runtime:
        def dashboard_delegated_work(self, operation, work_id):
            raise RuntimeError("private diagnostic must not escape")
    app = FastAPI()
    install_dashboard_work(app, access=Denied(), runtime=Runtime())
    client = TestClient(app, client=("127.0.0.1", 51000))
    assert client.get("/internal/v1/dashboard/work").status_code == 403
    assert client.post("/internal/v1/dashboard/work/stop", json={"work_id": "x"}).status_code == 403
    app = FastAPI()
    install_dashboard_work(app, access=DashboardAccess(FIXTURE_TOKEN), runtime=Runtime())
    url = "/internal/v1/dashboard/work"
    response = TestClient(app, client=("127.0.0.1", 51000)).get(url, headers=owner_work_headers("GET", url))
    assert response.status_code == 503 and "private diagnostic" not in response.text


RETURN_ROOT = "/internal/v1/dashboard/work/return/"


def _local_headers(operation: str) -> dict[str, str]:
    proof = hmac.new(FIXTURE_TOKEN.encode(), f"eva-local-work-return-v1\n{operation}".encode(), "sha256")
    return {"Authorization": f"Bearer {FIXTURE_TOKEN}", "X-Eva-Local-Work-Proof": proof.hexdigest()}


def test_private_return_controls_reject_scope_and_preserve_claim_identity():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from eva.adapters.api.dashboard_access import DashboardAccess
    from eva.adapters.api.dashboard_work import install_dashboard_work
    calls = []
    class Runtime:
        def dashboard_delegated_work(self, operation, **identity):
            calls.append((operation, identity))
            return {'contract': 'EvaPrivateWorkReturn/v1', 'status': 'acknowledged'}
    app = FastAPI()
    install_dashboard_work(app, access=DashboardAccess(FIXTURE_TOKEN), runtime=Runtime())
    client = TestClient(app, client=("127.0.0.1", 51000))
    identity = {"work_id": "work:1", "operation_id": "a" * 64}
    assert client.post(RETURN_ROOT + "poll", json={}).status_code == 401
    assert client.post(RETURN_ROOT + "poll", headers={"Authorization": f"Bearer {FIXTURE_TOKEN}"},
                       json={}).status_code == 403
    assert client.post(RETURN_ROOT + "ack", headers=_local_headers("poll"), json=identity).status_code == 403
    unrelated = TestClient(app, client=("192.168.10.2", 51000))
    assert unrelated.post(RETURN_ROOT + "poll", headers=_local_headers("poll"), json={}).status_code == 403
    assert client.post(RETURN_ROOT + "poll", headers=_local_headers("poll"),
                       json={"owner": "other"}).status_code == 422
    assert not calls
    assert client.post(RETURN_ROOT + "poll", headers=_local_headers("poll"), json={}).status_code == 200
    assert client.post(RETURN_ROOT + "ack", headers=_local_headers("ack"), json=identity).status_code == 200
    assert calls == [("return_poll", {}), ("return_ack", identity)]


def test_history_is_read_only_server_bound_and_not_cacheable():
    calls = []
    class Runtime:
        def dashboard_delegated_work(self, operation, **payload):
            calls.append((operation, payload))
            return {"contract": "EvaPrivateWorkReturn/v1", "status": "history", "results": []}
    app = FastAPI()
    install_dashboard_work(app, access=DashboardAccess(FIXTURE_TOKEN), runtime=Runtime())
    client = TestClient(app, client=("127.0.0.1", 51000))
    path = "/internal/v1/dashboard/work/return/"
    response = client.post(path + "history", headers=_local_headers("history"), json={})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert calls == [("return_history", {})]
    for url, payload in [(path + "history", {"owner": "other"}),
                         (path + "history?owner=other", {}), (path + "replay", {})]:
        op = url.partition("?")[0].rsplit("/", 1)[-1]
        assert client.post(url, headers=_local_headers(op), json=payload).status_code == 422
    assert len(calls) == 1


def test_trace_needs_local_proof_for_this_route_and_no_browser_scope(monkeypatch):
    calls = []
    def history(runtime):
        calls.append(True)
        return {"traces": ["fixture"]}

    monkeypatch.setattr("eva.bootstrap.dashboard_learning.conversation_history", history)
    app = FastAPI()
    install_dashboard_work(app, access=DashboardAccess(FIXTURE_TOKEN), runtime=object())
    url = "/internal/v1/dashboard/work/traces"
    client = TestClient(app, client=("127.0.0.1", 51000))
    headers = owner_work_headers("POST", url)
    assert client.post(url, json={}).status_code == 401
    assert client.post(url, json={}, headers={"Authorization": headers["Authorization"]}).status_code == 403
    assert client.post(url, json={}, headers=owner_work_headers("POST", url + "_other")).status_code == 403
    assert client.post(url, json={}, headers={**headers, "Origin": "https://other.invalid"}).status_code == 403
    assert client.post(url, json={"owner": "other"}, headers=headers).status_code == 422
    assert client.post(url + "?scope=other", json={}, headers=headers).status_code == 422
    assert TestClient(app, client=("192.0.2.1", 51000)).post(url, json={}, headers=headers).status_code == 403
    assert not calls
    response = client.post(url, json={}, headers=headers)
    assert response.json() == {"traces": ["fixture"]} and response.headers["cache-control"] == "no-store"
    assert calls == [True]


def test_spoken_work_requires_local_proof_and_rechecks_private_view(monkeypatch):
    from eva.adapters.api import dashboard_work
    from eva.bootstrap import dashboard_work_context, delegated_work_commands

    runtime = object()
    app = FastAPI()
    install_dashboard_work(app, access=DashboardAccess(FIXTURE_TOKEN), runtime=runtime)
    client = TestClient(app, client=("127.0.0.1", 51000))
    path = "/internal/v1/dashboard/work/spoken"
    data = {"text": "Is de kaart klaar?"}
    assert client.post(path, headers={"Authorization": f"Bearer {FIXTURE_TOKEN}"}, json=data).status_code == 403
    headers = owner_work_headers("POST", path)
    assert client.post(path, headers=headers, json={**data, "owner": "other"}).status_code == 422
    monkeypatch.setattr(dashboard_work_context, "owner_turn", lambda rt, text: (rt, text))
    monkeypatch.setattr(dashboard_work_context, "_validate_current", lambda *a: None)
    monkeypatch.setattr(delegated_work_commands, "wall_task_reply", lambda rt, turn, **kw: turn)
    monkeypatch.setattr(dashboard_work, "require_private_view", lambda: None)
    assert client.post(path, headers=headers, json=data).json() == data
    checks = iter([True, False])
    def privacy():
        if not next(checks):
            raise HTTPException(403)
    monkeypatch.setattr(dashboard_work, "require_private_view", privacy)
    assert client.post(path, headers=headers, json=data).status_code == 403


def test_spoken_room_requires_its_own_host_proof_and_rechecks_owner_privacy(monkeypatch):
    from unittest.mock import Mock
    from eva.adapters.api import dashboard_work
    from eva.bootstrap import room_facts

    app = FastAPI()
    runtime = Mock()
    install_dashboard_work(app, access=DashboardAccess(FIXTURE_TOKEN), runtime=runtime)
    client = TestClient(app, client=("127.0.0.1", 51000))
    path = "/internal/v1/dashboard/work/spoken-room"
    headers = owner_work_headers("POST", path)
    payload = {"text": "Hoe warm is het in huis?", "audience_mode": "owner"}
    lookup = Mock(return_value=room_facts.RoomMeasurement("In huis is het nu 21 graden."))
    monkeypatch.setattr(room_facts, "spoken_room_answer", lookup)
    wrong = owner_work_headers("POST", "/internal/v1/dashboard/work/spoken")
    assert client.post(path, headers=wrong, json=payload).status_code == 403
    remote = TestClient(app, client=("192.168.10.2", 51000))
    assert remote.post(path, headers=headers, json=payload).status_code == 403
    for data in ({"text": payload["text"]}, dict(payload, text=42), dict(payload, member_id="x"),
                 dict(payload, audience_mode="household_member"), dict(payload, text="x" * 241)):
        assert client.post(path, headers=headers, json=data).status_code == 422
    assert client.post(path + "?scope=owner", headers=headers, json=payload).status_code == 422
    lookup.assert_not_called()
    privacy = Mock(side_effect=[None, HTTPException(403)])
    monkeypatch.setattr(dashboard_work, "require_private_view", privacy)
    refused = client.post(path, headers=headers, json=payload)
    assert refused.status_code == 403 and "21 graden" not in refused.text
    lookup.assert_called_once_with(runtime, payload["text"], "owner")
    lookup.return_value = None
    guest = client.post(path, headers=headers, json=dict(payload, audience_mode="guest"))
    assert guest.json() == {"text": None} and guest.headers["cache-control"] == "no-store"
    assert privacy.call_count == 2
    lookup.assert_called_with(runtime, payload["text"], "guest")
    lookup.return_value = room_facts.RoomUnavailable("Welke kamer bedoel je?")
    guest = client.post(path, headers=headers, json=dict(payload, audience_mode="guest"))
    assert guest.json() == {"text": "Welke kamer bedoel je?"}


def test_spoken_reference_is_once_only_and_expires(monkeypatch):
    from eva.adapters.api import dashboard_work
    from eva.bootstrap import dashboard_work_context, delegated_work_commands

    app = FastAPI()
    install_dashboard_work(app, access=DashboardAccess(FIXTURE_TOKEN), runtime=object())
    client = TestClient(app, client=("127.0.0.1", 51000))
    path = "/internal/v1/dashboard/work/spoken"
    headers = owner_work_headers("POST", path)
    calls = []
    now = [1.0]
    def lookup(runtime, turn, *, spoken_reference, remember):
        calls.append(spoken_reference)
        if spoken_reference:
            assert spoken_reference == ("owner", "kaart", "execution")
            return "Gestopt."
        remember(("owner", "kaart", "execution"))
        return "Gestart."
    monkeypatch.setattr(dashboard_work_context, "owner_turn", lambda rt, text: (rt, text))
    monkeypatch.setattr(dashboard_work_context, "_validate_current", lambda *a: None)
    monkeypatch.setattr(delegated_work_commands, "wall_task_reply", lookup)
    monkeypatch.setattr(dashboard_work, "monotonic", lambda: now[0])
    monkeypatch.setattr(dashboard_work, "require_private_view", lambda: None)
    def ask(**payload):
        return client.post(path, headers=headers, json=payload).json()
    first = ask(text="Is de kaart klaar?")
    assert first["text"] == "Gestart." and len(first["task_ref"]) == 32
    assert ask(text="Is het klaar?", task_ref=first["task_ref"]) == {"text": "Gestopt."}
    assert ask(text="Is het klaar?", task_ref=first["task_ref"]) == {"text": None}
    second = ask(text="Is de kaart klaar?")
    now[0] += 300
    assert ask(text="Is het klaar?", task_ref=second["task_ref"]) == {"text": None}
    assert len(calls) == 3

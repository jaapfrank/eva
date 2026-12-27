"""Owner-only secret intake; no provider, model or application is contacted."""
import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from eva.adapters.api.dashboard_access import DashboardAccess
from eva.contracts.canonical_json import canonical_sha256


def test_package_setup_redacts_secrets_and_rechecks_owner_after_body(monkeypatch):
    import eva.adapters.api.dashboard_packages as routes
    import eva.bootstrap.dashboard_work_context as authority
    turn = SimpleNamespace(tenant_id='tenant', installation_id='installation', principal_id='owner')
    scope = canonical_sha256(vars(turn))
    turn.conversation_id = "dashboard:fixture"
    monkeypatch.setattr("eva.bootstrap.private_followup.guest_present", lambda: False)
    calls = []
    allowed = [True]
    def owner(runtime):
        if not allowed[0]: raise ValueError('revoked')
        return object(), turn
    def post(path, payload, **kwargs):
        calls.append(payload)
        if payload['action'] == 'describe':
            return {'name': 'fixture-package', 'state': 'waiting_for_configuration',
                'schema': {'properties': {'CLIENT_ID': {'type': 'string'}}}, 'environment': {'CLIENT_ID': '<not markup>'},
                'secret_names': ['CLIENT_SECRET'], 'configured_secrets': [], 'installed': False, 'activation_available': True}
        return {'saved': True, 'installed': False}
    monkeypatch.setattr(routes, 'configured_component_evaluator', lambda: SimpleNamespace(owned_package_scopes=(scope,), _post=post))
    monkeypatch.setattr(authority, 'owner_turn', owner)
    app = FastAPI(); routes.install_dashboard_packages(app, access=DashboardAccess(token='a' * 48), runtime=object())
    base = '/internal/v1/dashboard/owned-packages/' + 'b' * 64
    with TestClient(app) as client:
        assert client.get(base).status_code == 401
        headers = {'Authorization': 'Bearer ' + 'a' * 48}
        page = client.get(base, headers=headers)
        assert page.status_code == 200 and '&lt;not markup&gt;' in page.text
        assert page.headers['cache-control'] == 'no-store' and 'frame-ancestors' in page.headers['content-security-policy']
        view = json.loads(page.text.split('const info=', 1)[1].split(';\n', 1)[0])['view']
        result = client.post(base + '/save', headers=headers, json={'view': view, 'environment': {'CLIENT_ID': 'client'}, 'secret_values': {'CLIENT_SECRET': 'private-fixture'}})
        assert result.status_code == 200 and 'private-fixture' not in result.text
        assert calls[-1]['secret_values'] == {'CLIENT_SECRET': 'private-fixture'}
        before = len(calls)
        assert client.post(base + '/save', headers={**headers, 'Origin': 'https://foreign.invalid'}, json={}).status_code == 403
        assert len(calls) == before
        async def body(*args):
            allowed[0] = False
            return {'view': view, 'environment': {}, 'secret_values': {}}
        monkeypatch.setattr(routes, 'read_small_json_request', body)
        assert client.post(base + '/save', headers=headers, json={}).status_code == 403
        assert len(calls) == before


def test_read_only_dashboard_does_not_enable_package_mutation(monkeypatch):
    import eva.adapters.api.dashboard_packages as routes
    monkeypatch.setattr(routes, 'configured_component_evaluator', lambda: SimpleNamespace(owned_package_scopes=('a' * 64,)))
    app = FastAPI(); routes.install_dashboard_packages(app, access=DashboardAccess(), runtime=object())
    with TestClient(app) as client:
        assert client.get('/internal/v1/dashboard/owned-packages/' + 'b' * 64).status_code == 503


def test_package_page_uses_real_dashboard_owner_and_rechecks_after_description(monkeypatch):
    from uuid import UUID
    import eva.adapters.api.dashboard_packages as routes
    from eva.bootstrap import private_followup

    owner, binding = UUID(int=1), UUID(int=2)
    service = SimpleNamespace(owner_principal_id=owner, principal_binding_id=binding,
                              validate_authority=lambda turn: None)
    runtime = SimpleNamespace(_runtime_tenant_id="tenant", _runtime_installation_id="installation",
                              _dashboard_owner_principal_id=owner, _dashboard_principal_binding_id=binding,
                              _delegated_work_owner_service=service)
    scope = canonical_sha256(dict(tenant_id="tenant", installation_id="installation", principal_id=str(owner)))
    calls = []
    changes = []
    guest = [False]
    monkeypatch.setattr(private_followup, "guest_present", lambda: guest[0])

    def describe(path, payload, **kwargs):
        assert payload["action"] == "describe" and payload["scope_sha256"] == scope
        calls.append(path)
        if changes:
            changes.pop()()
        return dict(name="PrivateFixture", state="waiting_for_configuration", schema={}, environment={},
                    secret_names=[], configured_secrets=[], installed=False, activation_available=False)

    evaluator = SimpleNamespace(owned_package_scopes=(scope,), _post=describe)
    monkeypatch.setattr(routes, "configured_component_evaluator", lambda: evaluator)
    app = FastAPI()
    routes.install_dashboard_packages(app, access=DashboardAccess(token="a" * 48), runtime=runtime)
    base = "/internal/v1/dashboard/owned-packages/" + "b" * 64
    with TestClient(app, headers={"Authorization": "Bearer " + "a" * 48}) as client:
        page = client.get(base)
        assert page.status_code == 200
        view = json.loads(page.text.split("const info=", 1)[1].split(";\n", 1)[0])["view"]
        assert client.post(base + "/privacy", json={"view": view}).json() == {"state": "private"}
        assert client.post(base + "/start", json={}).status_code == 403
        guest[0] = True
        assert client.get(base).status_code == 403
        guest[0] = False
        runtime._dashboard_principal_binding_id = UUID(int=3)
        assert client.get(base).status_code == 403
        runtime._dashboard_principal_binding_id = binding
        assert len(calls) == 1

        def switch():
            runtime._dashboard_principal_binding_id = service.principal_binding_id = UUID(int=4)

        switch()
        for action in ("privacy", "save", "start"):
            assert client.post(base + "/" + action, json={"view": view}).status_code == 403
        assert len(calls) == 1
        runtime._dashboard_principal_binding_id = service.principal_binding_id = binding
        for change in (switch, lambda: guest.__setitem__(0, True)):
            changes.append(change)
            response = client.get(base)
            assert response.status_code == 403 and "PrivateFixture" not in response.text
        assert len(calls) == 3


def test_paired_screen_does_not_forward_package_setup(tmp_path, monkeypatch):
    from tests.api.test_appliance_wizard import _service, _paired_client

    service = _service(tmp_path)
    forwarded = []
    client = _paired_client(service)
    monkeypatch.setattr(service, "open_dashboard_stream", lambda **kw: forwarded.append(kw))
    base = "/internal/v1/dashboard/owned-packages/" + "a" * 64
    for suffix in ("", "/callback?state=fixture"):
        assert client.get(base + suffix).status_code == 403
    for action in ("/start", "/save"):
        assert client.post(base + action, json={}).status_code == 403
    assert not forwarded


def test_package_browser_forgets_fields_after_denial_or_guest(monkeypatch):
    import pytest
    import eva.adapters.api.dashboard_packages as routes
    from eva.bootstrap import dashboard_work_context, private_followup

    from pathlib import Path
    import os
    pw = pytest.importorskip("playwright.sync_api")
    turn = SimpleNamespace(tenant_id="tenant", installation_id="installation", principal_id="owner")
    scope = canonical_sha256(vars(turn))
    turn.conversation_id = "dashboard:fixture"
    monkeypatch.setattr(private_followup, "guest_present", lambda: False)
    monkeypatch.setattr(dashboard_work_context, "owner_turn", lambda _: (object(), turn))
    state = dict(name="PrivateFixture", state="waiting", schema={}, environment={},
                 secret_names=["SECRET"], configured_secrets=[], installed=False, activation_available=False)
    monkeypatch.setattr(routes, "configured_component_evaluator", lambda: SimpleNamespace(
        owned_package_scopes=(scope,), _post=lambda *a, **k: state))
    app = FastAPI()
    routes.install_dashboard_packages(app, access=DashboardAccess(token="a" * 48), runtime=object())
    path = "/internal/v1/dashboard/owned-packages/" + "b" * 64
    response = TestClient(app).get(path, headers={"Authorization": "Bearer " + "a" * 48})
    assert response.status_code == 200
    with pw.sync_playwright() as driver:
        chrome = os.getenv("EVA_TEST_CHROMIUM", driver.chromium.executable_path)
        if not Path(chrome).exists():
            pytest.skip("local Chromium unavailable")
        browser = driver.chromium.launch(executable_path=chrome)
        for event in ("save", "guest", "offline"):
            page = browser.new_page()
            allowed = [True]

            def route(request):
                url = request.request.url
                if url == "https://fixture.invalid" + path:
                    request.fulfill(body=response.text, content_type="text/html", headers={
                        "Content-Security-Policy": response.headers["content-security-policy"]})
                elif url.endswith("/privacy") and allowed[0]:
                    request.fulfill(json={"state": "private"})
                else:
                    request.fulfill(status=403)

            page.route("**/*", route)
            page.goto("https://fixture.invalid" + path)
            page.locator("input").fill("secret-fixture")
            page.evaluate("window.field=document.querySelector('input')")
            if event == "save":
                page.locator("form button").click(timeout=4000)
            elif event == "guest":
                allowed[0] = False
            else:
                page.evaluate("window.dispatchEvent(new Event('offline'))")
            page.wait_for_selector("form", state="detached", timeout=5000)
            assert page.evaluate("window.field.value") == ""
            assert "PrivateFixture" not in page.content()
            page.close()
        browser.close()

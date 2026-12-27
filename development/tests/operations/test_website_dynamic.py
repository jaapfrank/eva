"""Network-closed dynamic edit tests backed by two local HTTPS origins only."""

from __future__ import annotations

import json
import os
import socket
import ssl
import threading
import time
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
from tests.operations.test_website_browser import _certificate
from tests.operations.test_website_forms import ACTION, URL, LocalForm

from eva.operations import website_action as rules
from eva.operations import website_browser as site
from eva.operations import website_dynamic as dynamic
from eva.operations import website_forms as forms

_SAVE = "https://account.example.com/api/project"
_HTML = """<!doctype html><meta charset="utf-8"><main id="editor"></main>
<script>
(async () => {
    const record = await (await fetch('/api/project')).json();
    const app = document.getElementById("editor");
    app.innerHTML = '<label for="name">Projectnaam</label><input id="name" name="name">'+
                    '<button type="button" id="store">Opslaan</button>';
    const field = document.getElementById("name");
    field.value = record.name;
    document.getElementById("store").onclick = async () => {
        const name = field.value;
        const request = () => fetch('/api/project', {
            method:'PATCH', headers:{'Content-Type':'application/json'},
            body:JSON.stringify({name})
        });
        await request();
    };
})();
</script>"""


class DynamicForm(LocalForm):
    """The owner session stays in Chromium. Tests only inspect synthetic service state."""

    def __init__(self):
        super().__init__()
        self.html = _HTML
        self.api_reads = 0
        self.fault = ""

    def render(self):
        return self.html

    def server(self):
        state = self

        class Handler(super().server()):
            def do_GET(self):
                if self.path != "/api/project":
                    return super().do_GET()
                if self.headers.get("Cookie") != "user=localdemo":
                    self.send_error(403)
                    return
                state.api_reads += 1
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(state.fields).encode())

            def do_PATCH(self):
                state.posts.append((self.command, self.path))
                if self.path != "/api/project" or self.headers.get("Cookie") != "user=localdemo":
                    self.send_error(400)
                    return
                raw = self.rfile.read(int(self.headers["Content-Length"])).decode()
                obj = json.loads(raw) if raw.startswith("{") else {
                    k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}
                if state.persist:
                    state.fields.update(obj)
                if state.fault == "disconnect":
                    self.close_connection = True
                    return
                self.send_response(503 if state.fault else 307 if state.redirect else 200)
                if state.redirect:
                    self.send_header("Location", "/again")
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(obj).encode())

            do_PUT = do_POST = do_PATCH

        return Handler



@pytest.fixture
def local_dynamic(tmp_path, monkeypatch):
    if os.environ.get("EVA_TEST_MANAGED_SITE_BROWSER") != "1":
        pytest.skip("optional Chromium")
    api = pytest.importorskip("playwright.sync_api")
    cert, key, fingerprint = _certificate(tmp_path)
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", str(cert))
    web = DynamicForm()
    calls, plans = [], []
    lab = SimpleNamespace(web=web, calls=calls, plans=plans, accept=True, permit=True, before=None)

    def approve(plan):
        calls.append("confirm")
        plans.append(plan)
        if lab.before is not None:
            lab.before()
        return lab.accept

    def authorize():
        calls.append("permit")
        return lab.permit

    def opened(ctx, url, deadline, *, anonymous, dynamic, allow_expired, on_page):
        assert dynamic and not anonymous and url == URL and time.monotonic() < deadline
        page = ctx.new_page()
        on_page(page)
        page.set_default_timeout(3500)
        page.goto(url, wait_until="domcontentloaded")
        page.locator("#name").wait_for()
        return page

    with ThreadingHTTPServer(("127.0.0.1", 0), web.server()) as server, api.sync_playwright() as pw:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()

        def dial(host):
            if host != "account.example.com":
                raise ValueError
            return socket.create_connection(("127.0.0.1", server.server_port))

        monkeypatch.setattr(site, "_dial", dial)
        try:
            with site._guard() as proxy:
                options = site._options(proxy)
                options["args"].append("--ignore-certificate-errors-spki-list=" + fingerprint)
                with pw.chromium.launch_persistent_context("", headless=True, **options) as context:
                    context.route("**/*", site._route)
                    context.route_web_socket("**/*", lambda ws: ws.close())
                    login = context.new_page()
                    login.goto(URL)
                    login.get_by_text("Enter").click(timeout=5000)
                    login.locator("#name").wait_for(timeout=5000)
                    login.close()

                    def edit(action=ACTION):
                        return dynamic.apply(context, URL, action, time.monotonic() + 30,
                                             rules=rules, validate_url=site.validate_url, remaining=site._remaining,
                                             open_page=opened, authorize=authorize, approve=approve, forms=forms)

                    lab.edit = edit
                    yield lab
        finally:
            server.shutdown()
            worker.join()


def test_dynamic_change_once_and_read_back(local_dynamic):
    lab = local_dynamic
    assert lab.edit().startswith("Opgeslagen en opnieuw gecontroleerd.")
    assert lab.web.fields["name"] == "Zomertuin"
    assert lab.plans[0]["shape"]["action"] == _SAVE
    assert lab.plans[0]["shape"]["method"] == "PATCH"
    assert lab.plans[0]["old"] == "Lentetuin"
    assert "Zomertuin" not in json.dumps(lab.plans[0]["shape"])
    assert "Lentetuin" not in json.dumps(lab.plans[0]["shape"])
    assert lab.web.api_reads >= 4
    assert lab.edit().startswith("Stond al goed bij controle.")
    assert lab.calls == ["confirm", "permit"]
    assert lab.web.posts == [("PATCH", "/api/project")]



@pytest.mark.parametrize("reason", [
    "reject", "no-permit", "changed", "different-method", "duplicate", "two-writes", "foreign-key",
    "wrong-value", "side-effect", "unsafe", "external", "local-echo", "get", "override",
])
def test_dynamic_blocked_candidate_never_transmits(local_dynamic, reason):
    lab = local_dynamic
    if reason == "reject":
        lab.accept = False
    elif reason == "no-permit":
        lab.permit = False
    elif reason == "changed":
        lab.before = lambda: lab.web.fields.update(name="Andere versie")
    elif reason == "different-method":
        lab.before = lambda: setattr(lab.web, "html", _HTML.replace("PATCH", "POST"))
    else:
        needle, replacement = {
            "duplicate": ("</button>", "</button><button>Opslaan</button>"),
            "two-writes": ("await request();", "request(); request();"),
            "foreign-key": ("{name}", "{other:name}"),
            "wrong-value": ("{name}", "{name:'Andere waarde'}"),
            "side-effect": ("{name}", "{name,notify:true}"),
            "unsafe": ("request = () => fetch('/api/project'", "request = () => fetch('/delete'"),
            "external": ("request = () => fetch('/api/project'", "request = () => fetch('https://auth.example.com/save'"),
            "local-echo": ("field.value = record.name", "field.value='Zomertuin'"),
            "get": ("await request();", "fetch('/save');"),
            "override": ("'Content-Type':'application/json'", "'Content-Type':'application/json','X-HTTP-Method-Override':'DELETE'"),
        }[reason]
        lab.web.html = _HTML.replace(needle, replacement)
        assert lab.web.html != _HTML
    with pytest.raises(ValueError):
        lab.edit()
    assert not lab.web.posts
    assert lab.calls.count("permit") == int(reason == "no-permit")


@pytest.mark.parametrize("reason", ["redirect", "unchanged", "local-storage"])
def test_only_independent_get_can_confirm_success(local_dynamic, reason):
    lab = local_dynamic
    lab.web.redirect = reason == "redirect"
    lab.web.persist = reason == "redirect"
    if reason == "local-storage":
        # A page may render an optimistic copy of its own draft even after a reload.
        lab.web.html = (_HTML.replace("field.value = record.name", "field.value = localStorage.draft || record.name")
                        .replace("await request();", "await request(); localStorage.draft=name;"))
    with pytest.raises(ValueError):
        lab.edit()
    assert lab.web.posts == [("PATCH", "/api/project")]
    assert lab.calls == ["confirm", "permit"]


def test_reusable_scope_contains_no_values_and_changes_when_wire_changes(local_dynamic):
    lab = local_dynamic
    lab.web.html = (_HTML.replace("application/json", "application/x-www-form-urlencoded;charset=UTF-8")
                    .replace("JSON.stringify({name})", "new URLSearchParams({name})").replace("PATCH", "PUT"))
    assert lab.edit().startswith("Opgeslagen")
    assert lab.edit({"field": "Projectnaam", "value": "Avond & zon"}).startswith("Opgeslagen")
    assert lab.plans[0]["shape"] == lab.plans[1]["shape"]
    lab.web.html = _HTML
    assert lab.edit({"field": "projectnaam", "value": "Herfst"}).startswith("Opgeslagen")
    assert lab.plans[1]["shape"] != lab.plans[2]["shape"]
    assert lab.web.fields["name"] == "Herfst"
    assert lab.web.posts == [("PUT", "/api/project"), ("PUT", "/api/project"), ("PATCH", "/api/project")]


@pytest.mark.parametrize("data", [
    b'{}', b'{"name":"new","name":"new"}', b'{"name":"new","more":"yes"}',
    b'[{"name":"new"}]', b'invalid',
])
def test_ambiguous_json_rejected(data):
    with pytest.raises(ValueError):
        dynamic._body(data, "application/json")


@pytest.mark.parametrize("data", [b"", b"name=a&name=b", b"name=a&id=2", b"key", b"name=%FF"])
def test_ambiguous_form_rejected(data):
    with pytest.raises(ValueError):
        dynamic._body(data, "application/x-www-form-urlencoded")


def _request(**kwargs):
    attrs = {"url": _SAVE, "method": "PATCH", "resource_type": "fetch", "redirected_from": None,
                 "is_navigation_request": lambda: False, "headers": {"content-type": "application/json"},
                 "post_data_buffer": b'{"name":"new"}'}
    return SimpleNamespace(**{**attrs, **kwargs})


@pytest.mark.parametrize("change", [
    {"url": "https://other.example.com/api/project"}, {"url": "https://account.example.com/charges/payment"},
    {"url": _SAVE + "?notify=true"}, {"method": "DELETE"}, {"resource_type": "ping"},
    {"is_navigation_request": lambda: True}, {"redirected_from": object()},
    {"post_data_buffer": b'{"name":{"value":"new"}}'}, {"post_data_buffer": b'{"name":"different"}'},
    {"headers": {"content-type": "application/json", "x-new-target": "other"}},
    {"headers": {"content-type": "application/json", "override": "PUT"}},
    {"headers": {"content-type": "text/plain"}}, {"headers": {"content-type": "multipart/form-data"}},
])
def test_wire_cannot_expand_authority(change):
    def wire(request):
        return dynamic._wire(request, URL, {"name": "name", "type": "text"}, "new", rules, site.validate_url)
    assert wire(_request())["action"] == _SAVE
    with pytest.raises(ValueError):
        wire(_request(**change))


def test_boolean_must_match_checkbox():
    req = _request(resource_type="xhr", post_data_buffer=b'{"compact":true}')
    checkbox = {"name": "compact", "type": "checkbox"}
    result = dynamic._wire(req, URL, checkbox, "true", rules, site.validate_url)
    assert result["encoding"] == "bool" and result["transport"] == "xhr"
    with pytest.raises(ValueError):
        dynamic._wire(req, URL, checkbox, "false", rules, site.validate_url)
    with pytest.raises(ValueError):
        dynamic._wire(req, URL, {"name": "compact", "type": "text"}, "true", rules, site.validate_url)



def test_context_change_between_preview_and_save_blocks_before_authorization(local_dynamic):
    lab = local_dynamic
    outer = '<section><h2>Werkplaats Noord</h2><form>PLACEHOLDER</form></section>'
    page = _HTML.replace("'<label", "'" + outer.split("PLACEHOLDER")[0] + "<label")
    page = page.replace("</button>'", "</button>" + outer.split("PLACEHOLDER")[1] + "'")
    lab.web.html = page
    lab.before = lambda: setattr(lab.web, "html", page.replace("Werkplaats Noord", "Werkplaats Zuid"))
    with pytest.raises(ValueError):
        lab.edit()
    assert lab.calls == ["confirm"] and not lab.web.posts
    assert "Werkplaats" not in json.dumps(lab.plans[0]["shape"])
    assert lab.plans[0]["shape"]["context_sha256"] == dynamic._digest(["Werkplaats Noord"])



@pytest.mark.parametrize("reason", ["disconnect", "503"])
@pytest.mark.parametrize("persist", [True, False])
def test_after_dispatch_failure_requires_real_readback_and_never_resends(local_dynamic, reason, persist):
    lab = local_dynamic
    lab.web.fault, lab.web.persist = reason, persist
    if persist:
        assert lab.edit().startswith("Waarde teruggelezen na verbindingsverlies. ")
    else:
        with pytest.raises(ValueError):
            lab.edit()
    assert lab.calls == ["confirm", "permit"]
    assert lab.web.posts == [("PATCH", "/api/project")] and lab.web.api_reads >= 4



def test_wait_for_late_server_value_before_determining_old_or_new(local_dynamic):
    lab = local_dynamic
    lab.web.html = _HTML.replace("field.value = record.name;",
                                 "setTimeout(() => {field.value = record.name}, 350);")
    assert lab.edit().startswith("Opgeslagen")
    assert lab.plans[0]["old"] == "Lentetuin" and lab.web.posts == [("PATCH", "/api/project")]

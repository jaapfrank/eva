"""Synthetic authenticated forms. The optional TLS test uses a real isolated Chromium."""

from __future__ import annotations

import html
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
from tests.operations.test_website_browser import _certificate

from eva.operations import website_action as rules
from eva.operations import website_browser as site
from eva.operations import website_forms as forms

URL = "https://account.example.com/project"
ACTION = {"field": "Projectnaam", "value": "Zomertuin"}


class LocalForm:
    def __init__(self):
        self.posts = []
        self.reads = 0
        self.fields = {"name": "Lentetuin", "colour": "green", "compact": "", "note": "Nieuw"}
        self.expired = False
        self.redirect = False
        self.persist = True
        self.mode = ""

    def render(self):
        data = self.fields
        return f"""<!doctype html><meta charset="utf-8">
          <form action="/save" method="post">
          <label for="name">Projectnaam</label><input id="name" name="name" value="{html.escape(data['name'])}">
          <label for="colour">Kleur</label>
          <select id="colour" name="colour">
            <option value="green" {"selected" if data['colour']=='green' else ""}>Groen</option>
            <option value="blue" {"selected" if data['colour']=='blue' else ""}>Blauw</option>
          </select>
          <label for="compact">Compact</label>
          <input type="checkbox" name="compact" id="compact" {"checked" if data["compact"] else ""}>
          <label for="note">Opmerking</label>
          <textarea id="note" name="note">{html.escape(data["note"])}</textarea>
          <input name="csrf" type="hidden" value="synthetic{self.reads}">
          <button type="submit">Opslaan</button>
          {self.mode}
          </form>
          <script>document.getElementById('name').value='DO NOT TRUST SCRIPT';</script>"""

    def server(self):
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/login":
                    return self.reply("<form action='/welcome'><input type=password><button>Enter</button></form>")
                if self.path.startswith("/welcome"):
                    self.send_response(303)
                    self.send_header("Set-Cookie", "user=localdemo; Path=/; Secure; HttpOnly; SameSite=Lax")
                    self.send_header("Location", "/project")
                    self.end_headers()
                elif self.path == "/project":
                    if state.expired or self.headers.get("Cookie") != "user=localdemo":
                        self.send_response(302)
                        self.send_header("Location", "/login")
                        self.end_headers()
                        return
                    state.reads += 1
                    self.reply(state.render())
                else:
                    self.send_error(404)

            def reply(self, body):
                self.send_response(200)
                self.send_header("Content-Type", "text/html;charset=utf-8")
                self.end_headers()
                self.wfile.write(body.encode())

            def do_POST(self):
                body = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode(), keep_blank_values=True)
                state.posts.append(self.path)
                if (self.path != "/save" or self.headers.get("Cookie") != "user=localdemo"
                        or body.get("csrf") != [f"synthetic{state.reads}"]):
                    self.send_error(400)
                    return
                if state.persist:
                    state.fields = {key: body.get(key, [""])[0] for key in state.fields}
                self.send_response(307 if state.redirect else 303)
                self.send_header("Location", "/again" if state.redirect else "/project")
                self.end_headers()

        return Handler


@pytest.fixture
def local_form(tmp_path, monkeypatch, request):
    if os.environ.get("EVA_TEST_MANAGED_SITE_BROWSER") != "1":
        pytest.skip("optional Chromium")
    api = pytest.importorskip("playwright.sync_api")
    cert, key, fingerprint = _certificate(tmp_path)
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", str(cert))
    if getattr(request, "param", "") == "javascript":
        from tests.operations.test_website_dynamic import DynamicForm
        web = DynamicForm()
    else:
        web = LocalForm()
    original_options = site._options
    original_click = site._await_click

    def options(proxy):
        result = original_options(proxy)
        result["args"].append("--ignore-certificate-errors-spki-list=" + fingerprint)
        return result

    profile = tmp_path / "isolated"
    profile.mkdir(mode=0o700)
    history, prompts = [], []
    lab = SimpleNamespace(web=web, history=history, prompts=prompts, allow=True, approve=True, before_save=None)

    lab.remember, lab.decisions = False, []

    def click(page, address, deadline):
        label = page.locator("button").inner_text()
        if label == "Geef terug aan Eva":
            other = page.context.pages[-1]
            other.get_by_text("Enter").click(timeout=5000)
            other.locator("#name").wait_for(timeout=5000)
        if label == "Eenmalig opslaan":
            prompts.append(page.locator("dd").all_text_contents())
            history.append("confirmation")
            if lab.remember:
                page.locator("#remember").check(timeout=3500)
            if not lab.approve:
                raise ValueError
            if lab.before_save is not None:
                lab.before_save()
        page.locator("button").click(timeout=5000)
        original_click(page, address, deadline)

    def authorize(*decision):
        lab.decisions.append(decision)
        history.append("permit")
        return lab.allow

    monkeypatch.setattr(site, "_options", options)
    monkeypatch.setattr(site, "_await_click", click)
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

        def hidden(*args, **kwargs):
            kwargs["headless"] = True
            return pw.chromium.launch_persistent_context(*args, **kwargs)

        engine = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=hidden))

        def edit(action=ACTION, login=False, known=()):
            return site._session(engine, profile, URL, login, time.monotonic() + 40,
                                 action=action, authorize=authorize, known=known)

        lab.edit = edit
        try:
            yield lab
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.parametrize("local_form", ["native", "javascript"], indirect=True)
def test_one_confirmed_save_then_silent_reuse_in_production_browser_context(local_form):
    lab = local_form
    lab.remember = True
    assert lab.edit(login=True).startswith("Opgeslagen en opnieuw gecontroleerd.")
    mode, fingerprint = lab.decisions[0]
    assert mode == "remember" and len(fingerprint) == 64
    lab.approve = False
    update = dict(ACTION, value="Wintertuin")
    assert lab.edit(update, known=[fingerprint]).startswith("Opgeslagen en opnieuw gecontroleerd.")
    assert lab.decisions[1] == ("reuse", fingerprint)
    assert lab.web.fields["name"] == "Wintertuin"
    assert lab.history == ["confirmation", "permit", "permit"]
    with pytest.raises(site._PreviewRequired):
        lab.edit(ACTION, known=["f" * 64])
    assert len(lab.web.posts) == 2 and len(lab.prompts) == 1
    # Without the server-owned grant the same task asks again. Refusal is final.
    with pytest.raises(ValueError):
        lab.edit(ACTION)
    assert len(lab.web.posts) == 2 and len(lab.prompts) == 2


def test_save_only_after_confirmation_and_independent_readback(local_form):
    lab = local_form
    assert lab.edit(login=True) == 'Opgeslagen en opnieuw gecontroleerd. {"field": "Projectnaam", "value": "Zomertuin"}'
    assert lab.prompts == [[URL, "https://account.example.com/save", "Projectnaam", "Lentetuin", "Zomertuin"]]
    assert lab.web.reads >= 3
    assert lab.edit().startswith("Stond al goed bij controle.")
    assert lab.web.posts == ["/save"] and lab.history == ["confirmation", "permit"]



def test_reuse_select_checkbox_textarea_and_casefold(local_form):
    lab = local_form
    for i, action in enumerate((
        {"field": "projectnaam", "value": "Rood & blauw"},
        {"field": "Kleur", "value": "Blauw"},
        {"field": "Compact", "value": "true"},
        {"field": "Opmerking", "value": "Een plan <in concept>"},
        {"field": "Compact", "value": "false"},
    )):
        assert lab.edit(action, login=i == 0).startswith("Opgeslagen en opnieuw gecontroleerd.")
        assert lab.prompts[-1][-1] == action["value"]
        assert lab.web.posts == ["/save"] * (i + 1)
        assert lab.history == ["confirmation", "permit"] * (i + 1)
    assert lab.web.fields == {
        "name": "Rood & blauw", "colour": "blue", "compact": "", "note": "Een plan <in concept>"}


@pytest.mark.parametrize("reason", ["refused", "expired", "changed", "duplicate", "hidden", "dangerous"])
def test_protected_edit_rejected_before_submission(local_form, reason):
    lab = local_form
    if reason == "refused":
        lab.approve = False
    if reason == "expired":
        lab.allow = False
    if reason == "changed":
        lab.before_save = lambda: lab.web.fields.update(name="Andere versie")
    if reason == "duplicate":
        lab.web.mode = '<label>projectnaam<input name="duplicate"></label>'
    if reason == "hidden":
        lab.web.mode = '<input name="_method" type="hidden" value="DELETE">'
    if reason == "dangerous":
        lab.web.mode = '<label>Account verwijderen<input name="other" type="checkbox"></label>'
    with pytest.raises(ValueError):
        lab.edit(login=True)
    assert not lab.web.posts
    assert lab.history.count("permit") == int(reason == "expired")


@pytest.mark.parametrize("reason", ["redirect", "unchanged"])
def test_no_second_attempt_when_result_could_not_be_confirmed(local_form, reason):
    lab = local_form
    lab.web.redirect = reason == "redirect"
    lab.web.persist = reason != "unchanged"
    with pytest.raises(ValueError):
        lab.edit(login=True)
    assert lab.web.posts == ["/save"]
    assert lab.history == ["confirmation", "permit"]


def _shape():
    return {
        "action": "https://account.example.com/save", "headings": [],
        "fields": [
            {"type": "hidden", "name": "_csrf"},
            {"type": "text", "name": "name", "target": True, "label": "Projectnaam", "autocomplete": ""},
            {"type": "submit", "name": "", "label": "Save"},
        ],
    }


def _validate(shape):
    forms._validate_shape(shape, URL, "projectnaam", rules, site.validate_url)


@pytest.mark.parametrize("change", [
    {"action": "https://other.example.com/save"}, {"action": "https://account.example.com/delete"},
    {"action": "https://account.example.com/pay"}, {"action": "https://account.example.com/save?next=x"},
    {"headings": ["Toegang wijzigen"]}, {"id": "setPayment"}, {"title": "Account safety"},
])
def test_untrusted_form_cannot_change_site_or_scope(change):
    original = _shape()
    _validate(original)
    with pytest.raises(ValueError):
        _validate({**original, **change})


@pytest.mark.parametrize("index, change", [
    (0, {"name": "role"}), (0, {"name": "id"}), (1, {"type": "password"}), (1, {"type": "file"}),
    (1, {"autocomplete": "tel"}), (1, {"name": "api_key"}), (1, {"name": "sendEmail"}),
    (1, {"label": "Titel"}), (1, {"id": "confirmPassword"}), (2, {"label": "Delete"}),
    (2, {"label": "Send"}), (2, {"name": "submit", "value": "Pay"}),
])
def test_only_expected_form_controls(index, change):
    original = _shape()
    original["fields"][index].update(change)
    with pytest.raises(ValueError):
        _validate(original)


@pytest.mark.parametrize("post", [
    b"project=foo", b"project=foo&csrf=ok&more=x", b"project=foo&project=foo&csrf=ok",
    b"project=changed&csrf=ok", b"csrf=ok", b"project=foo&csrf=ok&csrf=two",
])
def test_only_the_confirmed_fields_can_be_posted(post):
    plan = {"expected": {"project": "foo"}, "hidden": ["csrf"]}
    forms._matches(b"project=foo&csrf=ok", plan)
    with pytest.raises(ValueError):
        forms._matches(post, plan)


@pytest.mark.parametrize("response", [b"+", b"-", b"?"])
def test_single_parent_permission_check(response):
    caller, child = socket.socketpair()
    with caller, child:
        caller.settimeout(1)
        caller.sendall(response)
        assert site._permit(child.fileno()) == (response == b"+")
        assert caller.recv(1) == b"?"
        child.close()
        assert not caller.recv(1)



@pytest.mark.parametrize("before_click", [True, False])
def test_expiration_only_before_the_first_approval_can_request_a_new_login(local_form, before_click):
    lab = local_form
    assert lab.edit({"field": "Projectnaam", "value": "Lentetuin"}, login=True).startswith("Stond al goed")
    if before_click:
        lab.web.expired = True
    else:
        lab.before_save = lambda: setattr(lab.web, "expired", True)
    with pytest.raises(ValueError) as error:
        lab.edit()
    assert isinstance(error.value, site.SessionExpired) == before_click
    assert not lab.web.posts and "permit" not in lab.history



@pytest.mark.parametrize("body", [None, b""])
def test_empty_native_post_only_for_the_sole_unchecked_box(body):
    forms._matches(body, {"expected": {}, "hidden": []})
    with pytest.raises(ValueError):
        forms._matches(body, {"expected": {"name": "new"}, "hidden": []})
    with pytest.raises(ValueError):
        forms._matches(body, {"expected": {}, "hidden": ["csrf"]})


def test_form_decoding_preserves_hidden_tokens_and_rejects_encoded_duplicates():
    plan = {"expected": {"project": "Hé +\n=1"}, "hidden": ["csrf"]}
    valid = b"project=H%C3%A9+%2B%0D%0A=1&csrf=%FF"
    forms._matches(valid, plan)
    with pytest.raises(ValueError):
        forms._matches(valid + b"&%63srf=other", plan)
    with pytest.raises(UnicodeDecodeError):
        forms._matches(b"project=%FF&csrf=ok", plan)


def test_isolated_worker_uses_host_extension_without_importing_eva(tmp_path):
    script = """
import runpy, sys
worker = runpy.run_path(sys.argv.pop(2))
url = "https://account.example.com/project"
worker["validate_url"](url)
forms = worker['_sibling']('website_forms')
rules = worker['_sibling']('website_action')
assert rules.direct_edit("Zet op " + url + " de kleur op blauw.", url, {"field": "kleur", "value": "blauw"})
dynamic = worker["_sibling"]("website_dynamic")
assert dynamic._body(b'{"kleur":"blauw"}', "application/json") == ("kleur", "blauw")
for name in ("website_visual", "website_wizard"):
    assert worker["_sibling"](name)._native() is forms._native()
forms._matches(b'name=ok', {'expected': {'name': 'ok'}, 'hidden': []})
assert 'eva' not in sys.modules
"""
    path = forms._native().__file__
    assert path and site.__file__
    subprocess.run([sys.executable, "-I", "-B", "-c", script, path, site.__file__],
                   check=True, cwd=tmp_path, timeout=15)


def test_preview_preserves_route_label_as_text_only():
    shape = _shape()
    label = '<b title="abc">Naar & verder</b>'
    shape["route"] = [("", URL), (label, URL + "/edit")]
    plan = {"shape": shape, "old": "Oud <1>"}
    details, changes, rows = forms._native().form_preview(URL, plan, [ACTION], False)
    assert label not in details and "Via " + html.escape(label) in details
    assert "Oud &lt;1&gt;" in changes and not rows


def test_schedule_skips_unchanged_groups_and_preserves_prior_evidence():
    steps = [{"value": "a"}, {"value": "b"}, {"value": "c"}]
    candidate = {"old": ["x", "b", "y"], "groups": [[0], [1], [2]]}
    visits = forms._native().site_schedule(candidate, steps)
    assert visits == [(0, None, ["x", "b", "y"]), (2, 0, ["a", "b", "y"]), (None, 2, ["a", "b", "c"])]
    assert candidate["old"] == ["x", "b", "y"]


def test_group_clauses_bind_unicode_names_and_do_not_spend_waypoints_twice():
    action = {"via": ["Studio"], "steps": [{"field": "Kleur", "value": "Blauw"},
                                            {"field": "Kleur foto", "value": "Crème"}]}
    text = f"Zet op {URL} via Studio de kleur foto op Crème en de kleur op Blauw."
    assert rules.direct_edit(text, URL, action)
    with pytest.raises(ValueError):
        rules.validate_action(URL, action, text.replace("Crème", "Blauw").replace("Blauw.", "Crème."))
    with pytest.raises(ValueError):
        rules.validate_action(URL, {**ACTION, "via": ["Zomertuin"]}, f"Zet op {URL} Projectnaam op Zomertuin.")

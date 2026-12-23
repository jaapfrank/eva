"""Follow the rendered path to a private form in a local Chromium + HTTPS sandbox."""

from __future__ import annotations

import json

import pytest
from tests.operations import test_website_forms as forms
from tests.operations.test_website_forms import ACTION, URL, LocalForm, local_form as local_form
from tests.operations.test_website_stages import StageForm

from eva.operations import website_action as rules
from eva.operations import website_browser as site
from eva.operations import website_visual as visual


class VisualForm(StageForm):
    """The owner knows /project and the requested fields, not the editor URL."""

    def __init__(self):
        super().__init__()
        self.menu = '<nav><a href="/overview">Overzicht</a> <a href="/tools">Projecten</a></nav>'
        self.links = '<nav><a href="/edit">Ontwerp</a></nav>'
        self.pages = []
        self.native = False

    def server(self):
        state = self

        class Handler(super().server()):
            def do_GET(self):
                if self.path == "/jump":
                    self.send_response(302)
                    self.send_header("Location", "/other")
                    self.end_headers()
                    return
                if self.path not in {"/project", "/tools", "/edit", "/other", "/overview"}:
                    return super().do_GET()
                if self.headers.get("Cookie") != "user=localdemo":
                    self.send_response(302)
                    self.send_header("Location", "/login")
                    self.end_headers()
                    return
                state.pages.append(self.path)
                if self.path == "/project":
                    self.reply('<!doctype html><h1 id="name">Start</h1>' + state.menu)
                elif self.path == "/tools":
                    self.reply('<!doctype html><main></main><script>document.querySelector("main").innerHTML='
                               + json.dumps(state.links) + ';</script>')
                elif self.path == "/overview":
                    self.reply("<h1>Overzicht</h1>")
                else:
                    state.reads += 1
                    self.reply(LocalForm.render(state) if state.native else state.render())

            def do_POST(self):
                return LocalForm.server(state).do_POST(self)

        return Handler


@pytest.fixture
def visual_form(monkeypatch, request):
    monkeypatch.setattr(forms, "LocalForm", VisualForm)
    lab = request.getfixturevalue("local_form")
    assert type(lab.web) is VisualForm
    return lab


def test_visual_steps_are_owner_supplied_and_separate_from_values():
    action = {**ACTION, "via": ["Projecten", "Ontwerp"]}
    text = f"Zet op {URL} via Projecten en Ontwerp de Projectnaam op Zomertuin."
    assert rules.validate_action(URL, action, text) == action
    assert rules.direct_edit(text, URL, action)
    for via in [None, [], [" "], ["X"*81], ["Ontwerp"]*6, ["Projectnaam"], ["Zomertuin"],
                ["Onbekend"], ["Ontwerp", "Projecten"], ["project"], ["Betaling"]]:
        with pytest.raises(ValueError):
            rules.validate_action(URL, {**ACTION, "via": via}, text)


def test_native_editor_via_rendered_icon_and_text(visual_form, monkeypatch):
    lab = visual_form
    lab.web.native = True
    lab.web.fields["compact"] = ""
    lab.web.menu = ('<div style="height:920px">A</div>'
                    '<nav><a href="/tools" aria-label="Projecten"><svg width="26" height="26">'
                    '<circle cx="13" cy="13" r="13" fill="blue"/></svg></a></nav>')
    action = {**ACTION, "via": ["Ontwerp"]}
    checked = []
    original = visual._visual_check

    def rendered(page, anchor, link, timeout):
        original(page, anchor, link, timeout)
        checked.append(link["label"])

    monkeypatch.setattr(visual, "_visual_check", rendered)
    assert lab.edit(action, login=True).startswith("Opgeslagen en opnieuw gecontroleerd.")
    assert checked == ["Projecten", "Ontwerp"] * 2
    assert lab.web.posts == ["/save"] and lab.web.fields["name"] == "Zomertuin"
    assert lab.prompts[0][:5] == [URL.replace("/project", "/edit"), URL.replace("/project", "/save"),
                                  URL, URL.replace("/project", "/tools"), URL.replace("/project", "/edit")]


def test_autonomous_route_to_staged_editor_and_same_permission(visual_form):
    lab = visual_form
    lab.remember = True
    action = {"steps": [ACTION, {"field": "Kleur", "value": "Blauw"},
                        {"field": "Opmerking", "value": "Zomer"}]}
    assert lab.edit(action, login=True).startswith("Opgeslagen en opnieuw gecontroleerd.")
    mode, fingerprint = lab.decisions[0]
    assert mode == "remember" and len(fingerprint) == 64
    assert "/overview" not in lab.web.pages
    assert len(lab.web.posts) == 3 and len(lab.prompts) == 1
    assert lab.web.fields == {"name": "Zomertuin", "colour": "blue", "note": "Zomer"}
    lab.approve = False
    action["steps"][0] = dict(ACTION, value="Wintertuin")
    assert lab.edit(action, known=[fingerprint]).startswith("Opgeslagen en opnieuw gecontroleerd.")
    assert ("reuse", fingerprint) in lab.decisions and len(lab.prompts) == 1
    assert len(lab.web.posts) == 4 and lab.web.fields["name"] == "Wintertuin"
    lab.web.links = '<nav><a href="/other">Ontwerp</a></nav>'
    action["steps"][0] = ACTION
    with pytest.raises(site._PreviewRequired):
        lab.edit(action, known=[fingerprint])
    assert len(lab.web.posts) == 4


@pytest.mark.parametrize("reason", [
    "ambiguous", "external", "unsafe", "covered", "no ink", "click redirected", "after permission", "HTTP redirect"
])
def test_unprovable_navigation_never_saves(visual_form, reason):
    lab = visual_form
    lab.web.native = True
    lab.web.fields["compact"] = ""
    action = {**ACTION, "via": ["Ontwerp"]}
    link = '<a href="/edit">Ontwerp</a>'
    lab.web.menu = {
        "ambiguous": link + '<a href="/other">Ontwerp</a>',
        "HTTP redirect": '<a href="/jump">Ontwerp</a>',
        "external": '<a href="https://elsewhere.example.com/view">Ontwerp</a>',
        "unsafe": '<a href="/project/delete">Ontwerp</a>',
        "covered": link + '<div style="background:white;position:fixed;inset:0"></div>',
        "no ink": '<style>a{color:white;background:white;text-decoration:none}</style>' + link,
        "click redirected": link + '<script>document.addEventListener("click",e=>{e.preventDefault();'
                                    'location.href="/other";})</script>',
    }.get(reason, link)
    if reason == "after permission":
        lab.before_save = lambda: setattr(lab.web, "menu", '<a href="/other">Ontwerp</a>')
    with pytest.raises(ValueError):
        lab.edit(action, login=True)
    assert not lab.web.posts and not lab.decisions
    assert len(lab.prompts) == int(reason == "after permission")
    if reason != "after permission":
        assert "/other" not in lab.web.pages and "/edit" not in lab.web.pages


@pytest.mark.parametrize("reply,persist", [("missing", True), ("missing", False), ("503", True), ("503", False)])
def test_lost_native_save_answer_is_read_back_without_reposting(monkeypatch, request, reply, persist):
    class FaultyForm(LocalForm):
        def server(self):
            class Handler(super().server()):
                def send_response(self, code, message=None):
                    if self.command == "POST" and code == 303 and reply == "503":
                        code = 503
                    super().send_response(code, message)

                def end_headers(self):
                    if self.command == "POST" and reply == "missing":
                        self.close_connection = True
                        return
                    super().end_headers()

            return Handler

    monkeypatch.setattr(forms, "LocalForm", FaultyForm)
    lab = request.getfixturevalue("local_form")
    lab.web.persist = persist
    lab.remember = True
    if persist:
        assert lab.edit(login=True).startswith("Waarde teruggelezen na verbindingsverlies.")
    else:
        with pytest.raises(ValueError):
            lab.edit(login=True)
    assert lab.web.reads >= 4
    assert lab.web.posts == ["/save"] and len(lab.decisions) == 1

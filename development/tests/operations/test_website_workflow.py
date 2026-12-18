"""An owner approves the full operation once, including a real Chromium wizard."""

from __future__ import annotations

import json

import pytest
from tests.operations.test_website_dynamic import DynamicForm, _request
from tests.operations.test_website_forms import URL, local_form as local_form

from eva.operations import website_action as rules
from eva.operations import website_browser as site
from eva.operations import website_dynamic as dynamic

# Neither the selectors nor the order of the screens are supplied to Eva.
# Rendering replaces the whole DOM, including the primary action, after each step.
_WIZARD = """<!doctype html><meta charset="utf-8"><h1>Ontwerp</h1><main id="editor"></main>
<script>
(async () => {
    const record = await (await fetch('/api/project')).json();
    const app = document.getElementById('editor');
    const screens = [['name'], ['colour'], ['note'], []];
    const controls = {
        name: '<label for="name">Projectnaam</label><input id="name" name="name">',
        colour: '<label for="colour">Kleur</label><select id="colour" name="colour">' +
                '<option value="green">Groen</option><option value="blue">Blauw</option></select>',
        note: '<label for="note">Opmerking</label><textarea id="note" name="note"></textarea>'
    };
    function render(index) {
        const keys = screens[index];
        const last = index === screens.length - 1;
        app.innerHTML = keys.map(k => controls[k]).join('') +
            '<p></p><button type="button">' + (last ? 'Opslaan' : 'Volgende') + '</button>';
        if (!keys.length) app.querySelector('p').textContent = Object.values(record).join(' · ');
        for (const key of keys) document.getElementById(key).value = record[key];
        app.querySelector('button').onclick = () => {
            for (const key of keys) record[key] = document.getElementById(key).value;
            if (!last) return render(index + 1);
            const {name, colour, note} = record;
            return fetch('/api/project', {
                method:'PATCH', headers:{'Content-Type':'application/json'},
                body:JSON.stringify({name, colour, note})
            });
        };
    }
    render(0);
})();
</script>"""

_FLAT = _WIZARD.replace("[['name'], ['colour'], ['note'], []]", "[['name', 'colour', 'note']]")
_PATCH = ("PATCH", "/api/project")


class WorkflowForm(DynamicForm):
    """Authenticated page, independent GET, one final PATCH for all three changes."""

    def __init__(self):
        super().__init__()
        self.html = _WIZARD
        self.fields = {"name": "Lentetuin", "colour": "green", "note": "Nieuw"}


def _change(name="Herfstfeest", colour="Blauw", note="Oktober"):
    return {"steps": [
        {"field": "Projectnaam", "value": name},
        {"field": "Kleur", "value": colour},
        {"field": "Opmerking", "value": note},
    ]}


def _wire(payload, media="application/json", *, key="compact"):
    request = _request(post_data_buffer=payload, headers={"content-type": media})
    fields = [({"name": "name", "type": "text"}, "Avond & zon"),
              ({"name": key, "type": "checkbox"}, "true")]
    return dynamic._wire_fields(request, URL, fields, rules, site.validate_url)


@pytest.mark.parametrize("data", [
    b'{"name":"Avond & zon"}',
    b'{"name":"Avond & zon","compact":false}',
    b'{"name":"Avond & zon","compact":1}',
    b'{"name":"Avond & zon","compact":false,"compact":true}',
    b'{"name":"Avond & zon","compact":true,"notify":true}',
    b'{"name":"Avond & zon","compact":{"value":"true"}}',
    b'{"name":"Avond & zon","other":true}',
    b'{"name":"Other","compact":true}',
])
def test_one_correct_value_cannot_authorize_another_payload(data):
    with pytest.raises(ValueError):
        _wire(data)


@pytest.mark.parametrize("key", ["Name", "delete", "role"])
def test_distinct_low_impact_bindings_required(key):
    with pytest.raises(ValueError):
        _wire(json.dumps({"name": "Avond & zon", key: True}).encode(), key=key)


def test_group_identity_binds_encoding_and_omits_current_values():
    form = "application/x-www-form-urlencoded"
    wire = _wire(b'{"compact":true,"name":"Avond & zon"}')
    assert wire["encodings"] == {"name": "str", "compact": "bool"}
    assert "Avond" not in json.dumps(wire)
    posted = _wire(b"name=Avond+%26+zon&compact=true", form)
    assert posted["encodings"] == {"name": "str", "compact": "str"}
    with pytest.raises(ValueError):
        _wire(b"name=Avond+%26+zon&compact=true&compact=true", form)


def _prepare(lab, template=_WIZARD):
    lab.web.html = template
    lab.web.fields = WorkflowForm().fields


def _receipt(result, action):
    prefix = "Opgeslagen en opnieuw gecontroleerd. "
    assert result.startswith(prefix)
    assert json.loads(result[len(prefix):]) == action


@pytest.mark.parametrize("local_form", ["javascript"], indirect=True)
def test_wizard_one_confirmation_and_exact_group_reuse(local_form):
    lab = local_form
    _prepare(lab)
    lab.remember = True
    change = _change()
    _receipt(lab.edit(change, login=True), change)
    assert lab.web.fields == {"name": "Herfstfeest", "colour": "blue", "note": "Oktober"}
    assert lab.prompts == [[URL, "https://account.example.com/api/project",
                            "Projectnaam", "Lentetuin", "Herfstfeest", "Kleur", "Groen", "Blauw",
                            "Opmerking", "Nieuw", "Oktober"]]
    mode, fingerprint = lab.decisions[0]
    assert mode == "remember" and len(fingerprint) == 64
    lab.approve = False
    update = _change("Winterfeest", "Groen", "December")
    update["steps"].reverse()
    _receipt(lab.edit(update, known=[fingerprint]), update)
    assert lab.decisions[1] == ("reuse", fingerprint)
    assert lab.web.fields == {"name": "Winterfeest", "colour": "green", "note": "December"}
    assert lab.edit(update).startswith("Stond al goed bij controle.")
    # Same URL, field names and endpoint, but a different workflow.
    lab.web.html = _FLAT
    with pytest.raises(site._PreviewRequired):
        lab.edit(change, known=[fingerprint])
    assert lab.history == ["confirmation", "permit", "permit"]
    assert lab.web.posts == [_PATCH, _PATCH]


@pytest.mark.parametrize("local_form", ["javascript"], indirect=True)
def test_one_screen_multiple_fields_in_request_order(local_form):
    lab = local_form
    _prepare(lab, _FLAT)
    change = _change(note="Concept <zomer> & herfst")
    change["steps"].reverse()
    _receipt(lab.edit(change, login=True), change)
    assert lab.prompts[0][2:] == ["Opmerking", "Nieuw", "Concept <zomer> & herfst",
                                  "Kleur", "Groen", "Blauw", "Projectnaam", "Lentetuin", "Herfstfeest"]
    assert lab.history == ["confirmation", "permit"]
    assert lab.web.posts == [_PATCH]
    assert lab.web.fields == {"name": "Herfstfeest", "colour": "blue", "note": "Concept <zomer> & herfst"}


def test_native_group_one_confirmation_no_unrequested_edits(local_form):
    lab = local_form
    lab.remember = True
    change = _change()
    change["steps"].reverse()
    _receipt(lab.edit(change, login=True), change)
    assert lab.prompts == [[URL, "https://account.example.com/save", "Opmerking", "Nieuw", "Oktober",
                            "Kleur", "Groen", "Blauw", "Projectnaam", "Lentetuin", "Herfstfeest"]]
    assert lab.web.fields == {"name": "Herfstfeest", "colour": "blue", "note": "Oktober", "compact": ""}
    mode, fingerprint = lab.decisions[0]
    assert mode == "remember" and len(fingerprint) == 64
    lab.approve = False
    update = _change("Winterfeest", "Groen", "December")
    _receipt(lab.edit(update, known=[fingerprint]), update)
    assert lab.decisions[1] == ("reuse", fingerprint)
    assert lab.web.fields == {"name": "Winterfeest", "colour": "green", "note": "December", "compact": ""}
    assert lab.edit(update).startswith("Stond al goed bij controle.")
    with pytest.raises(site._PreviewRequired):
        lab.edit({"steps": change["steps"][:2]}, known=[fingerprint])
    with pytest.raises(site._PreviewRequired):
        lab.edit(_change(note="true"), known=[fingerprint])
    assert lab.history == ["confirmation", "permit", "permit"]
    assert lab.web.posts == ["/save", "/save"]


@pytest.mark.parametrize("reason", ["other-value", "other-project"])
def test_native_group_rejects_context_drift(local_form, reason):
    lab = local_form
    if reason == "other-value":
        lab.before_save = lambda: lab.web.fields.update(compact="on")
    else:
        render = lab.web.render
        lab.project = "Werkplaats Noord"
        lab.web.render = lambda: render().replace("<form ", f"<h1>{lab.project}</h1><form ")
        lab.before_save = lambda: setattr(lab, "project", "Werkplaats Zuid")
    with pytest.raises(ValueError):
        lab.edit(_change(), login=True)
    assert lab.history == ["confirmation"] and not lab.web.posts


def test_native_case_colliding_names_are_ambiguous(local_form):
    lab = local_form
    render = lab.web.render
    lab.web.render = lambda: render().replace('name="note"', 'name="Name"')
    with pytest.raises(ValueError):
        lab.edit(_change(), login=True)
    assert not lab.history and not lab.web.posts


def test_native_must_not_save_half_an_operation_across_two_forms(local_form):
    lab = local_form
    render = lab.web.render
    lab.web.render = lambda: render().replace(
        '<label for="note">', '<button type="submit">Opslaan</button></form>'
        '<form action="/save" method="post"><label for="note">',
    )
    with pytest.raises(ValueError):
        lab.edit(_change(), login=True)
    assert not lab.history and not lab.web.posts


@pytest.mark.parametrize("local_form", ["javascript"], indirect=True)
@pytest.mark.parametrize("reason", ["extra-key", "substituted", "missing", "autosave", "unsafe", "duplicate"])
def test_wizard_blocks_unsupported_interactions_before_any_write(local_form, reason):
    lab = local_form
    needle, replacement = {
        "extra-key": ("({name, colour, note})", "({name, colour, note, notify:true})"),
        "substituted": ("({name, colour, note})", "({name, colour, note:'Other'})"),
        "missing": ("({name, colour, note})", "({name, colour})"),
        "autosave": ("return render(index + 1);", "{ fetch('/api/project',{method:'POST'}); return render(index + 1); }"),
        "unsafe": ("'Opslaan' : 'Volgende'", "'Opslaan' : 'Publiceren'"),
        "duplicate": ("</button>'", "</button><button>Volgende</button>'"),
    }[reason]
    _prepare(lab, _WIZARD.replace(needle, replacement))
    assert lab.web.html != _WIZARD
    with pytest.raises(ValueError):
        lab.edit(_change(), login=True)
    assert not lab.web.posts and not lab.history


@pytest.mark.parametrize("local_form", ["javascript"], indirect=True)
@pytest.mark.parametrize("reason", ["decline", "revoked", "changed"])
def test_wizard_rechecks_even_the_last_step_before_dispatch(local_form, reason):
    lab = local_form
    _prepare(lab)
    if reason == "decline":
        lab.approve = False
    elif reason == "revoked":
        lab.allow = False
    else:
        lab.before_save = lambda: lab.web.fields.update(note="Andere versie")
    with pytest.raises(ValueError):
        lab.edit(_change(), login=True)
    assert lab.history == (["confirmation", "permit"] if reason == "revoked" else ["confirmation"])
    assert not lab.web.posts


@pytest.mark.parametrize("local_form", ["javascript"], indirect=True)
def test_partial_persistence_is_not_success_and_is_not_replayed(local_form):
    class Partial(dict):
        def update(self, obj):
            super().update({k: v for k, v in obj.items() if k != "note"})

    lab = local_form
    _prepare(lab)
    lab.web.fields = Partial(lab.web.fields)
    with pytest.raises(ValueError):
        lab.edit(_change(), login=True)
    assert lab.history == ["confirmation", "permit"]
    assert lab.web.posts == [_PATCH]
    assert lab.web.fields == {"name": "Herfstfeest", "colour": "blue", "note": "Nieuw"}

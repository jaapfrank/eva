"""An authenticated wizard that actually persists each click in a separate request."""

from __future__ import annotations

import json
import socket

import pytest
from tests.operations import test_website_forms as forms
from tests.operations.test_website_forms import URL, local_form as local_form
from tests.operations.test_website_workflow import WorkflowForm, _change, _receipt

from eva.operations import website_browser as site

_STAGES = """<!doctype html><meta charset="utf-8"><h1>Ontwerp</h1><main id="editor"></main>
<script>
(async () => {
    const record = await (await fetch('/api/project')).json();
    const app = document.getElementById('editor');
    const screens = [
        ['name', '<label for="name">Projectnaam</label><input id="name" name="name">'],
        ['colour', '<label for="colour">Kleur</label><select id="colour" name="colour">' +
                   '<option value="green">Groen</option><option value="blue">Blauw</option></select>'],
        ['note', '<label for="note">Opmerking</label><textarea id="note" name="note"></textarea>']
    ];
    function render(index) {
        const [key, editor] = screens[index];
        const last = index === screens.length - 1;
        app.innerHTML = editor + '<button type="button">' + (last ? 'Opslaan' : 'Volgende') + '</button>';
        const input = document.getElementById(key);
        input.value = record[key];
        app.querySelector('button').onclick = async () => {
            const url = '/api/project/' + key;
            const save = () => fetch(url, {
                method:'PATCH', headers:{'Content-Type':'application/json'},
                body:JSON.stringify({[key]:input.value})
            });
            const response = await save();
            if (response.ok && !last) render(index + 1);
        };
    }
    render(0);
})();
</script>"""

_WRITES = [("PATCH", "/api/project/" + field) for field in ("name", "colour", "note")]
_INITIAL = {"name": "Lentetuin", "colour": "green", "note": "Nieuw"}
_FINAL = {"name": "Herfstfeest", "colour": "blue", "note": "Oktober"}


class StageForm(WorkflowForm):
    """Reuse the local TLS login and JSON GET. Persist one independently named key at a time."""

    def __init__(self):
        super().__init__()
        self.html = _STAGES
        self.skip = self.drop = self.drift = None
        self.audit = []

    def server(self):
        state = self

        class Handler(super().server()):
            def do_PATCH(self):
                state.posts.append((self.command, self.path))
                if (state.posts[-1] not in _WRITES or self.headers.get("Cookie") != "user=localdemo"):
                    self.send_error(403)
                    return
                key = self.path.rsplit("/", 1)[-1]
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if set(data) != {key}:
                    self.send_error(400)
                    return
                state.audit.append((key, data[key], state.api_reads))
                if state.skip != key:
                    state.fields.update(data)
                if state.drift == key:
                    state.fields["note"] = "Andere versie"
                if state.drop == key:
                    self.close_connection = True
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

            do_PUT = do_POST = do_PATCH

        return Handler


def test_one_parent_channel_accepts_multiple_verified_saves_and_exact_field_masks():
    caller, child = socket.socketpair()
    with caller, child:
        caller.settimeout(1)
        fingerprint = "a" * 64
        fd = child.fileno()
        for indices, mask in (([0, 7], 129), ([2, 1], 6), ([3, 5, 6, 4], 120)):
            caller.sendall(b"+")
            assert site._permit(fd, "reuse", fingerprint)
            assert caller.recv(65) == b"R" + fingerprint.encode()
            caller.sendall(b"+")
            assert site._permit(fd, "verified", indices)
            assert caller.recv(2) == b"V" + bytes([mask])
        child.close()
        assert caller.recv(1) == b""


@pytest.mark.parametrize("invalid", [[], [0, 0], [8], [-1], [True], ["1"], 0, None])
def test_malformed_stage_indexes_do_not_reach_the_parent(invalid):
    caller, child = socket.socketpair()
    with caller, child:
        caller.settimeout(1)
        with pytest.raises(ValueError):
            site._permit(child.fileno(), "verified", invalid)
        child.close()
        assert caller.recv(1) == b""


@pytest.fixture
def stages(monkeypatch, request):
    monkeypatch.setattr(forms, "LocalForm", StageForm)
    lab = request.getfixturevalue("local_form")
    assert type(lab.web) is StageForm
    session = site._session
    click = site._await_click
    lab.previews = []

    def preview(page, address, deadline):
        if page.locator("#remember").count():
            lab.previews.append(page.locator("body").inner_text())
        click(page, address, deadline)

    monkeypatch.setattr(site, "_await_click", preview)
    lab.after_proof = None
    lab.verified = []

    def observed(*args, authorize, **kwargs):
        def permit(*decision):
            result = authorize(*decision)
            if decision and decision[0] == "verified":
                lab.verified.append((decision[1], lab.web.api_reads))
                if lab.after_proof:
                    lab.after_proof()
            return result
        return session(*args, authorize=permit, **kwargs)

    monkeypatch.setattr(site, "_session", observed)
    return lab


def test_three_saves_one_prompt_with_fresh_proof_after_each(stages):
    lab = stages
    lab.remember = True
    change = _change()
    _receipt(lab.edit(change, login=True), change)
    assert lab.prompts == [[URL, "https://account.example.com/api/project/name",
                            "Projectnaam", "Lentetuin", "Herfstfeest", "Kleur", "Groen", "Blauw",
                            "Opmerking", "Nieuw", "Oktober"]]
    assert lab.web.fields == _FINAL and lab.web.posts == _WRITES
    assert len(lab.previews) == 1
    assert all("https://account.example.com" + path in lab.previews[0] for _, path in _WRITES)
    mode, fingerprint = lab.decisions[0]
    assert mode == "remember" and len(fingerprint) == 64
    expected = [item for i in range(3) for item in [(mode, fingerprint), ("verified", [i])]]
    assert lab.decisions == expected
    for i, (indices, reads) in enumerate(lab.verified):
        assert indices == [i] and reads > lab.web.audit[i][2]
        if i < 2:
            assert lab.web.audit[i + 1][2] >= reads

    lab.approve = False
    update = _change("Winterfeest", "Groen", "December")
    update["steps"].reverse()
    _receipt(lab.edit(update, known=[fingerprint]), update)
    assert lab.web.posts == _WRITES * 2
    assert lab.web.fields == {"name": "Winterfeest", "colour": "green", "note": "December"}
    expected = [item for i in (2, 1, 0) for item in [("reuse", fingerprint), ("verified", [i])]]
    assert lab.decisions[6:] == expected
    assert len(lab.prompts) == 1
    assert lab.edit(update).startswith("Stond al goed bij controle.")
    assert len(lab.decisions) == 12 and len(lab.prompts) == 1 and lab.web.posts == _WRITES * 2


def test_skip_already_correct_step_without_skipping_other_changes(stages):
    lab = stages
    lab.web.fields["colour"] = "blue"
    lab.web.html = _STAGES.replace("'Volgende'", "'Opslaan en verder'")
    change = _change()
    _receipt(lab.edit(change, login=True), change)
    assert len(lab.prompts) == 1 and lab.web.fields == _FINAL
    assert [indices for indices, _ in lab.verified] == [[0], [2]]
    assert lab.web.posts == [_WRITES[0], _WRITES[2]]


def test_revoke_after_verified_step_stops_before_second_save(stages):
    lab = stages
    lab.after_proof = lambda: setattr(lab, "allow", False)
    with pytest.raises(ValueError):
        lab.edit(_change(), login=True)
    assert len(lab.prompts) == 1 and lab.web.posts == _WRITES[:1]
    assert lab.web.fields == dict(_INITIAL, name="Herfstfeest")
    assert [indices for indices, _ in lab.verified] == [[0]]


@pytest.mark.parametrize("reason", ["decline", "changed-endpoint", "duplicate-write", "expanded", "tracker", "blur"])
def test_verify_the_whole_planned_sequence_before_first_save(stages, reason):
    lab = stages
    if reason == "decline":
        lab.approve = False
    elif reason == "changed-endpoint":
        # The last action changes while the initial preview is open.
        edited = _STAGES.replace(" + key;", " + (key === 'note' ? 'other' : key);")
        assert edited != _STAGES
        lab.before_save = lambda: setattr(lab.web, "html", edited)
    elif reason == "blur":
        lab.web.html = _STAGES.replace("app.querySelector('button').onclick = async () => {",
                                   "input.onblur = async () => {").replace(
            "if (response.ok && !last) render(index + 1);",
            "}; app.querySelector('button').onclick = () => { if (!last) render(index + 1);",
        )
    elif reason == "tracker":
        lab.web.html = _STAGES.replace(" + key;", " + (key === 'colour' ? 'analytics' : key);")
    elif reason == "duplicate-write":
        lab.web.html = _STAGES.replace("const response = await save();",
                                       "if (last) save(); const response = await save();")
    else:
        lab.web.html = _STAGES.replace("{[key]:input.value}", "last ? {[key]:input.value, notify:true} : {[key]:input.value}")
    with pytest.raises(ValueError):
        lab.edit(_change(), login=True)
    assert len(lab.prompts) == int(reason in ("decline", "changed-endpoint"))
    assert not lab.web.posts and not lab.decisions and lab.web.fields == _INITIAL


@pytest.mark.parametrize("reason", ["optimistic", "lost", "drift"])
def test_do_not_retry_an_unverified_step_or_attempt_remaining_saves(stages, reason):
    lab = stages
    if reason == "drift":
        lab.web.drift = "name"
    else:
        lab.web.skip = "colour"
        if reason == "lost":
            lab.web.drop = "colour"
    with pytest.raises(ValueError):
        lab.edit(_change(), login=True)
    assert len(lab.prompts) == 1
    assert lab.web.posts == _WRITES[:(1 if reason == "drift" else 2)]
    assert lab.web.fields["name"] == "Herfstfeest" and lab.web.fields["colour"] == "green"
    if reason == "drift":
        assert lab.web.fields["note"] == "Andere versie"
    else:
        assert [indices for indices, _ in lab.verified] == [[0]]
        assert lab.web.fields["note"] == "Nieuw"


def test_recover_lost_middle_response_only_when_get_proves_the_change(stages):
    lab = stages
    lab.web.drop = "colour"
    change = _change()
    result = lab.edit(change, login=True)
    prefix = "Waarde teruggelezen na verbindingsverlies. "
    assert result.startswith(prefix) and json.loads(result[len(prefix):]) == change
    assert lab.web.fields == _FINAL and lab.web.posts == _WRITES
    assert len(lab.prompts) == 1 and [indices for indices, _ in lab.verified] == [[0], [1], [2]]

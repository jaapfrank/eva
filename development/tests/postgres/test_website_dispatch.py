"""Real driver IPC and scheduler, local synthetic edits only."""
from __future__ import annotations

import json
import time

import pytest

from tests.postgres.test_scheduled_failure_return import database as database  # noqa: PLC0414
from tests.postgres.test_scheduled_website import URL, _case, _runs, _settle, _start, _view
from tests.postgres.test_website_action import _driver
from eva.adapters.postgres import scheduled_website
from eva.operations import website_permission as permissions, website_session as session

_EDIT = {"steps": [
    {"field": "Projectnaam", "value": "Herfstfeest"},
    {"field": "Kleur", "value": "Blauw"},
    {"field": "Opmerking", "value": "Oktober"},
]}
_GOAL = f"Zet op {URL} de projectnaam op Herfstfeest, de kleur op Blauw en de opmerking op Oktober en sla op."
_SIG = "d" * 64
_DRIVER = """
import json,socket,sys,time
from pathlib import Path
request=json.load(sys.stdin)
root=Path(__file__).parent
mode=(root/'mode').read_text()
with socket.socket(fileno=request["approval_fd"]) as channel:
    channel.settimeout(4)
    for index, mask in enumerate([5,2]):
        # A permit is tied to this exact operation, including the group signature.
        channel.sendall(b'S'+b'd'*64)
        assert channel.recv(1)==b'+'
        with (root/'attempts').open('a') as log:log.write(str(index))
        if mode=='crash' and index==1:
            sys.exit(1)
        if mode=='incomplete' and index==1:
            break
        channel.sendall(b'V'+bytes([mask]))
        assert channel.recv(1)==b'+'
        if index==0:
            (root/'verified').touch()
            while not (root/'proceed').exists():
                time.sleep(.02)
    # Closing the driver's channel before the final proof must not trigger an extra ACK.
    channel.shutdown(socket.SHUT_WR)
    time.sleep(.2)
result='Opgeslagen en opnieuw gecontroleerd. '+json.dumps(request['action'])
print(json.dumps(dict(ok=True,text=result)))
"""


@pytest.mark.parametrize("mode", ["save", "crash", "incomplete", "revoke", "cancel"])
def test_scheduler_revalidates_each_stage_and_reports_only_verified_fields(
    database, tmp_path, monkeypatch, mode
):
    with _case(database, tmp_path, monkeypatch, "stages-" + mode, goal=_GOAL) as c:
        _driver(tmp_path, monkeypatch, mode)
        (tmp_path / "driver.py").write_text(_DRIVER)
        site = scheduled_website.bind(c.scheduler, c.turn, URL, _EDIT)["site"]
        assert c.plan(website_action=_EDIT, task=_GOAL)["status"] == "verified"
        c.commit()
        assert c.scheduler.run_once() == "idle"
        until = time.monotonic() + 8
        while not (tmp_path / "verified").exists() and time.monotonic() < until:
            time.sleep(.03)
        assert (tmp_path / "verified").exists()
        assert (tmp_path / "attempts").read_text() == "0"
        assert not permissions.bind(site, session.approved({"site": site}), True)["allowed"]
        if mode == "revoke":
            permissions.revoke(site, "owner-revoked")
        elif mode == "cancel":
            c.scheduler.cancel(_view(c.svc)["schedule_id"])
        (tmp_path / "proceed").touch()
        until = time.monotonic() + 8
        while session._ACTIVE and time.monotonic() < until:
            time.sleep(.025)
        assert not session._ACTIVE
        if mode == "save":
            assert _settle(c.restart()) == "dispatched"
            work = _start(c.svc, c.clock, _view(c.svc)["work_id"])
            assert "alle 3" in " ".join(session.context(work.spec, c.turn, database))
        elif mode != "cancel":
            assert _settle(c.restart()) == "blocked" and not _runs(c.svc)
            assert "2 van de 3 velden" in _view(c.svc)["block_reason"]
        assert c.restart().run_once() == "idle"
        assert (tmp_path / "attempts").read_text() == ("0" if mode in {"cancel", "revoke"} else "01")
        allowed = permissions.bind(site, session.approved({"site": site}), True)["allowed"]
        assert allowed == ([_SIG] if mode == "save" else [])
        assert len(list(session._root().glob("*.sent"))) == 1


@pytest.fixture
def edit(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_DIR", str(tmp_path))
    (tmp_path / "private").mkdir(mode=0o700)
    prior = "b" * 32
    site = "a" * 64
    session._directory(session._root() / prior)
    pin = dict(
        action=_EDIT, url=URL, previous=prior, reuse=prior,
        profile="c" * 32, site=site, expires=int(time.time()) + 300,
        permission=permissions.bind(site, prior, True),
    )
    session._save(session._profile(pin), dict(site=site, profile=prior))
    return pin


@pytest.mark.parametrize(
    "failure", ["zero", "outside", "overlap", "twice", "no-check", "extra", "mode", "signature",
                "authority", "profile", "expired", "relogin", "lost"]
)
def test_stage_limit_identity_and_interruption_do_not_replay(edit, monkeypatch, failure):
    active = True
    attempts = []

    def prompt(*args, authorize, **kwargs):
        nonlocal active
        assert authorize("remember", _SIG)
        attempts.append(1)
        if failure == "zero":
            authorize("verified", 0)
        elif failure == "outside":
            authorize("verified", 8)
        elif failure == "no-check":
            authorize("remember", _SIG)
        assert authorize("verified", 7 if failure == "extra" else 5)
        if failure == "overlap":
            assert authorize("remember", _SIG)
        if failure in ("overlap", "twice"):
            authorize("verified", 1)
        if failure == "lost":
            raise ValueError
        if failure == "relogin":
            raise session.website_browser.SessionExpired()
        if failure == "profile":
            session._save(session._profile(edit), dict(site=edit["site"], profile="9" * 32))
        if failure == "authority":
            active = False
        if failure == "expired":
            monkeypatch.setattr(time, "time", lambda: edit["expires"] + 1)
        if failure == "mode":
            authorize()
        authorize("remember", "c" * 64 if failure == "signature" else _SIG)
        pytest.fail("unexpected second write")

    monkeypatch.setattr(session, "launch", prompt)
    item = session._item("stage-job")
    for _ in range(2):
        with pytest.raises(ValueError):
            session._edit(item, edit, edit["reuse"], lambda: active)
    assert attempts == [1]
    count = session.verified_count("stage-job", edit)
    assert count == (0 if failure in ("zero", "outside", "no-check") else 3 if failure == "extra" else 2)
    assert session.verified_count("stage-job", dict(edit, url=URL + "/other")) == 0
    if count:
        path = item.with_suffix(".progress")
        assert b"Herfstfeest" not in path.read_bytes()
        path.write_bytes(b"damaged")
        assert session.verified_count("stage-job", edit) == 0


def test_reuse_requires_a_new_permit_and_non_overlapping_evidence(edit, monkeypatch):
    permissions.remember(edit, dict(profile=edit["reuse"], changed=True, remember=_SIG, confirmed_at=int(time.time())))
    edit["permission"] = permissions.bind(edit["site"], edit["reuse"], True)

    def launch(*args, authorize, known, **kwargs):
        assert known == [_SIG]
        for mask in (4, 1, 2):
            assert authorize("reuse", _SIG)
            assert authorize("verified", mask)
        return "Opgeslagen en opnieuw gecontroleerd. " + json.dumps(_EDIT)

    monkeypatch.setattr(session, "launch", launch)
    result = session._edit(session._item("again"), edit, edit["reuse"], lambda: True)
    assert result["changed"] and result["automatic"] and result["fields"] == 3
    assert session.verified_count("again", edit) == 3

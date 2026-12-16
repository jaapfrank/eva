"""One owner-confirmed form save, with an isolated driver process and PostgreSQL."""

import json
from pathlib import Path
import sys
import time

import pytest

from tests.postgres.test_scheduled_failure_return import database as database  # noqa: PLC0414
from tests.postgres.test_scheduled_website import (
    URL,
    _case,
    _runs,
    _settle,
    _start,
    _view,
)
from eva.operations import website_session as session
from eva.application.conversation import ConversationActionInputRejected

EDIT = {"field": "Projectnaam", "value": "Zomertuin"}
GOAL = f"Wijzig op {URL} de projectnaam in Zomertuin en sla op."
_LAUNCH = session.launch
# Runs via exactly the production IPC, without a network or a real browser.
_DRIVER = """
import json, socket, sys, time
from pathlib import Path
req = json.load(sys.stdin)
assert req["action"] == {"field": "Projectnaam", "value": "Zomertuin"}
folder = Path(__file__).parent
mode = (folder/"mode").read_text()
(folder/"preview").touch()
while not (folder/"click").exists():
    time.sleep(.02)
if mode == "unchanged":
    msg = "Stond al goed bij controle. "
else:
    with socket.socket(fileno=req["approval_fd"]) as channel:
        channel.settimeout(4)
        channel.sendall(b"?")
        assert channel.recv(1) == b"+"
    with (folder/"saves").open("a") as out:
        out.write("1")
    if mode == "crash":
        sys.exit(1)
    msg = "Opgeslagen en opnieuw gecontroleerd. "
if mode == "different":
    req["action"]["value"] = "Lentetuin"
print(json.dumps({"ok": True, "text": msg + json.dumps(req["action"])}))
"""


def _driver(tmp, monkeypatch, mode):
    driver = tmp / "driver.py"
    driver.write_text(_DRIVER)
    (tmp / "mode").write_text(mode)
    monkeypatch.setattr(session, "_interpreter", lambda: Path(sys.executable))
    monkeypatch.setattr(session.website_browser, "__file__", str(driver))
    monkeypatch.setattr(session, "launch", _LAUNCH)


def _preview(tmp):
    deadline = time.monotonic() + 6
    while not (tmp / "preview").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert (tmp / "preview").exists()
    assert not (tmp / "saves").exists()


@pytest.mark.parametrize(
    "mode",
    [
        "save",
        "unchanged",
        "cancel",
        "revoke",
        "crash",
        "different",
        "report",
        "report_exception",
    ],
)
def test_action_across_process_boundary(database, tmp_path, monkeypatch, mode):
    with _case(database, tmp_path, monkeypatch, "edit-" + mode, goal=GOAL) as c:
        _driver(tmp_path, monkeypatch, mode)
        args = dict(website_action=EDIT, task=GOAL)
        result = c.plan(**args)
        assert result["status"] == "verified"
        assert (
            c.plan(1, **args)["operation_result"]["schedule_id"]
            == result["operation_result"]["schedule_id"]
        )
        assert c.scheduler.run_once() == "idle" and not (tmp_path / "preview").exists()
        c.commit()
        assert c.restart().run_once() == "idle"
        _preview(tmp_path)
        assert c.scheduler.run_once() == "idle" and not _runs(c.svc)
        if mode == "cancel":
            stopped = c.scheduler.cancel(_view(c.svc)["schedule_id"])
            assert stopped["in_flight_effects_may_complete"] is True
        if mode == "revoke":
            c.svc.watch_source.authority.stop(c.turn)
        (tmp_path / "click").touch()
        until = time.monotonic() + 8
        while session._ACTIVE and time.monotonic() < until:
            time.sleep(0.025)
        assert not session._ACTIVE
        if mode.startswith("report"):

            def unavailable(*a, **k):
                if mode == "report_exception":
                    raise RuntimeError
                return {"status": "source_unavailable"}

            monkeypatch.setattr(c.svc, "_execute", unavailable)
            assert _settle(c.restart()) == "blocked"
            assert "teruggelezen" in json.dumps(_view(c.svc))
        elif mode in {"save", "unchanged"}:
            assert _settle(c.restart()) == "dispatched"
            work = _start(c.svc, c.clock, _view(c.svc)["work_id"])
            context = " ".join(session.context(work.spec, c.turn, database))
            assert "Zomertuin" in context
            assert ("niets gewijzigd" in context) == (mode == "unchanged")
        elif mode != "cancel":
            assert _settle(c.restart()) == "blocked"
            assert not _runs(c.svc)
            assert "Lentetuin" not in json.dumps(_view(c.svc))
        assert c.restart().run_once() == "idle"
        if mode in {"save", "crash", "different", "report", "report_exception"}:
            assert (tmp_path / "saves").read_text() == "1"
        else:
            assert not (tmp_path / "saves").exists()


@pytest.mark.parametrize("mode", ["save", "unchanged", "partial", "crash", "cancel"])
def test_one_complete_group_and_no_retry(database, tmp_path, monkeypatch, mode):
    group = {"steps": [EDIT, {"field": "Kleur", "value": "Blauw"}]}
    goal = f"Zet op {URL} de projectnaam op Zomertuin en de kleur op Blauw en sla op."
    with _case(database, tmp_path, monkeypatch, "group-" + mode, goal=goal) as c:
        _driver(tmp_path, monkeypatch, mode)
        stub = _DRIVER.replace(json.dumps(EDIT), repr(group))
        stub = stub.replace('if mode == "different":', 'if mode == "partial":\n    req["action"]["steps"].pop()\nif mode == "different":')
        (tmp_path / "driver.py").write_text(stub)
        params = dict(website_action=group, task=goal)
        assert c.plan(**params)["status"] == "verified"
        c.commit()
        assert c.restart().run_once() == "idle"
        _preview(tmp_path)
        if mode == "cancel":
            c.scheduler.cancel(_view(c.svc)["schedule_id"])
        (tmp_path / "click").touch()
        until = time.monotonic() + 8
        while session._ACTIVE and time.monotonic() < until:
            time.sleep(.025)
        assert not session._ACTIVE
        if mode in {"save", "unchanged"}:
            assert _settle(c.restart()) == "dispatched"
            work = _start(c.svc, c.clock, _view(c.svc)["work_id"])
            evidence = " ".join(session.context(work.spec, c.turn, database))
            assert all(x in evidence for x in ("Zomertuin", "Blauw", "alle 2"))
            assert ("niets gewijzigd" in evidence) == (mode == "unchanged")
        elif mode != "cancel":
            assert _settle(c.restart()) == "blocked" and not _runs(c.svc)
            assert "niet alle" in json.dumps(_view(c.svc))
        assert c.restart().run_once() == "idle"
        if mode in {"cancel", "unchanged"}:
            assert not (tmp_path / "saves").exists()
        else:
            assert (tmp_path / "saves").read_text() == "1"


def test_refuse_ungrounded_or_recurring_effect_even_at_scheduler(
    database, tmp_path, monkeypatch
):
    with _case(database, tmp_path, monkeypatch, "unsafe", goal=GOAL) as c:
        for changes in (
            {"website_action": dict(EDIT, value="Lentetuin")},
            {"website_url": URL + "2"},
            {"repeat_minutes": 5},
            {"website_url": None},
            {"website_action": dict(EDIT, field="Wachtwoord")},
        ):
            request: dict = dict(task=GOAL, website_url=URL, website_action=EDIT)
            request.update(changes)
            with pytest.raises(ValueError):
                c.scheduler.schedule(c.turn, request_key="bad", request=request)
        with pytest.raises(ConversationActionInputRejected):
            c.plan(website_action=dict(EDIT, value="Ander"))
        assert not c.scheduler.list()["schedules"] and not c.calls


def test_lost_result_cannot_repeat_an_authorized_submission(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_DIR", str(tmp_path))
    (tmp_path / "private").mkdir(mode=0o700)
    pin: dict = dict(
        url=URL,
        action=EDIT,
        profile="b" * 32,
        previous=None,
        site="a" * 64,
        expires=time.time() + 180,
    )
    attempts = []

    def lost(*args, **kwargs):
        assert kwargs["authorize"]()
        attempts.append(1)
        raise ValueError

    monkeypatch.setattr(session, "launch", lost)
    for _ in range(2):
        with pytest.raises(ValueError):
            session._edit(session._item("same"), pin, None, lambda: True)
    assert attempts == [1]


@pytest.mark.parametrize("reason", ["expired", "denied", "after_save"])
def test_login_recovery_only_before_first_approval(tmp_path, monkeypatch, reason):
    monkeypatch.setenv("EVA_DATA_DIR", str(tmp_path))
    (tmp_path / "private").mkdir(mode=0o700)
    prior = "d" * 32
    pin: dict = dict(
        url=URL,
        action=EDIT,
        profile="b" * 32,
        previous=prior,
        site="a" * 64,
        expires=time.time() + 180,
    )
    session._directory(session._root() / prior)
    session._save(session._profile(pin), {"profile": prior, "site": pin["site"]})
    opened = []

    def prompt(profile, url, *, interactive, authorize, **kwargs):
        opened.append(interactive)
        if not interactive:
            if reason == "denied":
                raise ValueError
            if reason == "after_save":
                assert authorize()
            raise session.website_browser.SessionExpired
        assert authorize()
        return "Opgeslagen en opnieuw gecontroleerd. " + json.dumps(EDIT)

    monkeypatch.setattr(session, "launch", prompt)
    item = session._item("refresh")
    if reason == "expired":
        assert (
            session._edit(item, pin, prior, lambda: True)["profile"] == pin["profile"]
        )
        assert opened == [False, True]
    else:
        with pytest.raises(ValueError):
            session._edit(item, pin, prior, lambda: True)
        assert opened == [False]

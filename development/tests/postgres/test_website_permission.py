"""Private browser permission covers one exact operation, never an ambient write grant."""

from __future__ import annotations

from dataclasses import replace
import time

import pytest

from tests.postgres.test_scheduled_failure_return import database as database  # noqa: PLC0414
from tests.postgres.test_scheduled_website import Actions, Call, URL, _case, _settle
from tests.postgres.test_website_action import EDIT, GOAL, _driver
from eva.adapters.postgres import scheduled_website
from eva.application.conversation import ConversationActionInputRejected, GroundedReply
from eva.operations import (
    website_action,
    website_forms,
    website_permission as permissions,
)
from eva.operations import website_session as session

SIG = "e" * 64
PRIOR = "1" * 32


@pytest.fixture
def saved(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_DIR", str(tmp_path))
    (tmp_path / "private").mkdir(mode=0o700)
    site = "a" * 64
    pin = dict(site=site, reuse=PRIOR, permission=permissions.bind(site, PRIOR, True))
    session._save(session._profile(pin), dict(site=site, profile=PRIOR))
    issued = int(time.time())
    receipt = dict(profile=PRIOR, changed=True, remember=SIG, confirmed_at=issued)
    permissions.remember(pin, receipt)
    return site, pin, receipt


def test_permission_is_bound_to_login_and_owner_selection_and_never_renewed(
    saved, monkeypatch
):
    site, pin, receipt = saved
    assert permissions.bind(site, PRIOR, True)["allowed"] == [SIG]
    assert not permissions.bind(site, PRIOR, False)["allowed"]
    assert not permissions.bind(site, "2" * 32, True)["allowed"]
    assert not permissions.bind("b" * 64, PRIOR, True)["allowed"]
    assert not permissions.active(pin, PRIOR)  # admitted before first approval
    rebound = dict(pin, permission=permissions.bind(site, PRIOR, True))
    assert permissions.current(rebound, PRIOR, "reuse", SIG)
    with pytest.raises(ValueError):
        permissions.current(rebound, PRIOR, "reuse", "d" * 64)
    monkeypatch.setattr(time, "time", lambda: receipt["confirmed_at"] + 27 * 86400)
    permissions.remember(pin, dict(receipt, confirmed_at=int(time.time())))
    monkeypatch.setattr(time, "time", lambda: receipt["confirmed_at"] + 30 * 86400)
    assert not permissions.active(rebound, PRIOR)
    with pytest.raises(ValueError):
        permissions.current(rebound, PRIOR, "reuse", SIG)


def test_revoking_cancels_pending_grant_and_replay_cannot_cancel_later_consent(saved):
    site, pin, receipt = saved
    old = dict(pin, permission=permissions.bind(site, PRIOR, True))
    assert permissions.revoke(site, "original") == "revoked"
    permissions.remember(old, receipt)
    assert not permissions.active(old, PRIOR)
    with pytest.raises(ValueError):
        permissions.claim(old, PRIOR, "reuse", SIG, lambda: pytest.fail("revoked"))
    fresh = dict(pin, permission=permissions.bind(site, PRIOR, True))
    permissions.remember(fresh, receipt)
    assert permissions.revoke(site, "original") == "revoked"
    assert permissions.bind(site, PRIOR, True)["allowed"] == [SIG]
    assert session.approved(pin) == PRIOR


def test_scope_ignores_the_current_value_but_not_target_or_method():
    shape = {
        "fields": [{"label": "Titel", "name": "title", "type": "text", "target": True}],
        "action": URL + "/save",
        "method": "PATCH",
    }
    sig = website_forms._fingerprint(URL, dict(shape=shape, old="One"))
    assert sig == website_forms._fingerprint(URL, dict(shape=shape, old="Two"))
    for change in (
        dict(method="PUT"),
        dict(action=URL + "/other"),
        dict(fields=[dict(shape["fields"][0], name="subtitle")]),
    ):
        assert sig != website_forms._fingerprint(URL, dict(shape=dict(shape, **change)))


@pytest.mark.parametrize(
    "lead",
    [
        "Bekijk alleen",
        "Lees",
        "Controleer",
        "Als het kan, verander",
        "Bijvoorbeeld",
        "Vraag eerst toestemming voor",
    ],
)
def test_a_read_or_ambiguous_request_never_reuses(lead):
    assert not website_action.direct_edit(
        f"{lead} de Projectnaam Zomertuin op {URL}", URL, EDIT
    )


@pytest.mark.parametrize(
    "text",
    [
        GOAL,
        f"Eva, zet de Projectnaam op {URL} op Zomertuin.",
        f"Wil je de Projectnaam op {URL} wijzigen in Zomertuin?",
    ],
)
def test_current_direct_edit_can_reuse(text):
    assert website_action.direct_edit(text, URL, EDIT)


def test_private_tool_revoke_is_repeatable_and_isolated(
    database, tmp_path, monkeypatch
):
    with _case(database, tmp_path, monkeypatch, "manage", goal=GOAL) as c:
        site = scheduled_website.bind(c.scheduler, c.turn, URL, EDIT)["site"]
        pin = dict(
            site=site, reuse=PRIOR, permission=permissions.bind(site, PRIOR, True)
        )
        session._save(session._profile(pin), dict(site=site, profile=PRIOR))
        permissions.remember(
            pin,
            dict(
                profile=PRIOR, changed=True, remember=SIG, confirmed_at=int(time.time())
            ),
        )
        withdraw = Call("withdraw", "revoke_website_permission", {"website_url": URL})
        route = Actions(database, c.svc)
        with pytest.raises(ConversationActionInputRejected):
            route.execute(
                replace(c.turn, text=f"Heb je nog toestemming op {URL}?"), withdraw
            )
        t = replace(
            c.turn,
            message_id="withdraw",
            text=f"Trek de toestemming voor automatisch opslaan op {URL} in.",
        )
        c.journal.admit(t)
        result = route.execute(t, withdraw)
        assert result.output["operation_result"] == {"status": "revoked"}
        assert route.execute(t, withdraw) == result
        assert (
            session.approved(pin) == PRIOR
            and not permissions.bind(site, PRIOR, True)["allowed"]
        )
        assert not c.scheduler.list()["schedules"] and not c.calls


@pytest.mark.parametrize("outcome", ["success", "missing", "recovered"])
def test_saved_scope_requires_validated_result_then_new_message(
    database, tmp_path, monkeypatch, outcome
):
    with _case(database, tmp_path, monkeypatch, "scope-" + outcome, goal=GOAL) as c:
        _driver(tmp_path, monkeypatch, "edit")
        driver = tmp_path / "driver.py"
        driver.write_text(
            """
import json,socket,sys
from pathlib import Path
req=json.load(sys.stdin)
scope='e'*64
reuse=req.get("known")==[scope]
assert req["interactive"] != reuse
with socket.socket(fileno=req['approval_fd']) as s:
    s.settimeout(4)
    s.sendall((b"R" if reuse else b"S")+scope.encode())
    assert s.recv(1)==b"+"
log=Path(__file__).parent/"attempts"
with log.open("a") as out:out.write("R" if reuse else "S")
outcome="""
            + repr(outcome)
            + """
proof="Waarde teruggelezen na verbindingsverlies. " if outcome=="recovered" else "Opgeslagen en opnieuw gecontroleerd. "
print(json.dumps({"ok":outcome!="missing","text":proof+json.dumps(req["action"])}))
"""
        )
        assert c.plan(website_action=EDIT, task=GOAL)["status"] == "verified"
        c.commit()
        assert _settle(c.restart()) == (
            "blocked" if outcome == "missing" else "dispatched"
        )
        next_turn = replace(
            c.turn, message_id="later", text=GOAL.replace("Zomertuin", "Wintertuin")
        )
        changed = dict(EDIT, value="Wintertuin")
        c.journal.admit(next_turn)
        pin = scheduled_website.bind(c.scheduler, next_turn, URL, changed)
        assert bool(pin["permission"]["allowed"]) == (outcome == "success")
        if outcome == "success":
            c.restart().schedule(
                next_turn,
                request_key="next",
                request={
                    "task": next_turn.text,
                    "website_url": URL,
                    "website_action": changed,
                },
            )
            c.journal.commit_reply(
                next_turn,
                GroundedReply(
                    next_turn.conversation_id,
                    next_turn.message_id,
                    "Ik controleer het.",
                    (),
                    next_turn.occurred_at,
                    "test",
                ),
            )
            assert _settle(c.restart()) == "dispatched"
            assert (tmp_path / "attempts").read_text() == "SR"
        else:
            assert (tmp_path / "attempts").read_text() == "S"

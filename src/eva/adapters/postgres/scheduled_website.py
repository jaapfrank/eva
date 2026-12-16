"""Private, explicitly approved website reads for the existing work scheduler."""
from __future__ import annotations

import re
import secrets
import time

from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.scheduled_login import UnverifiedLogin, key
from eva.contracts.canonical_json import canonical_sha256
from eva.data_paths import runtime_data_dir
from eva.operations import website_session as session
from eva.operations.website_browser import validate_url

BLOCKED = ("Ik kon de afgeschermde pagina niet controleren. Kijk of je op de juiste pagina bent "
           "ingelogd en de site aan Eva hebt teruggegeven. Er is geen vervolgactie uitgevoerd.")


def identity(scheduler, turn, request, resume):
    try:
        if (scheduler.audience_adapter is not None or resume or scheduler.service.digital_profile is None
                or set(request) - {"task", "website_url", "repeat_minutes"}):
            raise ValueError
        url = request["website_url"]
        validate_url(url)
        if len(url) > 260 or not session.available():
            raise ValueError
        return key(turn, "website:" + url)
    except Exception:
        raise UnverifiedLogin("No safe private website login available") from None


def _site(scheduler, turn, url):
    from eva.operations.ha_headless_pairing import is_headless_ha_blocked

    source = scheduler.service.watch_source
    source._authorize(turn)
    mandate = source.authority
    if (source.public.mandate != runtime_data_dir() / "private/mcp-owner-mandate.json"
            or mandate._read()["public_https"] is not True or is_headless_ha_blocked(runtime_data_dir())):
        raise ValueError
    return canonical_sha256([turn.tenant_id, turn.installation_id, turn.principal_id, turn.conversation_id,
                             str(scheduler.service.principal_binding_id), mandate.configuration_sha256, url])


def bind(scheduler, turn, url):
    try:
        site = _site(scheduler, turn, url)
        # Reuse an existing approval only when this owner supplied the same target.
        mention = re.search(r"(?:^|[\s<(])" + re.escape(url) + r"(?=$|[\s>)])", turn.text)
        previous = session.approved({"site": site})
        reuse = previous if mention else None
        return {"source": session.source_id(turn), "url": url, "site": site,
                "mandate": scheduler.service.watch_source.authority.configuration_sha256,
                "profile": secrets.token_hex(16), "reuse": reuse, "previous": previous, "expires": int(time.time()) + 600}
    except Exception:
        raise UnverifiedLogin("Website approval unavailable") from None


def work_id(scheduler, row, request, *, launching=False):
    revision = row.revision if launching else row.revision + 1
    admission = row.thread_id + (f":cycle:{revision}" if request.get("repeat_minutes") else "")
    turn = scheduler._restore_turn(request)
    return "work:eva-chat:" + str(scheduler.service.admission_identity(turn, admission))


def status(scheduler, request):
    try:
        pin = request["website"]
        turn = scheduler._restore_turn(request)
        if (not scheduler._series_current(request) or session.source_id(turn) != pin["source"]
                or _site(scheduler, turn, request["website_url"]) != pin["site"]
                or pin["url"] != request["website_url"]):
            raise ValueError
        journal = PostgresConversationJournal(scheduler.engine, scheduler.service.conversation_scope)
        if journal.committed_reply(turn) is None:
            if time.time() >= pin["expires"]:
                raise ValueError
            return {"state": "waiting"}
        return {"state": "none"}
    except Exception:
        return {"state": "blocked", "reason": BLOCKED}


def waiting(scheduler, row, request):
    return session.busy(work_id(scheduler, row, request))


def stop(scheduler, row, request):
    if "website" in request:
        session.stop(work_id(scheduler, row, request, launching=row.phase == "launching"))


def probe(scheduler, row, request, baseline):
    def still_active():
        # Never hold a database lock during Chromium startup, sign-in or navigation.
        with scheduler.engine.connect() as conn:
            scheduler._authorize(conn)
            from eva.adapters.postgres.operational_timeline import operational_checkpoints
            current = conn.execute(scheduler._rows().where(
                operational_checkpoints.c.thread_id == row.thread_id)).one_or_none()
            if (not current or current.phase != "scheduled" or current.status != "active"
                    or current.revision != row.revision or current.deadline != row.deadline
                    or scheduler._request(conn, row.thread_id) != request):
                return False
        return status(scheduler, request)["state"] == "none"

    from eva.adapters.postgres.scheduled_login import UNMEASURED
    initial = baseline == UNMEASURED
    try:
        outcome = session.poll(work_id(scheduler, row, request), request["website"], initial, still_active,
                               None if initial else baseline)
        if outcome is None:
            return "waiting", None
        return "observed", outcome[0]
    except Exception:
        return ("blocked" if initial else "unavailable"), None


def confirm(scheduler, row, request, *, launching=False):
    try:
        session.confirm(work_id(scheduler, row, request, launching=launching), request["website"])
        return True
    except Exception:
        return False

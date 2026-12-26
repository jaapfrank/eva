"""Owner-scoped website reads, explicit edits and revocation for the existing planner."""
from __future__ import annotations

import secrets
import time

from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.scheduled_login import UnverifiedLogin, key
from eva.contracts.canonical_json import canonical_sha256
from eva.data_paths import runtime_data_dir
from eva.operations import website_permission as permission, website_session as session
from eva.operations.website_action import direct_edit, mentions_url, requests_revocation, validate_action
from eva.operations.website_browser import validate_url

BLOCKED = ("Ik kon de afgeschermde pagina niet controleren. Kijk of je op de juiste pagina bent "
           "ingelogd en de site aan Eva hebt teruggegeven. Er is geen vervolgactie uitgevoerd.")


def _grouped(request):
    action = request.get("website_action")
    return isinstance(action, dict) and "steps" in action


def block_reason(request):
    if _grouped(request):
        return ("Ik heb niet alle gevraagde waarden kunnen controleren. Ik stuur dit formulier niet nog "
                "eens op. Controleer welke wijzigingen de website heeft bewaard.")
    if "website_action" in request:
        return ("Ik heb geen bevestiging van de nieuwe waarde. Ik probeer het niet opnieuw, "
                "zodat je geen dubbele wijziging krijgt. Controleer het veld op de website.")
    return BLOCKED


def interrupted(scheduler, row, request):
    """Report only the verified portion, even when the browser crashed before its final receipt."""
    if _grouped(request):
        try:
            job = work_id(scheduler, row, request, launching=row.phase == "launching")
            total = len(request["website_action"]["steps"])
            count = session.verified_count(job, request["website"])
            if 0 < count <= total:
                return (f"Ik heb {count} van de {total} velden na het opslaan gecontroleerd. "
                        "De eindcontrole ontbreekt. Eerdere wijzigingen kunnen bewaard zijn. "
                        "Ik stuur het formulier niet nog eens op.")
        except (KeyError, ValueError, OSError):
            pass
    return block_reason(request)


def report_failure(request, reason):
    # Reached only after verification, when admission of the reporting job fails.
    if _grouped(request):
        return ("Ik heb alle gevraagde waarden teruggelezen. Het verslag kon ik niet afmaken. "
                "Ik laat het formulier staan.")
    if "website_action" in request:
        return ("Ik heb de gewenste waarde op de website teruggelezen. Het verslag kon ik "
                "niet afmaken. Ik laat de wijziging staan.")
    return reason


def instructions(request):
    if _grouped(request):
        return ("Geef één korte terugmelding van de gecontroleerde waarden van dit formulier. "
                "Vermeld of je hebt opgeslagen. Herhaal de opdracht niet.")
    if "website_action" in request:
        return ("De websitecontrole is klaar. Meld wat er bij het opnieuw openen in het veld stond "
                "en of je het hebt aangepast. Voer de wijziging niet opnieuw uit.")
    if "watch" in request:
        return "De beginstand is al opgeslagen. Meld nu het gevraagde resultaat van de wijziging."
    return "Beantwoord nu de eenmalige vraag."


def identity(scheduler, turn, request, resume):
    try:
        if (scheduler.audience_adapter is not None or resume or scheduler.service.digital_profile is None
                or set(request) - {"task", "website_url", "repeat_minutes", "website_action"}):
            raise ValueError
        url = request["website_url"]
        validate_url(url)
        if "website_action" in request:
            if "repeat_minutes" in request:
                raise ValueError
            validate_action(url, request["website_action"], turn.text)
        if len(url) > 260 or not session.available():
            raise ValueError
        return key(turn, "website:" + url)
    except Exception:
        raise UnverifiedLogin("No safe private website login available") from None


def _site(service, turn, url):
    from eva.operations.ha_headless_pairing import is_headless_ha_blocked

    source = service.watch_source
    source._authorize(turn)
    mandate = source.authority
    if (source.public.mandate != runtime_data_dir() / "private/mcp-owner-mandate.json"
            or mandate._read()["public_https"] is not True or is_headless_ha_blocked(runtime_data_dir())):
        raise ValueError
    return canonical_sha256([turn.tenant_id, turn.installation_id, turn.principal_id, turn.conversation_id,
                             str(service.principal_binding_id), mandate.configuration_sha256, url])


def revoke(service, turn, url):
    """Stop reusing edit consent without destroying the separate sign-in."""
    try:
        service.validate_authority(turn)
        key(turn, "website:" + url)
        validate_url(url)
        if not requests_revocation(turn.text, url):
            raise ValueError
        site = _site(service, turn, url)
        return {"status": permission.revoke(site, session.source_id(turn))}
    except Exception:
        raise UnverifiedLogin("Could not verify website permission revocation") from None


def bind(scheduler, turn, url, action=None):
    try:
        site = _site(scheduler.service, turn, url)
        # Reuse an existing approval only when this owner supplied the same target.
        mention = mentions_url(turn.text, url)
        previous = session.approved({"site": site})
        reuse = previous if mention else None
        return {"source": session.source_id(turn), "url": url, "site": site,
                "mandate": scheduler.service.watch_source.authority.configuration_sha256,
                **({"action": validate_action(url, action, turn.text),
                    "permission": permission.bind(site, reuse, direct_edit(turn.text, url, action))}
                   if action is not None else {}),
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
                or _site(scheduler.service, turn, request["website_url"]) != pin["site"]
                or pin["url"] != request["website_url"]):
            raise ValueError
        if "action" in pin or "website_action" in request:
            if ("watch" in request or "repeat_minutes" in request
                    or pin["action"] != validate_action(pin["url"], request["website_action"], turn.text)):
                raise ValueError
            scheduler.service.watch_source.authority.authorize_current(phase="execute", operation_kind="effect")
        journal = PostgresConversationJournal(scheduler.engine, scheduler.service.conversation_scope)
        if journal.committed_reply(turn) is None:
            if time.time() >= pin["expires"]:
                raise ValueError
            return {"state": "waiting"}
        return {"state": "none"}
    except Exception:
        return {"state": "blocked", "reason": block_reason(request)}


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

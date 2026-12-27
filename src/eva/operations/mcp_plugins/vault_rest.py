"""Release REST results only to the same registered service and vault entry."""
from eva.operations.mcp_plugins.common import utc_now_iso
from eva.operations.mcp_plugins.login_proof import service_version
from eva.operations.mcp_plugins.vault_connection import _existing_slot, registry, transaction


def _same_service(current, expected):
    if not isinstance(current, dict):
        return False
    if not expected.get("login_proof") and current.get("verified") is True:
        expected = {**expected, "verified": True}
    # Another successful read can change these two fields during the request.
    return {**current, "last_summary": None, "updated_at": None} == {
        **expected, "last_summary": None, "updated_at": None}


def rest_request(hub, sid, cfg, params):
    """Bind the submitted credential and discard responses after a change."""
    failure = {"ok": False, "service_id": sid}
    changed = {**failure, "status": "connection_changed",
               "message_nl": "De koppeling is gewijzigd. De uitkomst is niet vrijgegeven."}
    missing = {**failure, "status": "needs_credentials",
               "message_nl": "Controleer de toegang in het beveiligde koppelvak."}
    with transaction(hub):
        if not _same_service(hub._load_service_cfg(sid), cfg):
            return changed
        slot = _existing_slot(hub, sid)
        if slot is None:
            return missing
        proof = cfg.get("login_proof")
        if proof is not None and (cfg.get("verified") is not True
                or proof.get("service_sha256") != service_version(cfg)
                or proof.get("credential_sha256") != slot):
            return changed
        credentials = hub._get_credentials(sid)
        if _existing_slot(hub, sid) != slot:
            return changed

    # No registry or vault lock across network I/O. Never use an upstream
    # error body to decide which grant to request or expose driver diagnostics.
    try:
        result = hub._exec_rest_api(sid, cfg, params, credentials=credentials)
    except TimeoutError:
        result = None
    with transaction(hub), registry(hub) as services:
        current = services.get(sid)
        if current is None or not _same_service(current, cfg) or _existing_slot(hub, sid) != slot:
            return changed
        if result is None:
            return {**failure, "status": "timeout",
                    "message_nl": "De dienst antwoordde niet op tijd. De uitkomst is onbekend."}
        status = result["http_status"]
        if status == 401:
            return {**missing, "http_status": status}
        if status == 403:
            return {**failure, "status": "access_denied", "http_status": status,
                    "message_nl": "De dienst weigert deze handeling."}
        if not 200 <= status < 300:
            return {**failure, "status": "request_failed", "http_status": status,
                    "message_nl": "De dienst heeft de aanvraag niet bevestigd."}
        current.update(verified=True, last_summary=result["summary_nl"][:200], updated_at=utc_now_iso())
        return result

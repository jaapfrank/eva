"""Distinguish a posted owner card from manual and legacy integrations."""


def login_request(hub, payload) -> str | None:
    identifier = payload.get("request_id")
    if not identifier:
        return None
    pending = hub.get_pending_connection()
    if (not pending or pending.get("request_id") != identifier
            or pending.get("service_id") != payload.get("service_id")
            or pending.get("service_kind") != payload.get("service_kind")):
        raise ValueError("Dit koppelvak is verlopen of vervangen. Open het huidige verzoek.")
    # Other existing forms do not attest a resumable login. For supported
    # cards the vault checks the exact endpoint, ID and auth mode under lock.
    if (pending["service_kind"] in {"email", "calendar", "rest_api", "unifi_network", "unifi_protect"}
            and pending["auth_mode"] != "ics_url"
            and pending.get("default_url", "").startswith(("https://", "imaps://"))):
        return identifier
    return None

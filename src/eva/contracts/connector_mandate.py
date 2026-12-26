"""Validate the same private connector grant at installation and at use."""

from datetime import UTC, datetime
import ipaddress
import json

CONNECTOR_MANDATE = "OwnerConnectorMandate/v1"


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("ambiguous connector mandate")
    return result


def parse_connector_mandate(raw: str) -> dict:
    try:
        payload = json.loads(raw, object_pairs_hook=_unique_fields)
        return _validate(payload)
    except (ValueError, TypeError, RecursionError) as exc:
        raise RuntimeError("connector owner mandate is invalid") from exc


def _validate(payload: object) -> dict:
    fields = {"contract", "mandate_id", "tenant_id", "installation_id",
              "owner_principal_id", "issued_at", "authorization_source",
              "enabled", "public_https", "local_networks"}
    if (not isinstance(payload, dict) or set(payload) != fields
            or payload.get("contract") != CONNECTOR_MANDATE
            or type(payload.get("enabled")) is not bool
            or type(payload.get("public_https")) is not bool
            or not isinstance(payload.get("local_networks"), list)
            or len(payload["local_networks"]) > 32
            or any(not isinstance(payload.get(key), str)
                   or not 1 <= len(payload[key]) <= 2048
                   for key in fields - {"enabled", "public_https", "local_networks"})):
        raise RuntimeError("connector owner mandate is invalid")
    issued = datetime.fromisoformat(payload["issued_at"].replace("Z", "+00:00"))
    if issued.tzinfo is None or issued > datetime.now(UTC):
        raise RuntimeError("connector mandate issue time is invalid")
    for network in payload["local_networks"]:
        if not isinstance(network, str):
            raise RuntimeError("connector local network scope is invalid")
        parsed = ipaddress.ip_network(network, strict=True)
        if (not parsed.is_private or parsed.is_loopback or parsed.is_link_local
                or parsed.is_multicast or parsed.is_unspecified):
            raise RuntimeError("connector local network scope is invalid")
    return payload

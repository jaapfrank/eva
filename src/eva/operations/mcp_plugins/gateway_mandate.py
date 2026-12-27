"""Provision the first connector grant without replacing an owner decision."""

import os
from pathlib import Path

from eva.contracts.canonical_json import canonical_json_bytes
from eva.contracts.connector_mandate import CONNECTOR_MANDATE, parse_connector_mandate
from eva.operations.installer_identity_storage import read_private_artifact, write_private_once
from eva.operations.mcp_plugins.common import utc_now_iso


def ensure_connector_mandate(
    path: Path, *, existing_artifacts: tuple[Path, ...],
    tenant_id: str, installation_id: str, owner_principal_id: str,
) -> None:
    """Called under the gateway mandate lock, before issuing any new tokens."""
    if not os.path.lexists(path):
        if any(os.path.lexists(item) for item in existing_artifacts):
            raise RuntimeError("existing gateway requires its original connector mandate")
        mandate_payload = {
            "authorization_source": "appliance_owner_setup",
            "contract": CONNECTOR_MANDATE,
            "enabled": True,
            "installation_id": installation_id,
            "issued_at": utc_now_iso(),
            "local_networks": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"],
            "mandate_id": f"mandate:{installation_id}:owner",
            "owner_principal_id": owner_principal_id,
            "public_https": True,
            "tenant_id": tenant_id,
        }
        # Exclusive creation also guards against a concurrent non-locking writer.
        write_private_once(path, canonical_json_bytes(mandate_payload))
        return

    raw = read_private_artifact(path, label="connector mandate")
    try:
        current = parse_connector_mandate(raw.decode("utf-8"))
    except UnicodeError as exc:
        raise RuntimeError("invalid connector mandate") from exc
    if (current["tenant_id"] != tenant_id
            or current["installation_id"] != installation_id
            or current["owner_principal_id"] != owner_principal_id):
        raise RuntimeError("connector mandate belongs to a different owner scope")

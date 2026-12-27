"""Bind the digital worker to the same built-in catalog that Core publishes at startup."""

import asyncio
import os
from urllib.parse import urlsplit
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from eva.bootstrap.runtime_settings import RuntimeSettings


def _managed_catalog() -> Path | None:
    # Match the embedded gateway host boundary, including explicit opt-in.
    raw = os.environ.get("EVA_MCP_GATEWAY_CATALOG_FILE", "").strip()
    url = os.environ.get("EVA_MCP_GATEWAY_URL", "").strip()
    toggle = os.environ.get("EVA_EMBEDDED_GATEWAY_ENABLED", "true").strip().lower()
    if not raw or not url or toggle in {"0", "false", "no", "off"}:
        return None
    path = Path(raw)
    if path.name != "mcp-gateway-catalog.json" or path.parent.name != "private":
        return None
    parsed = urlsplit(url)
    if toggle == "force" or (
        parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
        and parsed.port in (None, 44712) and (path.parent.parent / "secrets").is_dir()
    ):
        return path
    return None


async def digital_worker_settings() -> "RuntimeSettings":
    """Wait only for the embedded installer catalog. Never rewrite a provider or a grant."""
    from eva.bootstrap.runtime_settings import RuntimeSettings

    path = _managed_catalog()
    if path is None:
        return RuntimeSettings.from_environment()

    from eva.adapters.credentials.runtime_files import read_runtime_secret_file
    from eva.contracts.canonical_json import canonical_json_bytes
    from eva.operations.appliance_mcp_gateway import build_appliance_gateway_catalog
    from eva.providers.mcp_gateway import parse_mcp_gateway_catalog

    expected = canonical_json_bytes(build_appliance_gateway_catalog()).decode()
    required = parse_mcp_gateway_catalog(expected)
    # The wizard can write its previous revision immediately before starting
    # Core and worker. The gateway may be unreachable during this same window.
    for attempt in range(81):
        if attempt:
            await asyncio.sleep(0.25)
        try:
            if read_runtime_secret_file(str(path), setting_name="EVA_MCP_GATEWAY_CATALOG_FILE") != expected:
                continue
            loaded = RuntimeSettings.from_environment()
        except RuntimeError as error:
            if (str(error).startswith("EVA_MCP_GATEWAY_CATALOG_FILE changed ")
                    or (str(error).startswith("EVA_MCP_GATEWAY_CATALOG_FILE ")
                        and isinstance(error.__cause__, FileNotFoundError))):
                continue
            raise
        # Check the snapshot actually captured by the provider, even if an
        # atomic replacement raced the read. Preserve any additional catalog.
        if loaded.external_provider is not None:
            gateways = [p.settings for p in loaded.external_provider.providers if p.provider_id == "mcp_gateway"]
            if len(gateways) == 1 and gateways[0].specs[:len(required)] == required:
                return loaded
        # A concurrent replacement could have supplied the stale snapshot.
        # No worker lane has been created yet. Try again within the same bound.
    raise RuntimeError("digital worker timed out waiting for the embedded Core catalog")

"""Bind public HTTP tools to the same owner authority as connector discovery."""
import logging
import os
from pathlib import Path

from eva.providers.mcp_owner_authority import McpOwnerAuthority

_LOG = logging.getLogger(__name__)


def bind_connector_authority(hub, engine):
    """Apply the existing persistent mandate, including pause and revocation."""
    path = Path(os.environ["EVA_MCP_AUTONOMY_MANDATE_FILE"])
    if path != hub.runtime_root / "private" / "mcp-owner-mandate.json":
        return
    try:
        authority = McpOwnerAuthority(engine, str(path))
        hub.public_authorize = authority.authorize_current
    except Exception as exc:
        _LOG.warning("Public connector authorization unavailable type=%s", type(exc).__name__)

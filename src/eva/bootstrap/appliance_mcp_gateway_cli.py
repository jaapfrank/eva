"""CLI and embedded Core helpers for Eva's local authenticated MCP Gateway."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import secrets
import sys
from threading import Event
from typing import Any, AsyncIterator, Callable
from urllib.parse import urlsplit

import sqlalchemy as sa

from eva.bootstrap.pocket_device_approval import (
    BrowserPocketApproval,
    PocketDeviceApproval,
    current_appliance_pocket_pairing_loader,
)
from eva.bootstrap.telegram_ingress import run_embedded_telegram_ingress
from eva.contracts.canonical_json import canonical_json_bytes
from eva.data_paths import runtime_data_dir
from eva.operations.appliance_mcp_gateway import (
    ApplianceMcpGatewayServer,
    UniversalIntegrationHub,
    build_appliance_gateway_catalog,
)
from eva.operations.appliance_pocket_approval_ipc import PocketApprovalServer
from eva.operations.appliance_pocket_pairing import CurrentOwnerPocketPairings
from eva.operations.ha_headless_pairing import HeadlessHaPairingService as _HeadlessHaPairingService  # noqa: F401
from eva.operations.local_cpu_brain_profile import build_hybrid_nervous_system_status as _build_hybrid_nervous_system_status  # noqa: F401
from eva.operations.installer_identity_storage import atomic_write_private
from eva.operations.personal_briefing_daemon import PersonalBriefingService as _PersonalBriefingService  # noqa: F401
from eva.operations.personal_calendar_routes import TravelRouteProvider as _TravelRouteProvider  # noqa: F401
from eva.operations.vault_fill_link import mint_pending_vault_fill_link as _mint_pending_vault_fill_link  # noqa: F401
from eva.operations.vault_password_importer import execute_vault_import as _execute_vault_import  # noqa: F401
from eva.operations.wall_dashboard_boards import WallBoardsRegistry as _WallBoardsRegistry  # noqa: F401
from eva.providers.private_owner_authority import configured_private_owner_resolver


def _read_or_create_token(path: Path) -> str:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.is_file():
        atomic_write_private(path, (secrets.token_urlsafe(36) + "\n").encode("utf-8"))
    return path.read_text(encoding="utf-8").strip()


def sync_appliance_gateway_catalog(runtime_root: Path) -> None:
    """Ensure ``mcp-gateway-catalog.json`` matches ``BUILTIN_TOOL_DEFINITIONS``."""
    priv_dir = runtime_root / "private"
    try:
        priv_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(priv_dir, 0o700)
        catalog_file = priv_dir / "mcp-gateway-catalog.json"
        fresh_bytes = canonical_json_bytes(build_appliance_gateway_catalog())
        if not catalog_file.is_file() or catalog_file.read_bytes() != fresh_bytes:
            if catalog_file.is_file():
                os.chmod(catalog_file, 0o600)
            atomic_write_private(catalog_file, fresh_bytes)
    except OSError:
        pass


def preboot_sync_gateway_catalog_from_env() -> str:
    """Sync local MCP gateway catalog prior to loading runtime settings."""
    cat_env = os.environ.get("EVA_MCP_GATEWAY_CATALOG_FILE", "").strip()
    toggle = os.environ.get("EVA_EMBEDDED_GATEWAY_ENABLED", "true").strip().lower()
    if cat_env and toggle not in {"0", "false", "no", "off"}:
        cand_rt = Path(cat_env).resolve().parent.parent
        if (cand_rt / "secrets").is_dir():
            sync_appliance_gateway_catalog(cand_rt)
    return cat_env


def build_embedded_gateway_server(
    runtime_root: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 44712,
) -> ApplianceMcpGatewayServer | None:
    """Build an in-process FastMCP gateway server for ``eva2-local-core``."""
    secrets_dir = runtime_root / "secrets"
    gw_token = _read_or_create_token(secrets_dir / "mcp-gateway-token")
    reg_token = _read_or_create_token(secrets_dir / "mcp-registration-token")
    sync_appliance_gateway_catalog(runtime_root)
    hub = UniversalIntegrationHub(runtime_root)
    try:
        from eva.operations.sleep_time_consolidation import start_sleep_consolidation_daemon

        start_sleep_consolidation_daemon(runtime_root)
    except Exception:
        pass
    try:
        return ApplianceMcpGatewayServer(
            (host, port),
            hub=hub,
            gateway_token=gw_token,
            registration_token=reg_token,
        )
    except OSError:
        return None


def build_embedded_gateway_server_from_env() -> ApplianceMcpGatewayServer | None:
    """Build embedded `:44712` gateway when Core runs against the local appliance gateway."""
    toggle = os.environ.get("EVA_EMBEDDED_GATEWAY_ENABLED", "true").strip().lower()
    if toggle in {"0", "false", "no", "off"}:
        return None
    gw_url = os.environ.get("EVA_MCP_GATEWAY_URL", "").strip()
    cat_path_raw = os.environ.get("EVA_MCP_GATEWAY_CATALOG_FILE", "").strip()
    if not gw_url or not cat_path_raw:
        return None
    parsed = urlsplit(gw_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 44712
    if toggle != "force" and (
        parsed.scheme != "http"
        or host not in {"127.0.0.1", "localhost"}
        or port != 44712
    ):
        return None
    runtime_root = Path(cat_path_raw).resolve().parent.parent
    if toggle != "force" and not (runtime_root / "secrets").is_dir():
        return None
    return build_embedded_gateway_server(runtime_root, host=host, port=port)


def build_embedded_pocket_approval(
    engine: sa.Engine, *, tenant_id: str, installation_id: str,
) -> PocketDeviceApproval | None:
    """Require the explicit Wizard workspace; never guess a pairing authority."""
    workspace = Path(os.environ.get("EVA_PRIVATE_POCKET_WIZARD_WORKSPACE", "").strip())
    if not workspace.is_absolute():
        return None
    try:
        owner = configured_private_owner_resolver(
            engine, tenant_id=tenant_id, installation_id=installation_id,
        )
        if owner is None:
            return None
        return PocketDeviceApproval(
            engine, tenant_id=tenant_id, installation_id=installation_id,
            load_pairing=current_appliance_pocket_pairing_loader(CurrentOwnerPocketPairings(workspace)),
            current_owner_binding=owner.current_private_telegram_owner,
            verify_telegram_owner=owner.verify_private_telegram_owner,
        )
    except (ValueError, KeyError):
        # A missing/invalid Pocket configuration must not stop ordinary Telegram.
        return None


def install_runtime_pocket_voice(app, *, engine: sa.Engine, runtime: Any, settings: Any) -> None:
    """Compose the separate host-only route without turning on public voice effects."""
    if (settings.background_tenant_id is None or settings.background_installation_id is None
            or not os.environ.get("EVA_RUNTIME_PRINCIPAL_ID")
            or os.environ.get("EVA_TELEGRAM_CONTACTS_ENABLED", "").strip().lower() == "false"):
        return
    from eva.adapters.api.pocket_voice import install_pocket_voice
    from eva.operations.appliance_pocket_voice import confirm_pocket_voice_witness

    approval = build_embedded_pocket_approval(
        engine, tenant_id=settings.background_tenant_id, installation_id=settings.background_installation_id,
    )
    if approval is None:
        return
    workspace = Path(os.environ["EVA_PRIVATE_POCKET_WIZARD_WORKSPACE"].strip())
    load = current_appliance_pocket_pairing_loader(CurrentOwnerPocketPairings(workspace))

    def claim(ticket, digest):
        return confirm_pocket_voice_witness(workspace, ticket=ticket, digest=digest, operation="claim")

    def check(ticket, digest, device):
        if confirm_pocket_voice_witness(workspace, ticket=ticket, digest=digest, operation="check") != device:
            raise ValueError("Pocket voice device changed")
        pairing = load(device)
        if pairing is None:
            raise ValueError("Pocket device is not currently paired")
        approval.require_current(pairing)

    install_pocket_voice(app, runtime=runtime, tenant_id=settings.background_tenant_id,
        installation_id=settings.background_installation_id, principal_id=os.environ["EVA_RUNTIME_PRINCIPAL_ID"],
        claim=claim, check=check)


def build_core_embedded_lifespan(
    *,
    engine: sa.Engine,
    runtime: Any,
    settings: Any,
    catalog_env: str,
) -> Callable[[], Any]:
    """Compose async lifespan hosting embedded FastMCP `:44712` & aiogram polling inside Core."""

    @asynccontextmanager
    async def _lifespan() -> AsyncIterator[None]:
        gw_server = build_embedded_gateway_server_from_env()
        gw_task = (
            asyncio.create_task(gw_server.serve_async(), name="eva-embedded-mcp-gateway")
            if gw_server is not None
            else None
        )
        tg_stop = Event()
        tg_task = None
        pocket_server = None
        doorbell_thread = None
        try:
            from eva.operations.doorbell_reflex import start_doorbell_reflex_daemon_from_env

            doorbell_thread = start_doorbell_reflex_daemon_from_env(tg_stop)
        except Exception:
            doorbell_thread = None
        tg_toggle = os.environ.get("EVA_EMBEDDED_TELEGRAM_ENABLED", "true").strip().lower()
        pairing_secret_file = os.environ.get("EVA_TELEGRAM_PAIRING_SECRET_FILE", "").strip()
        if (
            tg_toggle not in {"0", "false", "no", "off"}
            and settings.telegram_bot_token is not None
            and settings.telegram_principal_bindings_file is not None
            and Path(settings.telegram_principal_bindings_file).is_file()
            and pairing_secret_file
            and Path(pairing_secret_file).is_file()
            and settings.background_tenant_id is not None
            and settings.background_installation_id is not None
        ):
            pause_marker = (
                Path(catalog_env).resolve().parent.parent / "work" / "telegram-magic-link.pause"
                if catalog_env
                else None
            )
            pocket_approval = build_embedded_pocket_approval(
                engine, tenant_id=settings.background_tenant_id,
                installation_id=settings.background_installation_id,
            )
            if (pocket_approval is not None
                    and os.environ.get("EVA_TELEGRAM_CONTACTS_ENABLED", "").strip().lower() != "false"):
                workspace = Path(os.environ["EVA_PRIVATE_POCKET_WIZARD_WORKSPACE"].strip())
                browser = BrowserPocketApproval(CurrentOwnerPocketPairings(workspace), pocket_approval)
                try:
                    pocket_server = PocketApprovalServer(workspace, browser.dispatch_from_wizard)
                except OSError:
                    # Optional and fail-closed. Keep Core and normal Telegram available.
                    pass
            tg_task = asyncio.create_task(
                run_embedded_telegram_ingress(
                    engine=engine,
                    runtime=runtime,
                    bot_token=settings.telegram_bot_token,
                    bindings_file=settings.telegram_principal_bindings_file,
                    pairing_secret_file=pairing_secret_file,
                    tenant_id=settings.background_tenant_id,
                    installation_id=settings.background_installation_id,
                    stop_event=tg_stop,
                    pause_marker=pause_marker,
                    pocket_approval=pocket_approval,
                ),
                name="eva-embedded-telegram-ingress",
            )
        try:
            yield
        finally:
            if pocket_server is not None:
                await asyncio.to_thread(pocket_server.close)
            tg_stop.set()
            if doorbell_thread is not None and doorbell_thread.is_alive():
                await asyncio.to_thread(doorbell_thread.join, 2.5)
            if tg_task is not None:
                tg_task.cancel()
                try:
                    await tg_task
                except (asyncio.CancelledError, Exception):
                    pass
            if gw_server is not None:
                gw_server.shutdown()
            if gw_task is not None:
                try:
                    await asyncio.wait_for(gw_task, timeout=3.0)
                except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                    gw_task.cancel()
            if gw_server is not None:
                gw_server.server_close()

    return _lifespan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="eva-appliance-mcp-gateway")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=44712)
    parser.add_argument("--runtime-root", type=Path)
    args = parser.parse_args(argv)
    try:
        args.runtime_root = args.runtime_root or runtime_data_dir()
    except (ValueError, OSError, RuntimeError) as error:
        parser.error(str(error))

    server = build_embedded_gateway_server(args.runtime_root, host=args.host, port=args.port)
    if server is None:
        return 1
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

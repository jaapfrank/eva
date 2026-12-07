"""CLI entrypoint for Eva's 1-click character, module, and appliance wizard."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import threading

import uvicorn

from eva.adapters.api.appliance_wizard import create_appliance_wizard_app
from eva.data_paths import runtime_data_dir, wizard_workspace
from eva.operations.appliance_pocket_approval_ipc import PocketApprovalClient
from eva.operations.appliance_pocket_voice import PocketVoiceHandoff
from eva.operations.appliance_setup import ApplianceSetupService, _parse_env_file
from eva.operations.ha_headless_pairing import HeadlessHaPairingService as _HeadlessHaPairingService  # noqa: F401
from eva.operations.local_cpu_brain_profile import build_hybrid_nervous_system_status as _build_hybrid_nervous_system_status  # noqa: F401
from eva.operations.personal_briefing_daemon import PersonalBriefingService as _PersonalBriefingService  # noqa: F401
from eva.operations.vault_fill_link import mint_pending_vault_fill_link as _mint_pending_vault_fill_link  # noqa: F401
from eva.operations.vault_password_importer import execute_vault_import as _execute_vault_import  # noqa: F401
from eva.operations.wall_dashboard_boards import WallBoardsRegistry as _WallBoardsRegistry  # noqa: F401
from eva.operations.wyoming_voice_pe import DEFAULT_WYOMING_STT_PORT, WyomingVoicePeServer


def _configured_pocket_browser(workspace: Path, runtime_root: Path) -> PocketApprovalClient | None:
    """Use Core's approval even if Wizard starts first. No database or credentials here."""
    try:
        env = _parse_env_file(runtime_root / "runtime.env")
        opt_in = "EVA_PRIVATE_POCKET_WIZARD_WORKSPACE"
        configured = Path(os.environ.get(opt_in, env.get(opt_in, "")))
        if not configured.is_absolute() or configured.resolve() != workspace.resolve():
            return None
        if (env.get("EVA_EMBEDDED_TELEGRAM_ENABLED", "true").strip().lower() in {"0", "false", "no", "off"}
                or env.get("EVA_TELEGRAM_CONTACTS_ENABLED", "").strip().lower() == "false"):
            return None
        return PocketApprovalClient(workspace)
    except (OSError, RuntimeError, ValueError):
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="eva-appliance-wizard")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--https-port", type=int, default=8766)
    parser.add_argument(
        "--wyoming-port",
        type=int,
        default=int(os.environ.get("EVA_WYOMING_STT_PORT", str(DEFAULT_WYOMING_STT_PORT))),
    )
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--runtime-root", type=Path)
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[3],
    )
    parser.add_argument("--codex-auth-file", type=Path)
    parser.add_argument("--core-url", default="http://127.0.0.1:44710")
    parser.add_argument("--dashboard-url", default="http://127.0.0.1:44711")
    parser.add_argument("--hindsight-url", default=None)
    parser.add_argument("--print-pairing-link", action="store_true")
    args = parser.parse_args(argv)
    try:
        args.runtime_root = args.runtime_root or runtime_data_dir()
        args.workspace = args.workspace or wizard_workspace(args.runtime_root)
    except (ValueError, OSError, RuntimeError) as error:
        parser.error(str(error))

    if not 1024 <= args.port <= 65535:
        parser.error("poort moet tussen 1024 en 65535 liggen")

    hindsight_url = args.hindsight_url or os.environ.get("EVA_HINDSIGHT_URL", "").strip()
    if not hindsight_url:
        env_file = args.runtime_root / "runtime.env"
        if env_file.is_file():
            for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("EVA_HINDSIGHT_URL="):
                    hindsight_url = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
    if not hindsight_url:
        hindsight_url = "http://127.0.0.1:44672"

    service = ApplianceSetupService(
        workspace=args.workspace,
        runtime_root=args.runtime_root,
        repo_root=args.repo_root,
        codex_auth_file=args.codex_auth_file,
        core_base_url=args.core_url,
        dashboard_proxy_url=args.dashboard_url,
        hindsight_url=hindsight_url,
    )
    if args.print_pairing_link:
        link_file = args.workspace / "pairing-link.private.txt"
        if link_file.is_file():
            print(link_file.read_text(encoding="utf-8").strip())
        elif service.initial_pairing_code():
            print(f"http://127.0.0.1:{args.port}/pair#{service.initial_pairing_code()}")
        return 0

    code = service.initial_pairing_code()
    if code:
        print(f"Eva Wizard gestart. Koppel-link: http://127.0.0.1:{args.port}/pair#{code}")
    else:
        print(f"Eva Wizard gestart op http://127.0.0.1:{args.port}/pair")

    if args.wyoming_port and 1024 <= args.wyoming_port <= 65535:
        try:
            wy_srv = WyomingVoicePeServer(service, host=args.host, port=args.wyoming_port)
            bound_wy = wy_srv.start_background()
            service.wyoming_stt_port = bound_wy  # type: ignore[attr-defined]
            print(f"Eva Wyoming Voice PE STT + Stemherkenning actief op tcp://{args.host}:{bound_wy}")
        except Exception as exc:
            print(f"Let op: kon Wyoming STT poort {args.wyoming_port} niet starten: {exc}", file=sys.stderr)

    app = create_appliance_wizard_app(service)
    handoff = None
    if args.https_port and 1024 <= args.https_port <= 65535 and args.https_port != args.port:
        try:
            cert_path, key_path = service.ensure_lan_tls_cert()
            pocket = _configured_pocket_browser(args.workspace, args.runtime_root)
            if pocket is not None:
                try:
                    handoff = PocketVoiceHandoff(
                        args.workspace, pocket.current_voice_device, current_pairing=pocket.current_pairing_device,
                    )
                    service.private_pocket_handoff = handoff
                except OSError:
                    pocket = None
            https_app = create_appliance_wizard_app(service, pocket_approval=pocket)

            def _serve_https() -> None:
                cfg = uvicorn.Config(
                    https_app,
                    host=args.host,
                    port=args.https_port,
                    loop="asyncio",
                    log_level="warning",
                    ssl_certfile=str(cert_path),
                    ssl_keyfile=str(key_path),
                )
                uvicorn.Server(cfg).run()

            threading.Thread(target=_serve_https, name="eva-lan-https", daemon=True).start()
            print(f"Eva Hoofdscherm HTTPS actief op https://0.0.0.0:{args.https_port}/?kiosk=1")
        except Exception as exc:
            print(f"Let op: kon HTTPS poort {args.https_port} niet starten: {exc}", file=sys.stderr)

    try:
        uvicorn.run(app, host=args.host, port=args.port, loop="asyncio", log_level="warning")
    finally:
        if handoff is not None:
            handoff.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

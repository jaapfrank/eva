"""Entrypoints for a clean, locally bound Eva Compose installation (#100)."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
from uuid import UUID, uuid4

import uvicorn

from eva.adapters.api.appliance_wizard import create_appliance_wizard_app
from eva.application.appliance_setup import build_budget_for_tier
from eva.bootstrap.compose_database_role import (
    RUNTIME_LOGIN, provision_compose_database_role, runtime_password, verify_compose_database_role,
)
from eva.operations.appliance_setup import ApplianceSetupError, ApplianceSetupService
from eva.operations.initialize_dashboard_authority import initialize_dashboard_authority
from eva.operations.install_schema import install_schema
from eva.operations.installer_identity_storage import atomic_write_private

_REPO = Path("/opt/eva")
_CORE_DATA = Path("/var/lib/eva")
_WIZARD_DATA = Path("/var/lib/eva-wizard")
_DB_PASSWORD = Path("/run/eva-postgres/password")
_SCHEMA_ADMIN = Path("/run/eva-schema-admin")
_APP_UID = 10001
_POSTGRES_UID = 999


@dataclass(frozen=True)
class Instance:
    tenant_id: str
    installation_id: str
    principal_id: str
    binding_id: str
    release_sha256: str


def _private_directory(path: Path, *, owner: int = _APP_UID) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise ValueError("Invalid Compose data directory")
    os.chown(path, owner, owner)
    path.chmod(0o700)


def _private_file(path: Path, *, owner: int = _APP_UID) -> bytes | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid not in {0, owner}
            or info.st_mode & 0o077 or info.st_size > 32768):
        raise ValueError("Invalid private Compose state file")
    return path.read_bytes()


def _write_once(path: Path, raw: bytes, *, owner: int = _APP_UID) -> None:
    current = _private_file(path, owner=owner)
    if current is None:
        atomic_write_private(path, raw)
    elif not hmac.compare_digest(current, raw):
        raise ValueError("Existing Compose installation data differs")
    if os.getuid() == 0:
        os.chown(path, owner, owner)


def _instance(path: Path) -> Instance:
    raw = _private_file(path)
    if raw is None:
        raise ValueError("Compose instance was not prepared")
    instance = Instance(**json.loads(raw))
    ids = {str(UUID(value)) for value in (instance.tenant_id, instance.installation_id,
                                         instance.principal_id, instance.binding_id)}
    if len(ids) != 4 or re.fullmatch(r"[a-f0-9]{64}", instance.release_sha256) is None:
        raise ValueError("Invalid Compose installation identity")
    return instance


def prepare_layout(core: Path, wizard: Path, pg: Path, admin: Path, release: str) -> None:
    """Create no external authority and never silently rotate an existing token."""
    if re.fullmatch(r"[a-f0-9]{64}", release) is None:
        raise ValueError("Missing Compose build digest")
    for path in (core, wizard, core / "private", core / "private/restore-authority",
                 core / "secrets", core / "work", core / "work/model-providers",
                 wizard / "secrets", admin):
        _private_directory(path)
    _private_directory(pg.parent, owner=_POSTGRES_UID)

    identity_path = core / "private/compose-instance.json"
    dsn_path = core / "secrets/database-dsn"
    token_path = core / "secrets/dashboard-token"
    wizard_token_path = wizard / "secrets/dashboard-token"
    pw = _private_file(pg, owner=_POSTGRES_UID)
    receipt_path = pg.with_name("installation")
    receipt = _private_file(receipt_path, owner=_POSTGRES_UID)
    if receipt is not None:
        if not identity_path.exists():
            raise ValueError("Restore the Compose installation identity before starting")
        if receipt != (_instance(identity_path).installation_id + "\n").encode("ascii"):
            raise ValueError("Compose data volumes belong to different installations")
    if pw is None:
        if _private_file(dsn_path) is not None or identity_path.exists():
            raise ValueError("Restore the Compose database secret before starting")
        pw = secrets.token_hex(32).encode("ascii") + b"\n"
    if re.fullmatch(rb"[a-f0-9]{64}\n", pw) is None:
        raise ValueError("Invalid Compose database secret")
    _write_once(pg, pw, owner=_POSTGRES_UID)
    admin_dsn = b"postgresql://postgres:" + pw.rstrip() + b"@postgres:5432/eva2\n"
    current_dsn = _private_file(dsn_path)
    prepared_dsn = _private_file(admin / "runtime-dsn")
    if current_dsn is not None:
        if hmac.compare_digest(current_dsn, admin_dsn):
            if receipt is None:
                raise ValueError("Cannot verify the old Compose installation; restore its matching volumes")
        elif prepared_dsn is None or not hmac.compare_digest(current_dsn, prepared_dsn):
            raise ValueError("Restore the matching Compose schema-admin volume before starting")
    if prepared_dsn is None:
        prepared_dsn = (f"postgresql://{RUNTIME_LOGIN}:{secrets.token_hex(32)}@postgres:5432/eva2\n"
                        .encode("ascii"))
    runtime_password(prepared_dsn)
    _write_once(admin / "database-dsn", admin_dsn)
    _write_once(admin / "runtime-dsn", prepared_dsn)

    token = _private_file(token_path)
    if token is None:
        if identity_path.exists() or wizard_token_path.exists():
            raise ValueError("Restore the Compose dashboard token before starting")
        token = secrets.token_urlsafe(36).encode("ascii") + b"\n"
    if re.fullmatch(rb"[0-9A-Za-z_-]{48}\n", token) is None:
        raise ValueError("Invalid Compose dashboard token")
    _write_once(token_path, token)
    _write_once(wizard_token_path, token)
    if not identity_path.exists():
        instance = Instance(*(str(uuid4()) for _ in range(4)), release_sha256=release)
        _write_once(identity_path, json.dumps(asdict(instance), sort_keys=True).encode("ascii") + b"\n")
    instance = _instance(identity_path)
    budget = build_budget_for_tier("compact", tenant_id=instance.tenant_id,
                                  installation_id=instance.installation_id, monthly_spend_eur=0.0)
    budget_path = core / "private/runtime-budget.json"
    if _private_file(budget_path) is None:
        _write_once(budget_path, budget.to_bytes())
    _write_once(receipt_path, (instance.installation_id + "\n").encode("ascii"), owner=_POSTGRES_UID)


def _core_environment(data: Path, instance: Instance) -> dict[str, str]:
    return {
        "EVA_DATA_DIR": str(data),
        "EVA_DATABASE_DSN_FILE": str(data / "secrets/database-dsn"),
        "EVA_RUNTIME_TENANT_ID": instance.tenant_id,
        "EVA_RUNTIME_INSTALLATION_ID": instance.installation_id,
        "EVA_RUNTIME_PRINCIPAL_ID": instance.principal_id,
        "EVA_RUNTIME_RESOURCE_BUDGET_FILE": str(data / "private/runtime-budget.json"),
        "EVA_DASHBOARD_PRINCIPAL_BINDING_ID": instance.binding_id,
        "EVA_DASHBOARD_ACCESS_TOKEN_FILE": str(data / "secrets/dashboard-token"),
        "EVA_PORTABLE_RESTORE_AUTHORITY_FILE": str(data / "private/restore-authority/current.json"),
    }


def _unavailable_on_managed_container(*_args, **_kwargs):
    raise ApplianceSetupError("Gebruik Docker Compose op de Eva-host voor installatie, updates en herstart.",
                              status_code=409)


def _no_host_command(args: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args, 127, "", "Host commands are unavailable in the Compose Wizard")


class ComposeWizard(ApplianceSetupService):
    """Reuse the actual appliance UI, not the host's installer or updater."""

    def _runtime_health(self) -> dict:
        status = super()._runtime_health()
        status["installed"] = bool(status["installed"] or status["core_alive"])
        status["managed_by"] = "docker_compose"
        return status

    def apply_installation(self) -> dict:
        return _unavailable_on_managed_container()

    def apply_appliance_update(self, *, force: bool = False) -> dict:
        return _unavailable_on_managed_container()

    def restart_appliance_services(self, *, force: bool = False) -> dict:
        return _unavailable_on_managed_container()

    def check_appliance_update(self) -> dict:
        return {"available": False, "managed_by": "docker_compose",
                "message_nl": "Werk deze installatie bij met Docker Compose op de Eva-host."}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="eva-compose")
    parser.add_argument("command", choices=("prepare", "schema", "core", "wizard"))
    command = parser.parse_args(argv).command
    if command == "prepare":
        prepare_layout(_CORE_DATA, _WIZARD_DATA, _DB_PASSWORD, _SCHEMA_ADMIN,
                       (_REPO / "eva-release.sha256").read_text().strip())
        return 0
    if command == "wizard":
        service = ComposeWizard(
            workspace=_WIZARD_DATA / "wizard", runtime_root=_WIZARD_DATA,
            repo_root=_REPO, core_base_url="http://core:44710", command_runner=_no_host_command,
            hindsight_url=os.environ.get("EVA_HINDSIGHT_URL", "http://127.0.0.1:8888"),
        )
        uvicorn.run(create_appliance_wizard_app(service), host="0.0.0.0", port=8765, log_level="warning")
        return 0
    instance = _instance(_CORE_DATA / "private/compose-instance.json")
    dsn_path = _CORE_DATA / "secrets/database-dsn"
    if command == "schema":
        admin = _private_file(_SCHEMA_ADMIN / "database-dsn")
        dsn = _private_file(_SCHEMA_ADMIN / "runtime-dsn")
        token = _private_file(_CORE_DATA / "secrets/dashboard-token")
        if admin is None or dsn is None or token is None:
            raise ValueError("Missing prepared Compose credentials")
        current = _private_file(dsn_path)
        if current is not None and current not in {admin, dsn}:
            raise ValueError("Compose Core database credential differs; restore the matching volumes")
        admin_dsn = admin.decode("ascii").strip()
        install_schema(admin_dsn, alembic_ini=_REPO / "deploy/alembic.ini")
        initialize_dashboard_authority(
            admin_dsn, **asdict(instance), access_token=token.decode("ascii").strip(),
        )
        provision_compose_database_role(admin_dsn, dsn, installation_id=instance.installation_id)
        # Only publish the new credential after checking the role and login.
        # This also atomically replaces the known legacy administrator DSN.
        if current != dsn:
            atomic_write_private(dsn_path, dsn)
        return 0
    dsn = _private_file(dsn_path)
    if dsn is None:
        raise ValueError("Compose Core is waiting for its restricted database login")
    verify_compose_database_role(dsn, installation_id=instance.installation_id)
    os.environ.update(_core_environment(_CORE_DATA, instance))
    from eva.bootstrap.runtime import create_runtime_app

    uvicorn.run(create_runtime_app(), host="0.0.0.0", port=44710, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

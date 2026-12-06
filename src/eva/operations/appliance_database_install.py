"""One-off database preparation for the host appliance installer."""
from __future__ import annotations

import hashlib
from pathlib import Path
import time
from typing import Mapping

import sqlalchemy as sa
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

from eva.adapters.postgres.connection import sqlalchemy_postgres_dsn
from eva.operations.initialize_dashboard_authority import initialize_dashboard_authority
from eva.operations.install_schema import install_schema


class ApplianceDatabaseInstallError(RuntimeError):
    """A safe message for the local installer, without database details."""


def _wait_for_postgres(dsn: str, *, timeout_s: float = 30) -> None:
    deadline = time.monotonic() + timeout_s
    engine = sa.create_engine(sqlalchemy_postgres_dsn(dsn), poolclass=NullPool,
                              connect_args={"connect_timeout": 2})
    try:
        while True:
            try:
                with engine.connect() as connection:
                    connection.exec_driver_sql("SELECT 1")
                return
            except OperationalError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(1.0, remaining))
    finally:
        engine.dispose()


def install_host_database(dsn: str, *, alembic_ini: Path) -> None:
    """Follow the same checked migration route as a clean Compose install."""
    try:
        _wait_for_postgres(dsn)
        install_schema(dsn, alembic_ini=alembic_ini)
    except Exception as error:
        raise ApplianceDatabaseInstallError(
            "De Eva-database is niet gereed. Eva Core is niet herstart."
        ) from error


def ensure_host_owner(dsn: str, *, ids: Mapping[str, str], access_token: str, owner_label: str) -> bool:
    """Keep the original host owner binding; bootstrap only if it is absent."""
    try:
        engine = sa.create_engine(sqlalchemy_postgres_dsn(dsn), poolclass=NullPool,
                                  connect_args={"connect_timeout": 2})
        try:
            with engine.connect() as connection:
                existing = connection.execute(
                    sa.text(
                        "SELECT 1 FROM eva_core.principal_bindings "
                        "WHERE tenant_id = CAST(:t AS uuid) "
                        "AND principal_binding_id = CAST(:b AS uuid)"
                    ),
                    {"t": ids["tenant_id"], "b": ids["binding_id"]},
                ).first()
        finally:
            engine.dispose()
        if existing is not None:
            return False
        initialize_dashboard_authority(
            dsn, tenant_id=ids["tenant_id"], installation_id=ids["installation_id"],
            principal_id=ids["principal_id"], binding_id=ids["binding_id"],
            release_sha256=hashlib.sha256(b"eva2-appliance-local").hexdigest(),
            access_token=access_token, owner_label=owner_label,
        )
        return True
    except Exception as error:
        raise ApplianceDatabaseInstallError(
            "De Eva-eigenaar kon niet worden gecontroleerd. Eva Core is niet herstart."
        ) from error

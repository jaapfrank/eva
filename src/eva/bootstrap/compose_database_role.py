"""Grant the Compose Core only the existing runtime role, never bootstrap authority."""

from __future__ import annotations

import re
from uuid import UUID

from psycopg import sql
import sqlalchemy as sa
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from eva.adapters.postgres.connection import sqlalchemy_postgres_dsn

RUNTIME_LOGIN = "eva_compose_core"
_RUNTIME_CREDENTIAL = re.compile(rb"postgresql://eva_compose_core:([a-f0-9]{64})@postgres:5432/eva2\n")


def runtime_password(dsn: bytes) -> str:
    matched = _RUNTIME_CREDENTIAL.fullmatch(dsn)
    if matched is None:
        raise ValueError("Core database credential is not the restricted Compose login")
    return matched[1].decode("ascii")


def _role_status(connection: Connection):
    return connection.execute(sa.text("""
        SELECT oid, rolsuper, rolinherit, rolcreaterole, rolcreatedb,
               rolcanlogin, rolreplication, rolbypassrls,
               shobj_description(oid, 'pg_authid') AS description
          FROM pg_catalog.pg_roles WHERE rolname=:name
    """), {"name": RUNTIME_LOGIN}).mappings().one_or_none()


def _verify_role(connection: Connection, scope: str) -> None:
    role = _role_status(connection)
    if (role is None or role["description"] != scope
            or not role["rolcanlogin"] or not role["rolinherit"]
            or any(role[key] for key in ("rolsuper", "rolcreaterole", "rolcreatedb",
                                        "rolreplication", "rolbypassrls"))):
        raise ValueError("Unexpected Compose Core database role or installation binding")
    direct = connection.execute(sa.text("""
        SELECT target.rolname, membership.admin_option, membership.inherit_option, membership.set_option,
               target.rolsuper, target.rolcreaterole, target.rolcreatedb,
               target.rolcanlogin, target.rolreplication, target.rolbypassrls
          FROM pg_catalog.pg_auth_members AS membership
          JOIN pg_catalog.pg_roles AS target ON target.oid=membership.roleid
         WHERE membership.member=:role_oid
    """), {"role_oid": role["oid"]}).all()
    if [tuple(row) for row in direct] != [("eva_runtime", False, True, True, *([False] * 6))]:
        raise ValueError("Unexpected privileges on the Compose Core database role")
    inherited = set(connection.execute(sa.text("""
        WITH RECURSIVE memberships(roleid) AS (
            SELECT roleid FROM pg_catalog.pg_auth_members WHERE member=:role_oid
            UNION
            SELECT edges.roleid FROM pg_catalog.pg_auth_members edges
            JOIN memberships ON memberships.roleid=edges.member
        )
        SELECT rolname FROM pg_catalog.pg_roles JOIN memberships ON oid=roleid
    """), {"role_oid": role["oid"]}).scalars())
    if inherited != {"eva_runtime"}:
        raise ValueError("Unexpected indirect privileges on the Compose Core database role")


def _scope(installation_id: str) -> str:
    return f"eva-compose-core:{UUID(installation_id)}"


def provision_compose_database_role(admin_dsn: str, dsn: bytes, *, installation_id: str) -> None:
    """Schema-only operation. Refuse mismatches instead of adopting or resetting a role."""
    password = runtime_password(dsn)
    scope = _scope(installation_id)
    engine = sa.create_engine(sqlalchemy_postgres_dsn(admin_dsn), hide_parameters=True)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("SELECT pg_advisory_xact_lock(1164409906, 105)")
            if _role_status(connection) is None:
                # The name is fixed, and the password is a sealed hexadecimal token.
                # Quoting remains explicit because utility statements do not bind values.
                connection.exec_driver_sql(sql.SQL(
                    "CREATE ROLE {} LOGIN INHERIT NOSUPERUSER NOCREATEROLE NOCREATEDB "
                    "NOREPLICATION NOBYPASSRLS PASSWORD {}"
                ).format(sql.Identifier(RUNTIME_LOGIN), sql.Literal(password)).as_string())
                connection.exec_driver_sql(sql.SQL("GRANT eva_runtime TO {}").format(
                    sql.Identifier(RUNTIME_LOGIN),
                ).as_string())
                connection.exec_driver_sql(sql.SQL("COMMENT ON ROLE {} IS {}").format(
                    sql.Identifier(RUNTIME_LOGIN), sql.Literal(scope),
                ).as_string())
            _verify_role(connection, scope)
    except SQLAlchemyError:
        # Never put CREATE ROLE password text in an operator log or CI output.
        raise RuntimeError("Could not provision the restricted Compose Core database login") from None
    finally:
        engine.dispose()
    verify_compose_database_role(dsn, installation_id=installation_id)


def verify_compose_database_role(dsn: bytes, *, installation_id: str) -> None:
    runtime_password(dsn)
    engine = sa.create_engine(sqlalchemy_postgres_dsn(dsn.decode("ascii").strip()), hide_parameters=True)
    try:
        with engine.connect() as connection:
            if connection.exec_driver_sql("SELECT session_user").scalar_one() != RUNTIME_LOGIN:
                raise ValueError("Compose Core did not authenticate with its restricted database login")
            _verify_role(connection, _scope(installation_id))
    except SQLAlchemyError:
        raise RuntimeError("Compose Core database login is unavailable; check the schema service") from None
    finally:
        engine.dispose()

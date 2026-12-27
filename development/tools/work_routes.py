"""Count weekly changes of instrument using a single read-only PostgreSQL snapshot."""
import argparse
import json
from datetime import datetime
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from eva.adapters.postgres.operational_timeline import external_timeline_scope

SOURCES = """
SELECT DISTINCT spec_payload->'source'->>'tenant_id', spec_payload->'source'->>'installation_id'
FROM eva_core.delegated_work_runs
WHERE spec_payload->>'contract'='DelegatedDigitalWork/v4'
  AND created_at >= current_setting('eva.audit_start')::timestamptz
  AND completed_at < current_setting('eva.audit_start')::timestamptz + interval '168 hours'
"""


def audit(database: Engine, start: datetime):
    if start.utcoffset() is None:
        raise ValueError("An explicit time zone is required")
    query = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8")
    with database.begin() as conn:
        conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
        conn.exec_driver_sql("SELECT set_config('eva.audit_start', %s, true)", (start.isoformat(),))
        scopes = []
        for tenant, installation in conn.exec_driver_sql(SOURCES):
            if not tenant or not installation or not tenant.strip() or not installation.strip():
                continue
            scope = external_timeline_scope(tenant, installation, "missing scope")
            scopes.append(dict(tenant=tenant, installation=installation,
                               chat_tenant=str(scope.tenant_id), chat_installation=str(scope.installation_id)))
        return conn.exec_driver_sql(query, (json.dumps(scopes),)).one()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("start", type=datetime.fromisoformat)
    args = parser.parse_args()
    if args.start.utcoffset() is None:
        parser.error("Provide a time zone")
    database = create_engine("postgresql+psycopg://", hide_parameters=True)
    try:
        print(json.dumps(audit(database, args.start)._asdict()))
    except SQLAlchemyError:
        raise SystemExit("Audit failed. Check PostgreSQL read access and schema.") from None
    finally:
        database.dispose()


if __name__ == "__main__":
    main()

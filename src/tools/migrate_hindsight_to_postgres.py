"""Idempotent zero-loss migration from Hindsight (Docker) into Eva's PostgreSQL bank store.

Usage:
    python src/tools/migrate_hindsight_to_postgres.py \
        --hindsight-url http://127.0.0.1:44672 \
        --database-url "$EVA_DATABASE_URL" \
        --backup-dir /var/lib/eva2-local/backups
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import urllib.request

import sqlalchemy as sa

from eva.adapters.postgres.memory_bank_store import PostgresMemoryBankStore


def _get_json(url: str, *, timeout: float = 15.0) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_all_memories(base_url: str, bank_id: str) -> list[dict]:
    items: list[dict] = []
    offset = 0
    limit = 200
    while True:
        page = _get_json(
            f"{base_url}/v1/default/banks/{bank_id}/memories/list?limit={limit}&offset={offset}"
        )
        batch = page.get("items") or []
        if not batch:
            break
        items.extend(batch)
        total = int(page.get("total") or len(items))
        offset += len(batch)
        if offset >= total:
            break
    return items


def _fetch_mental_models(base_url: str, bank_id: str) -> list[dict]:
    try:
        data = _get_json(f"{base_url}/v1/default/banks/{bank_id}/mental-models")
        items = data.get("items")
        return items if isinstance(items, list) else []
    except Exception:
        return []


def migrate(
    *,
    hindsight_url: str,
    database_url: str,
    backup_dir: Path,
) -> dict[str, object]:
    base = hindsight_url.rstrip("/")
    banks_resp = _get_json(f"{base}/v1/default/banks?limit=200")
    banks = banks_resp.get("banks") or []

    export_payload: dict[str, object] = {
        "exported_at": datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z"),
        "source_url": base,
        "banks": [],
    }

    engine = sa.create_engine(database_url, future=True)
    store = PostgresMemoryBankStore(engine)
    summary: dict[str, dict[str, int]] = {}

    for bank in banks:
        bank_id = str(bank.get("bank_id") or "")
        if not bank_id:
            continue
        memories = _fetch_all_memories(base, bank_id)
        mental_models = _fetch_mental_models(base, bank_id)
        export_payload["banks"].append(  # type: ignore[union-attr]
            {"bank": bank, "memories": memories, "mental_models": mental_models}
        )

        store.dispatch_request(
            "PUT",
            f"/v1/default/banks/{bank_id}",
            {"name": bank.get("name") or bank_id, "mission": bank.get("mission") or ""},
        )
        retain_items = [
            {
                "id": m.get("id"),
                "content": m.get("text") or "",
                "context": m.get("context"),
                "document_id": m.get("document_id"),
                "fact_type": m.get("fact_type") or "world",
                "tags": m.get("tags") or [],
                "metadata": m.get("metadata") or {},
                "entities": m.get("entities") or [],
                "timestamp": m.get("mentioned_at") or m.get("date"),
                "occurred_start": m.get("occurred_start"),
                "occurred_end": m.get("occurred_end"),
            }
            for m in memories
            if (m.get("state") or "valid") in {"active", "valid"} and str(m.get("text") or "").strip()
        ]
        # Import per-item idempotently without wiping sibling facts that share a document_id
        for item in retain_items:
            store.dispatch_request(
                "POST",
                f"/v1/default/banks/{bank_id}/memories",
                {"items": [{**item, "document_id": None if item["document_id"] is None else f"{item['document_id']}::{item['id']}"}], "async": False},
            )
            # Restore original document_id in place so document queries match Hindsight exactly
            if item["document_id"] is not None:
                with engine.begin() as conn:
                    conn.execute(
                        sa.text(
                            f"UPDATE {store._tbl('facts')} SET document_id = :d "
                            "WHERE bank_id = :b AND fact_id = :fid"
                        ),
                        {"d": item["document_id"], "b": bank_id, "fid": item["id"]},
                    )
        for mm in mental_models:
            store.dispatch_request(
                "POST",
                f"/v1/default/banks/{bank_id}/mental-models",
                {
                    "id": mm.get("id"),
                    "name": mm.get("name") or "",
                    "source_query": mm.get("source_query") or "",
                    "content": mm.get("content") or "",
                    "tags": mm.get("tags") or [],
                    "trigger": mm.get("trigger") or {},
                    "max_tokens": mm.get("max_tokens") or 320,
                },
            )
        _, listed = store.dispatch_request("GET", f"/v1/default/banks/{bank_id}/memories/list?limit=1")
        summary[bank_id] = {
            "source_active": len(retain_items),
            "postgres_total": int(listed.get("total") or 0),
            "mental_models": len(mental_models),
        }

    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = backup_dir / f"hindsight-export-{ts}.json"
    backup_path.write_text(json.dumps(export_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(backup_path, 0o600)
    except OSError:
        pass

    return {"backup_path": str(backup_path), "banks": summary}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Migrate Hindsight facts to Eva Postgres bank store")
    parser.add_argument("--hindsight-url", default="http://127.0.0.1:44672")
    parser.add_argument("--database-url", default=os.environ.get("EVA_DATABASE_URL", ""))
    parser.add_argument("--backup-dir", type=Path, default=Path("/var/lib/eva2-local/backups"))
    args = parser.parse_args(argv)
    if not args.database_url:
        print("ERROR: --database-url or EVA_DATABASE_URL is required", file=sys.stderr)
        return 2
    result = migrate(
        hindsight_url=args.hindsight_url,
        database_url=args.database_url,
        backup_dir=args.backup_dir,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    for bank_id, counts in result["banks"].items():  # type: ignore[union-attr]
        if counts["source_active"] != counts["postgres_total"]:
            print(f"ERROR: count mismatch on {bank_id}: {counts}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

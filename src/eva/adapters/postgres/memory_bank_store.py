"""Native PostgreSQL memory bank store replacing the 1.3 GB Hindsight container.

Provides Dutch full-text search (``to_tsvector('dutch', text)``) plus ``pg_trgm``
trigram similarity directly inside Eva's existing PostgreSQL database, behind the
exact ``/v1/default/banks/...`` contract expected by ``HindsightMemoryEngine`` and
auxiliary tools (MCP gateway, wizard, cockpit, cortex).
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import NAMESPACE_URL, uuid4, uuid5

import sqlalchemy as sa
from sqlalchemy.engine import Engine


def is_postgres_memory_url(url: str) -> bool:
    """Return True when EVA_HINDSIGHT_URL points at Eva's built-in Postgres store."""
    raw = (url or "").strip().lower()
    if raw.startswith(("postgres", "local-postgres")):
        return True
    parsed = urlsplit(raw)
    return parsed.hostname in {"127.0.0.1", "localhost"} and parsed.port == 44710


def _utc_now_iso() -> str:
    return datetime.now(tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _json_loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str) or not raw:
        return default
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return default
    return parsed if isinstance(parsed, type(default)) else default


def _python_rank(text: str, query: str) -> float:
    q_tok = set(re.findall(r"[0-9a-zA-ZÀ-ÿ]{2,}", query.casefold()))
    t_tok = set(re.findall(r"[0-9a-zA-ZÀ-ÿ]{2,}", text.casefold()))
    lex = (len(q_tok & t_tok) / max(1, len(q_tok))) if q_tok else 0.0
    qn = f"  {re.sub(r'\\s+', ' ', query.casefold()).strip()}  "
    tn = f"  {re.sub(r'\\s+', ' ', text.casefold()).strip()}  "
    q_tri = {qn[i : i + 3] for i in range(max(0, len(qn) - 2))}
    t_tri = {tn[i : i + 3] for i in range(max(0, len(tn) - 2))}
    tri = (len(q_tri & t_tri) / max(1, len(q_tri | t_tri))) if (q_tri and t_tri) else 0.0
    return 0.65 * lex + 0.35 * tri


class PostgresMemoryBankStore:
    """Compact SQLAlchemy-backed bank/fact/mental-model store (Postgres + SQLite tests)."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._is_pg = engine.dialect.name == "postgresql"
        self._prefix = "eva_bank_memory." if self._is_pg else "eva_bank_memory_"
        self._ensure_schema()

    def _tbl(self, name: str) -> str:
        return f"{self._prefix}{name}"

    def _ensure_schema(self) -> None:
        stmts: list[str] = []
        if self._is_pg:
            stmts += [
                "CREATE EXTENSION IF NOT EXISTS pg_trgm",
                "CREATE SCHEMA IF NOT EXISTS eva_bank_memory",
            ]
        stmts += [
            f"CREATE TABLE IF NOT EXISTS {self._tbl('banks')} ("
            "bank_id TEXT PRIMARY KEY, name TEXT NOT NULL, mission TEXT NOT NULL DEFAULT '', "
            "config_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            f"CREATE TABLE IF NOT EXISTS {self._tbl('facts')} ("
            "fact_id TEXT PRIMARY KEY, bank_id TEXT NOT NULL, document_id TEXT, content_hash TEXT, "
            "text TEXT NOT NULL, context TEXT, fact_type TEXT NOT NULL DEFAULT 'world', "
            "tags_json TEXT NOT NULL DEFAULT '[]', metadata_json TEXT NOT NULL DEFAULT '{}', "
            "entities_json TEXT NOT NULL DEFAULT '[]', mentioned_at TEXT, occurred_start TEXT, "
            "occurred_end TEXT, state TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            f"CREATE INDEX IF NOT EXISTS idx_eva_bm_facts_bank ON {self._tbl('facts')} (bank_id, updated_at DESC)",
            f"CREATE INDEX IF NOT EXISTS idx_eva_bm_facts_doc ON {self._tbl('facts')} (bank_id, document_id)",
            f"CREATE TABLE IF NOT EXISTS {self._tbl('mental_models')} ("
            "bank_id TEXT NOT NULL, mental_model_id TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', "
            "source_query TEXT NOT NULL DEFAULT '', content TEXT NOT NULL DEFAULT '', "
            "tags_json TEXT NOT NULL DEFAULT '[]', trigger_json TEXT NOT NULL DEFAULT '{}', "
            "max_tokens INTEGER NOT NULL DEFAULT 320, updated_at TEXT NOT NULL, "
            "PRIMARY KEY (bank_id, mental_model_id))",
            f"CREATE TABLE IF NOT EXISTS {self._tbl('operations')} ("
            "bank_id TEXT NOT NULL, operation_id TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'completed', "
            "result_metadata_json TEXT NOT NULL DEFAULT '{}', child_operations_json TEXT NOT NULL DEFAULT '[]', "
            "updated_at TEXT NOT NULL, PRIMARY KEY (bank_id, operation_id))",
        ]
        if self._is_pg:
            stmts += [
                f"CREATE INDEX IF NOT EXISTS idx_eva_bm_facts_fts ON {self._tbl('facts')} USING GIN (to_tsvector('dutch', text))",
                f"CREATE INDEX IF NOT EXISTS idx_eva_bm_facts_trgm ON {self._tbl('facts')} USING GIN (text gin_trgm_ops)",
            ]
        with self._engine.begin() as conn:
            for stmt in stmts:
                conn.execute(sa.text(stmt))

    def dispatch_request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> tuple[int, dict[str, Any]]:
        verb = method.upper()
        parsed = urlsplit(path)
        clean_path = parsed.path.rstrip("/") or "/"
        qs = parse_qs(parsed.query)
        payload = body if isinstance(body, dict) else {}

        if clean_path == "/health" and verb == "GET":
            return 200, {"status": "healthy", "database": "connected", "backend": "postgres"}
        if clean_path == "/v1/default/banks" and verb == "GET":
            return 200, self._list_banks()

        m = re.fullmatch(r"/v1/default/banks/([^/]+)(/.*)?", clean_path)
        if not m:
            return 404, {"detail": f"Unknown memory endpoint: {clean_path}"}
        bank_id, tail = unquote(m.group(1)), m.group(2) or ""

        if tail == "":
            if verb == "PUT":
                return 200, self._upsert_bank(bank_id, payload)
            if verb == "GET":
                bank = self._get_bank(bank_id)
                return (200, bank) if bank else (404, {"detail": "bank not found"})
        if tail == "/config":
            return (200, self._get_config(bank_id)) if verb == "GET" else (200, self._patch_config(bank_id, payload))
        if tail == "/memories" and verb == "POST":
            return 200, self._retain_memories(bank_id, payload)
        if tail == "/memories/list" and verb == "GET":
            lim = min(1000, max(1, int((qs.get("limit") or ["100"])[0])))
            off = max(0, int((qs.get("offset") or ["0"])[0]))
            return 200, self._list_memories(bank_id, limit=lim, offset=off)
        if tail == "/memories/recall" and verb == "POST":
            return 200, self._recall_memories(bank_id, payload)

        if doc_m := re.fullmatch(r"/documents/(.+)", tail):
            doc_id = unquote(doc_m.group(1))
            if verb == "GET":
                doc = self._get_document(bank_id, doc_id)
                return (200, doc) if doc else (404, {"detail": "document not found"})
            if verb == "DELETE":
                return 200, self._delete_document(bank_id, doc_id)

        if (mem_m := re.fullmatch(r"/memories/([^/]+)", tail)) and verb == "DELETE":
            return 200, self._delete_fact(bank_id, unquote(mem_m.group(1)))

        if tail == "/mental-models":
            return (200, self._list_mental_models(bank_id)) if verb == "GET" else (200, self._create_mental_model(bank_id, payload))
        if mm_m := re.fullmatch(r"/mental-models/([^/]+)(/refresh)?", tail):
            mm_id = unquote(mm_m.group(1))
            if mm_m.group(2) == "/refresh" and verb == "POST":
                return 200, self._refresh_mental_model(bank_id, mm_id)
            if verb == "GET":
                mm = self._get_mental_model(bank_id, mm_id)
                return (200, mm) if mm else (404, {"detail": "mental model not found"})
            if verb == "PATCH":
                return 200, self._patch_mental_model(bank_id, mm_id, payload)
            if verb == "DELETE":
                return 200, self._delete_mental_model(bank_id, mm_id)

        if (op_m := re.fullmatch(r"/operations/([^/]+)(/retry)?", tail)) and verb in {"GET", "POST"}:
            op = self._get_operation(bank_id, unquote(op_m.group(1)))
            return (200, op) if op else (404, {"detail": "operation not found"})

        return 404, {"detail": f"Unsupported memory route: {verb} {clean_path}"}

    def _upsert_bank(self, bank_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        now = _utc_now_iso()
        mission = str(payload.get("reflect_mission") or payload.get("mission") or "")
        name = str(payload.get("name") or bank_id)
        with self._engine.begin() as conn:
            existing = conn.execute(
                sa.text(f"SELECT config_json, created_at FROM {self._tbl('banks')} WHERE bank_id = :b"),
                {"b": bank_id},
            ).fetchone()
            cfg = _json_loads(existing[0], {}) if existing else {}
            cfg.update({k: v for k, v in payload.items() if k not in {"name", "mission", "reflect_mission"}})
            if existing:
                conn.execute(
                    sa.text(f"UPDATE {self._tbl('banks')} SET name=:n, mission=:m, config_json=:c, updated_at=:u WHERE bank_id=:b"),
                    {"b": bank_id, "n": name, "m": mission, "c": _json_dumps(cfg), "u": now},
                )
            else:
                conn.execute(
                    sa.text(f"INSERT INTO {self._tbl('banks')} (bank_id, name, mission, config_json, created_at, updated_at) VALUES (:b, :n, :m, :c, :cr, :u)"),
                    {"b": bank_id, "n": name, "m": mission, "c": _json_dumps(cfg), "cr": now, "u": now},
                )
        return {"bank_id": bank_id, "name": name, "mission": mission, "updated_at": now}

    def _get_bank(self, bank_id: str) -> dict[str, Any] | None:
        with self._engine.begin() as conn:
            r = conn.execute(
                sa.text(
                    f"SELECT b.bank_id, b.name, b.mission, b.created_at, b.updated_at, "
                    f"(SELECT COUNT(*) FROM {self._tbl('facts')} f WHERE f.bank_id = b.bank_id AND f.state = 'active') "
                    f"FROM {self._tbl('banks')} b WHERE b.bank_id = :b"
                ),
                {"b": bank_id},
            ).fetchone()
        return None if not r else {"bank_id": r[0], "name": r[1], "mission": r[2], "created_at": r[3], "updated_at": r[4], "fact_count": int(r[5])}

    def _list_banks(self) -> dict[str, Any]:
        with self._engine.begin() as conn:
            rows = conn.execute(
                sa.text(
                    f"SELECT b.bank_id, b.name, b.mission, b.created_at, b.updated_at, "
                    f"(SELECT COUNT(*) FROM {self._tbl('facts')} f WHERE f.bank_id = b.bank_id AND f.state = 'active') "
                    f"FROM {self._tbl('banks')} b ORDER BY b.created_at ASC"
                )
            ).fetchall()
        banks = [{"bank_id": r[0], "name": r[1], "mission": r[2], "created_at": r[3], "updated_at": r[4], "fact_count": int(r[5])} for r in rows]
        return {"banks": banks, "total": len(banks)}

    def _get_config(self, bank_id: str) -> dict[str, Any]:
        with self._engine.begin() as conn:
            r = conn.execute(sa.text(f"SELECT config_json FROM {self._tbl('banks')} WHERE bank_id = :b"), {"b": bank_id}).fetchone()
        return {"config": _json_loads(r[0], {}) if r else {}}

    def _patch_config(self, bank_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        raw_updates = payload.get("updates")
        updates: dict[str, Any] = raw_updates if isinstance(raw_updates, dict) else payload
        self._upsert_bank(bank_id, {})
        now = _utc_now_iso()
        with self._engine.begin() as conn:
            r = conn.execute(sa.text(f"SELECT config_json FROM {self._tbl('banks')} WHERE bank_id = :b"), {"b": bank_id}).fetchone()
            cfg: dict[str, Any] = _json_loads(r[0], {}) if r else {}
            cfg.update(updates)
            conn.execute(sa.text(f"UPDATE {self._tbl('banks')} SET config_json=:c, updated_at=:u WHERE bank_id=:b"), {"b": bank_id, "c": _json_dumps(cfg), "u": now})
        return {"config": cfg}

    def _record_operation(self, conn: Any, bank_id: str, op_id: str, meta: dict[str, Any], children: list[dict[str, Any]], now: str) -> None:
        conn.execute(sa.text(f"DELETE FROM {self._tbl('operations')} WHERE bank_id = :b AND operation_id = :o"), {"b": bank_id, "o": op_id})
        conn.execute(
            sa.text(f"INSERT INTO {self._tbl('operations')} (bank_id, operation_id, status, result_metadata_json, child_operations_json, updated_at) VALUES (:b, :o, 'completed', :rm, :ch, :u)"),
            {"b": bank_id, "o": op_id, "rm": _json_dumps(meta), "ch": _json_dumps(children), "u": now},
        )

    def _retain_memories(self, bank_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        raw_items = payload.get("items")
        items: list[Any] = raw_items if isinstance(raw_items, list) else []
        self._upsert_bank(bank_id, {})
        now = _utc_now_iso()
        op_id = str(payload.get("operation_id") or uuid4())
        inserted, cleared_docs = 0, set()
        with self._engine.begin() as conn:
            for idx, item in enumerate(items):
                if not isinstance(item, dict):
                    continue
                content = str(item.get("content") or item.get("text") or "").strip()
                if not content:
                    continue
                doc_id = str(item.get("document_id") or "").strip() or None
                fact_id = str(item.get("id") or (uuid5(NAMESPACE_URL, f"eva-pg-fact:{bank_id}:{doc_id}:{idx}") if doc_id else uuid4()))
                raw_itags = item.get("tags")
                tags = [str(t) for t in raw_itags if isinstance(t, str)] if isinstance(raw_itags, list) else []
                metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
                entities = item.get("entities") if isinstance(item.get("entities"), list) else []
                ts = str(item.get("timestamp") or item.get("mentioned_at") or now)
                fact_type = str(item.get("fact_type") or item.get("type") or "world")
                if fact_type not in {"world", "experience", "observation"}:
                    fact_type = "world"
                if doc_id and doc_id not in cleared_docs:
                    conn.execute(sa.text(f"DELETE FROM {self._tbl('facts')} WHERE bank_id = :b AND document_id = :d"), {"b": bank_id, "d": doc_id})
                    cleared_docs.add(doc_id)
                conn.execute(sa.text(f"DELETE FROM {self._tbl('facts')} WHERE fact_id = :fid"), {"fid": fact_id})
                conn.execute(
                    sa.text(
                        f"INSERT INTO {self._tbl('facts')} (fact_id, bank_id, document_id, content_hash, text, context, "
                        "fact_type, tags_json, metadata_json, entities_json, mentioned_at, occurred_start, occurred_end, state, created_at, updated_at) "
                        "VALUES (:fid, :b, :doc, :ch, :txt, :ctx, :ft, :tags, :meta, :ent, :m_at, :o_s, :o_e, 'active', :cr, :u)"
                    ),
                    {
                        "fid": fact_id, "b": bank_id, "doc": doc_id,
                        "ch": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                        "txt": content, "ctx": item.get("context"), "ft": fact_type,
                        "tags": _json_dumps(tags), "meta": _json_dumps(metadata), "ent": _json_dumps(entities),
                        "m_at": ts, "o_s": item.get("occurred_start") or ts, "o_e": item.get("occurred_end"),
                        "cr": now, "u": now,
                    },
                )
                inserted += 1
            child_id = str(uuid5(NAMESPACE_URL, f"eva-pg-child:{op_id}"))
            self._record_operation(
                conn, bank_id, op_id,
                {"unit_ids_count": inserted, "extraction_errors_count": 0, "is_parent": True, "num_sub_batches": 1},
                [{"operation_id": child_id, "status": "completed"}],
                now,
            )
        return {"success": True, "items_count": len(items), "async": bool(payload.get("async", False)), "operation_id": op_id}

    @staticmethod
    def _row_to_fact(r: Any, *, score: float | None = None) -> dict[str, Any]:
        item: dict[str, Any] = {
            "id": r[0], "text": r[1], "context": r[2], "type": r[3], "fact_type": r[3],
            "document_id": r[4], "tags": _json_loads(r[5], []), "metadata": _json_loads(r[6], {}),
            "entities": _json_loads(r[7], []), "mentioned_at": r[8], "occurred_start": r[9],
            "occurred_end": r[10], "state": r[11], "updated_at": r[12],
        }
        if score is not None:
            item["score"] = round(float(score), 4)
        return item

    def _list_memories(self, bank_id: str, *, limit: int, offset: int) -> dict[str, Any]:
        with self._engine.begin() as conn:
            total = int(conn.execute(sa.text(f"SELECT COUNT(*) FROM {self._tbl('facts')} WHERE bank_id = :b AND state = 'active'"), {"b": bank_id}).scalar() or 0)
            rows = conn.execute(
                sa.text(
                    f"SELECT fact_id, text, context, fact_type, document_id, tags_json, metadata_json, "
                    f"entities_json, mentioned_at, occurred_start, occurred_end, state, updated_at "
                    f"FROM {self._tbl('facts')} WHERE bank_id = :b AND state = 'active' ORDER BY updated_at DESC LIMIT :lim OFFSET :off"
                ),
                {"b": bank_id, "lim": limit, "off": offset},
            ).fetchall()
        return {"items": [self._row_to_fact(r) for r in rows], "total": total}

    def _recall_memories(self, bank_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        query = str(payload.get("query") or "").strip()
        raw_tags = payload.get("tags")
        req_tags = [str(t) for t in raw_tags if isinstance(t, str)] if isinstance(raw_tags, list) else []
        tags_match = str(payload.get("tags_match") or "all_strict")
        raw_types = payload.get("types")
        type_list = raw_types if isinstance(raw_types, list) else ["world", "experience", "observation"]
        req_types = {str(t) for t in type_list if isinstance(t, str)}
        char_budget = max(800, int(payload.get("max_tokens") or 2048) * 4)
        with self._engine.begin() as conn:
            if self._is_pg and query:
                rows = conn.execute(
                    sa.text(
                        f"SELECT fact_id, text, context, fact_type, document_id, tags_json, metadata_json, "
                        f"entities_json, mentioned_at, occurred_start, occurred_end, state, updated_at, "
                        f"(0.60 * ts_rank_cd(to_tsvector('dutch', text), websearch_to_tsquery('dutch', :q)) "
                        f"+ 0.40 * similarity(text, :q)) AS score "
                        f"FROM {self._tbl('facts')} WHERE bank_id = :b AND state = 'active' "
                        f"ORDER BY score DESC, updated_at DESC LIMIT 200"
                    ),
                    {"b": bank_id, "q": query},
                ).fetchall()
                scored = [(r, float(r[13] or 0.0)) for r in rows]
            else:
                rows = conn.execute(
                    sa.text(
                        f"SELECT fact_id, text, context, fact_type, document_id, tags_json, metadata_json, "
                        f"entities_json, mentioned_at, occurred_start, occurred_end, state, updated_at "
                        f"FROM {self._tbl('facts')} WHERE bank_id = :b AND state = 'active' ORDER BY updated_at DESC LIMIT 400"
                    ),
                    {"b": bank_id},
                ).fetchall()
                scored = sorted(
                    [(r, _python_rank(str(r[1]), query) if query else 0.5) for r in rows],
                    key=lambda pair: (pair[1], str(pair[0][12] or "")),
                    reverse=True,
                )
        results: list[dict[str, Any]] = []
        used_chars, rset = 0, set(req_tags)
        for row, score in scored:
            if req_types and str(row[3]) not in req_types:
                continue
            fset = set(_json_loads(row[5], []))
            if rset and ((not rset.issubset(fset)) if tags_match in {"all", "all_strict"} else not (fset & rset)):
                continue
            fact = self._row_to_fact(row, score=max(score, 0.12))
            if results and used_chars + len(str(fact["text"])) > char_budget:
                break
            results.append(fact)
            used_chars += len(str(fact["text"]))
            if len(results) >= 40:
                break
        return {"results": results, "source_facts": {}}

    def _get_document(self, bank_id: str, doc_id: str) -> dict[str, Any] | None:
        with self._engine.begin() as conn:
            rows = conn.execute(
                sa.text(f"SELECT content_hash, tags_json, metadata_json FROM {self._tbl('facts')} WHERE bank_id = :b AND document_id = :d AND state = 'active'"),
                {"b": bank_id, "d": doc_id},
            ).fetchall()
        if not rows:
            return None
        return {
            "id": doc_id, "bank_id": bank_id, "content_hash": rows[0][0],
            "tags": _json_loads(rows[0][1], []), "document_metadata": _json_loads(rows[0][2], {}),
            "original_text": None, "memory_unit_count": len(rows),
        }

    def _delete_document(self, bank_id: str, doc_id: str) -> dict[str, Any]:
        with self._engine.begin() as conn:
            res = conn.execute(sa.text(f"DELETE FROM {self._tbl('facts')} WHERE bank_id = :b AND document_id = :d"), {"b": bank_id, "d": doc_id})
        return {"success": True, "deleted": int(res.rowcount or 0)}

    def _delete_fact(self, bank_id: str, fact_id: str) -> dict[str, Any]:
        with self._engine.begin() as conn:
            res = conn.execute(sa.text(f"DELETE FROM {self._tbl('facts')} WHERE bank_id = :b AND fact_id = :f"), {"b": bank_id, "f": fact_id})
        return {"success": True, "deleted": int(res.rowcount or 0)}

    @staticmethod
    def _row_to_mm(r: Any) -> dict[str, Any]:
        return {
            "id": r[0], "name": r[1], "source_query": r[2], "content": r[3],
            "tags": _json_loads(r[4], []), "trigger": _json_loads(r[5], {}), "max_tokens": int(r[6]), "updated_at": r[7],
        }

    def _save_mm(self, conn: Any, bank_id: str, mm: dict[str, Any], now: str) -> None:
        conn.execute(sa.text(f"DELETE FROM {self._tbl('mental_models')} WHERE bank_id = :b AND mental_model_id = :m"), {"b": bank_id, "m": mm["id"]})
        conn.execute(
            sa.text(f"INSERT INTO {self._tbl('mental_models')} (bank_id, mental_model_id, name, source_query, content, tags_json, trigger_json, max_tokens, updated_at) VALUES (:b, :m, :n, :sq, :c, :tg, :tr, :mt, :u)"),
            {"b": bank_id, "m": mm["id"], "n": str(mm["name"]), "sq": str(mm["source_query"]), "c": str(mm["content"]), "tg": _json_dumps(mm["tags"]), "tr": _json_dumps(mm["trigger"]), "mt": int(mm["max_tokens"]), "u": now},
        )

    def _list_mental_models(self, bank_id: str) -> dict[str, Any]:
        with self._engine.begin() as conn:
            rows = conn.execute(sa.text(f"SELECT mental_model_id, name, source_query, content, tags_json, trigger_json, max_tokens, updated_at FROM {self._tbl('mental_models')} WHERE bank_id = :b ORDER BY updated_at DESC"), {"b": bank_id}).fetchall()
        items = [self._row_to_mm(r) for r in rows]
        return {"items": items, "total": len(items)}

    def _get_mental_model(self, bank_id: str, mm_id: str) -> dict[str, Any] | None:
        with self._engine.begin() as conn:
            r = conn.execute(sa.text(f"SELECT mental_model_id, name, source_query, content, tags_json, trigger_json, max_tokens, updated_at FROM {self._tbl('mental_models')} WHERE bank_id = :b AND mental_model_id = :m"), {"b": bank_id, "m": mm_id}).fetchone()
        return self._row_to_mm(r) if r else None

    def _create_mental_model(self, bank_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        now, mm_id, op_id = _utc_now_iso(), str(payload.get("id") or uuid4()), str(uuid4())
        mm = {"id": mm_id, "name": payload.get("name") or "", "source_query": payload.get("source_query") or "", "content": payload.get("content") or "", "tags": payload.get("tags") or [], "trigger": payload.get("trigger") or {}, "max_tokens": payload.get("max_tokens") or 320}
        with self._engine.begin() as conn:
            self._save_mm(conn, bank_id, mm, now)
            self._record_operation(conn, bank_id, op_id, {}, [], now)
        return {"id": mm_id, "operation_id": op_id}

    def _patch_mental_model(self, bank_id: str, mm_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        existing = self._get_mental_model(bank_id, mm_id) or {"id": mm_id, "name": "", "source_query": "", "content": "", "tags": [], "trigger": {}, "max_tokens": 320}
        now = _utc_now_iso()
        updated = {**existing, **{k: v for k, v in payload.items() if k in existing}, "updated_at": now}
        with self._engine.begin() as conn:
            self._save_mm(conn, bank_id, updated, now)
        return updated

    def _refresh_mental_model(self, bank_id: str, mm_id: str) -> dict[str, Any]:
        now, op_id = _utc_now_iso(), str(uuid4())
        with self._engine.begin() as conn:
            self._record_operation(conn, bank_id, op_id, {}, [], now)
        return {"id": mm_id, "operation_id": op_id, "status": "completed"}

    def _delete_mental_model(self, bank_id: str, mm_id: str) -> dict[str, Any]:
        with self._engine.begin() as conn:
            conn.execute(sa.text(f"DELETE FROM {self._tbl('mental_models')} WHERE bank_id = :b AND mental_model_id = :m"), {"b": bank_id, "m": mm_id})
        return {"success": True}

    def _get_operation(self, bank_id: str, op_id: str) -> dict[str, Any] | None:
        with self._engine.begin() as conn:
            r = conn.execute(sa.text(f"SELECT status, result_metadata_json, child_operations_json FROM {self._tbl('operations')} WHERE bank_id = :b AND operation_id = :o"), {"b": bank_id, "o": op_id}).fetchone()
        return None if not r else {"operation_id": op_id, "status": r[0], "result_metadata": _json_loads(r[1], {}), "child_operations": _json_loads(r[2], [])}


def install_memory_bank_routes(app: Any, store: PostgresMemoryBankStore) -> None:
    """Mount Hindsight-compatible HTTP routes on Eva Core (zero extra process/RAM)."""
    from fastapi import Request
    from fastapi.responses import JSONResponse

    async def _memory_health() -> Any:
        status, data = store.dispatch_request("GET", "/health")
        return JSONResponse(status_code=status, content=data)

    async def _memory_bank_dispatch(subpath: str, request: Any) -> Any:
        body: dict[str, Any] | None = None
        if request.method in {"POST", "PUT", "PATCH"}:
            raw = await request.body()
            if raw:
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, dict):
                    body = parsed
        query = f"?{request.url.query}" if request.url.query else ""
        status, data = store.dispatch_request(request.method, f"/v1/default/{subpath}{query}", body)
        return JSONResponse(status_code=status, content=data)

    _memory_bank_dispatch.__annotations__["request"] = Request
    app.add_api_route("/health", _memory_health, methods=["GET"])
    app.add_api_route("/v1/default/{subpath:path}", _memory_bank_dispatch, methods=["GET", "POST", "PUT", "PATCH", "DELETE"])

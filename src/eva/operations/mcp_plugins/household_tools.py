"""Verbatim Household Knowledge Bank, Conversation History Search & Spatial UI Cards (< 230 LOC)."""

from __future__ import annotations

from datetime import UTC, datetime
import http.client
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Mapping
from urllib.parse import quote, urlsplit

from eva.operations.hermes_working_memory import HermesWorkingMemoryStore
from eva.operations.mcp_plugins.common import read_private_json, slugify_id, utc_now_iso, write_private_json


class HouseholdToolsMixin:
    runtime_root: Path
    mp_dir: Path
    knowledge_bank_file: Path
    spatial_cards_file: Path
    skills_index_file: Path
    _lock: threading.Lock
    list_capabilities: Any
    list_services: Any
    list_connection_goals: Any

    _HINDSIGHT_KB_BANK = "eva-gezins-kennisbank"

    @staticmethod
    def _hindsight_kb_request(method: str, path: str, body: dict[str, Any] | None = None, *, timeout: float = 2.5) -> tuple[int, dict[str, Any]]:
        hs_url = (os.environ.get("EVA_HINDSIGHT_URL", "http://127.0.0.1:44672").strip() or "http://127.0.0.1:44672").rstrip("/")
        parsed = urlsplit(hs_url)
        conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 44672, timeout=timeout)
        try:
            raw_b = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
            hdrs = {"Accept": "application/json", **({"Content-Type": "application/json"} if raw_b is not None else {})}
            conn.request(method.upper(), path, body=raw_b, headers=hdrs)
            resp = conn.getresponse()
            data = json.loads(resp.read(262_144).decode("utf-8", errors="replace") or "{}")
            return resp.status, data if isinstance(data, dict) else {}
        except Exception:
            return 0, {}
        finally:
            conn.close()

    def _sync_unified_skills_index(self) -> None:
        try:
            kb_items = read_private_json(self.knowledge_bank_file, {"items": {}}).get("items") or {}
            write_private_json(self.skills_index_file, {
                "contract": "EvaUnifiedSkillsIndex/v1", "updated_at": utc_now_iso(),
                "custom_capabilities": self.list_capabilities(),
                "learned_skills": HermesWorkingMemoryStore(self.mp_dir).list_skills(),
                "vault_services": [{"service_id": s["service_id"], "title": s["title"], "service_kind": s["service_kind"], "has_credential": s["has_credential"]} for s in self.list_services()],
                "knowledge_bank_titles": [str(v.get("title") or "") for v in kb_items.values() if isinstance(v, dict) and v.get("title")][:40],
            })
        except Exception:
            pass

    def list_knowledge_bank_items(self) -> list[dict[str, Any]]:
        items = read_private_json(self.knowledge_bank_file, {"items": {}}).get("items") or {}
        rows = [dict(v, item_id=k) for k, v in items.items() if isinstance(v, dict)]
        rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
        return [
            {
                "item_id": str(r.get("item_id") or ""), "title": str(r.get("title") or ""), "category": str(r.get("category") or "overig"),
                "preview": str(r.get("content") or "")[:180], "hindsight_synced": bool(r.get("hindsight_synced", False)), "updated_at": str(r.get("updated_at") or ""),
            }
            for r in rows[:64]
        ]

    def handle_knowledge_bank_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "zoeken").strip().lower()
        titel = str(args.get("titel") or args.get("title") or "").strip()[:120]
        body_or_q = str(args.get("inhoud_of_zoekterm") or args.get("content") or args.get("query") or "").strip()[:16000]
        cat = str(args.get("categorie") or args.get("category") or "overig").strip().lower()
        cat = cat if cat in {"handleiding", "code_of_serienummer", "recept", "garantie", "huisinfo", "overig"} else "overig"
        bank_path = f"/v1/default/banks/{self._HINDSIGHT_KB_BANK}"

        if action == "overzicht":
            rows = self.list_knowledge_bank_items()
            return {"ok": True, "aantal": len(rows), "items": [{"item_id": r["item_id"], "titel": r["title"], "categorie": r["category"], "voorbeeld": r["preview"], "hindsight_synced": r["hindsight_synced"], "updated_at": r["updated_at"]} for r in rows]}
        if action == "opslaan":
            if not titel or not body_or_q:
                return {"ok": False, "message_nl": "Geef `titel` en `inhoud_of_zoekterm` mee."}
            item_id, now_iso = slugify_id(titel, fallback="kennis_item"), utc_now_iso()
            st_mem, _ = self._hindsight_kb_request("POST", f"{bank_path}/memories", {"async": True, "items": [{"content": f"[{titel} — {cat}]\n{body_or_q}", "timestamp": "unset", "context": f"Gezins-Kennisbank ({cat}): {titel}", "document_id": f"kb_{item_id}", "tags": ["gezins_kennisbank", cat]}]})
            hs_ok = 200 <= st_mem < 300
            with self._lock:
                items = dict(read_private_json(self.knowledge_bank_file, {"items": {}}).get("items") or {})
                items[item_id] = {"item_id": item_id, "title": titel, "category": cat, "content": body_or_q, "hindsight_synced": hs_ok, "updated_at": now_iso}
                write_private_json(self.knowledge_bank_file, {"items": items})
            self._sync_unified_skills_index()
            return {"ok": True, "status": "saved", "item_id": item_id, "titel": titel, "categorie": cat, "hindsight_1_3_synced": hs_ok}
        if action == "verwijder":
            target_key, removed_id = slugify_id(titel or body_or_q, fallback=""), ""
            with self._lock:
                items = dict(read_private_json(self.knowledge_bank_file, {"items": {}}).get("items") or {})
                for k, rec in list(items.items()):
                    if k in {target_key, titel} or (isinstance(rec, dict) and str(rec.get("title") or "").lower() == titel.lower()):
                        removed_id = k
                        items.pop(k, None)
                        break
                if removed_id:
                    write_private_json(self.knowledge_bank_file, {"items": items})
            if not removed_id:
                return {"ok": False, "message_nl": f"Geen kennisbank-item gevonden voor '{titel or body_or_q}'."}
            self._hindsight_kb_request("DELETE", f"{bank_path}/documents/kb_{quote(removed_id)}", timeout=2.0)
            return {"ok": True, "status": "deleted", "item_id": removed_id}
        if action in {"zoeken", "zoek_gespreksgeschiedenis"}:
            query = (body_or_q or titel).strip()
            if action == "zoek_gespreksgeschiedenis":
                conv = self._search_conversation_history(query, limit=12)
                return {"ok": True, "zoekvraag": query, "aantal_gevonden": len(conv), "gesprekshistorie_en_vervolgdoelen": conv, "open_vervolgdoelen": self.list_connection_goals()[:8]}
            items = read_private_json(self.knowledge_bank_file, {"items": {}}).get("items") or {}
            if not query:
                return {"ok": True, "resultaten": self.list_knowledge_bank_items()[:8]}
            q_low = query.lower()
            q_toks = [w for w in re.split(r"\W+", q_low) if len(w) >= 2 and w not in {"de", "het", "een", "van", "voor", "wat", "waar", "hoe"}]
            scored = []
            for item_id, rec in items.items():
                if isinstance(rec, dict):
                    hay = f"{item_id} {rec.get('title','')} {rec.get('category','')} {rec.get('content','')}".lower()
                    sc = (80 if q_low in hay else 0) + sum(20 for t in q_toks if t in hay)
                    if sc > 0:
                        scored.append((sc, rec))
            scored.sort(key=lambda p: -p[0])
            res = [{"item_id": str(r.get("item_id") or ""), "titel": str(r.get("title") or ""), "categorie": str(r.get("category") or "overig"), "exacte_inhoud": str(r.get("content") or ""), "updated_at": str(r.get("updated_at") or "")} for _, r in scored[:6]]
            conv = self._search_conversation_history(query, limit=6)
            return {"ok": True, "zoekvraag": query, "aantal_gevonden": len(res) + len(conv), "resultaten": res, "hindsight_knowledge_hits": [], "gesprekshistorie_en_vervolgdoelen": conv}
        return {"ok": False, "message_nl": f"Onbekende kennisbank-actie: {action}"}

    def _is_guest_mode_active(self) -> bool:
        for st_p in (Path("/var/lib/eva2-appliance/appliance-state.json") if self.runtime_root == Path("/var/lib/eva2-local") else self.runtime_root / "_none", self.runtime_root.parent / "eva2-appliance" / "appliance-state.json", self.runtime_root.parent / "workspace" / "appliance-state.json"):
            if st_p.is_file():
                try:
                    return bool(json.loads(st_p.read_text(encoding="utf-8")).get("guest_mode_active", False))
                except Exception:
                    pass
        return False

    def _search_conversation_history(self, query: str, *, limit: int = 10) -> list[dict[str, Any]]:
        if self._is_guest_mode_active():
            return []
        q_clean = re.sub(r"\s+", " ", str(query or "")).strip()
        q_low = q_clean.lower()
        q_toks = [w for w in re.split(r"\W+", q_low) if len(w) >= 3 and w not in {"de", "het", "een", "van", "voor", "wat", "waar", "hoe", "eva", "met", "dat"}]
        hits: list[tuple[int, str, dict[str, Any]]] = []
        for g in self.list_connection_goals():
            hay = f"{g.get('service_id','')} {g.get('title','')} {g.get('goal_nl','')}".lower()
            sc = 40 if not q_clean else ((95 if q_low in hay else 0) + sum(30 for t in q_toks if t in hay))
            if sc > 0:
                ts = str(g.get("updated_at") or g.get("requested_at") or "")
                hits.append((sc + 25, ts, {"bron": "koppeling_vervolgdoel", "tijdstip": ts, "dienst": f"{g.get('title')} ({g.get('service_id')})", "afgesproken_doel": str(g.get("goal_nl") or "")[:420]}))
        for st_t in [t for t in (read_private_json(self.mp_dir / "stage-recent-turns.json", {"turns": []}).get("turns") or []) if isinstance(t, dict)][-16:]:
            hay = f"{st_t.get('user_text','')} {st_t.get('eva_reply','')}".lower()
            sc = 15 if not q_clean else ((80 if q_low in hay else 0) + sum(25 for t in q_toks if t in hay))
            if sc > 0:
                ts = str(st_t.get("occurred_at") or "")
                hits.append((sc, ts, {"bron": str(st_t.get("channel") or "Podium"), "tijdstip": ts, "gebruiker": str(st_t.get("user_text") or "")[:450], "eva": str(st_t.get("eva_reply") or "")[:450]}))
        dsn_file = self.runtime_root / "secrets" / "database-dsn"
        if dsn_file.is_file():
            try:
                import sqlalchemy as sa
                from eva.adapters.postgres.connection import sqlalchemy_postgres_dsn
                dsn = dsn_file.read_text(encoding="utf-8").strip()
                eng = getattr(self, "_hist_db_engine", None)
                if eng is None or getattr(self, "_hist_db_dsn", "") != dsn:
                    eng = sa.create_engine(sqlalchemy_postgres_dsn(dsn), pool_pre_ping=True, connect_args={"connect_timeout": 2})
                    self._hist_db_engine, self._hist_db_dsn = eng, dsn
                cutoff = datetime.fromtimestamp(time.time() - 30 * 86400, tz=UTC)
                with eng.connect() as conn:
                    rows = conn.execute(sa.text("SELECT event_type, payload, occurred_at FROM eva_core.operational_events WHERE occurred_at >= :c AND event_type IN ('INGRESS_COMMITTED','REPLY_COMMITTED') ORDER BY sequence DESC LIMIT 260"), {"c": cutoff}).mappings().all()
                by_msg: dict[str, dict[str, Any]] = {}
                for row in reversed(rows):
                    d = ((row.get("payload") or {}).get("data")) if isinstance(row.get("payload"), Mapping) else {}
                    if not isinstance(d, Mapping) or "content_erasure" in d or not d.get("message_id") or not d.get("text"):
                        continue
                    key = f"{d.get('conversation_id','')}|{d['message_id']}"
                    rec = by_msg.setdefault(key, {"t": row["occurred_at"].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if hasattr(row.get("occurred_at"), "astimezone") else "", "u": "", "e": ""})
                    rec["u" if row.get("event_type") == "INGRESS_COMMITTED" else "e"] = str(d["text"])[:500]
                for rec in by_msg.values():
                    hay = f"{rec['u']} {rec['e']}".lower()
                    sc = 20 if not q_clean else ((90 if q_low in hay else 0) + sum(28 for t in q_toks if t in hay))
                    if sc > 0:
                        hits.append((sc, rec["t"], {"bron": "postgresql_gesprekslog", "tijdstip": rec["t"], "gebruiker": rec["u"], "eva": rec["e"]}))
            except Exception:
                pass
        hits.sort(key=lambda x: (-x[0], x[1]))
        return [h[2] for h in hits[:limit]]

    def list_spatial_cards(self) -> list[dict[str, Any]]:
        return [dict(c) for c in (read_private_json(self.spatial_cards_file, {"cards": []}).get("cards") or []) if isinstance(c, dict) and c.get("card_id")][:8]

    def handle_spatial_card_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        kt = str(args.get("kaart_type") or "metrics_overzicht").strip()
        kt = kt if kt in {"metrics_overzicht", "actieplan", "keuze_vergelijking", "tijdlijn", "snelkoppeling_acties"} else "metrics_overzicht"
        titel = re.sub(r"\s+", " ", str(args.get("titel") or "Overzicht")).strip()[:100] or "Overzicht"
        accent = str(args.get("accent") or "cyan").strip().lower()
        accent = accent if accent in {"cyan", "emerald", "amber", "violet"} else "cyan"

        def _pl(raw: Any, mx: int) -> list[dict[str, Any]]:
            try:
                arr = raw if isinstance(raw, list) else json.loads(str(raw or "[]") or "[]")
                return [dict(x) for x in arr if isinstance(x, dict)][:mx] if isinstance(arr, list) else []
            except ValueError:
                return []

        card_id = "spc_" + slugify_id(titel, fallback="kaart")[:40]
        doc = {
            "card_id": card_id, "kaart_type": kt, "titel": titel, "ondertitel": re.sub(r"\s+", " ", str(args.get("ondertitel") or "")).strip()[:240], "accent": accent,
            "metrics": [{"label": str(m.get("label") or "")[:48], "waarde": str(m.get("waarde") or m.get("value") or "")[:64], "hint": str(m.get("hint") or "")[:80]} for m in _pl(args.get("metrics_json"), 8) if str(m.get("label") or m.get("waarde") or "").strip()],
            "items": [{"tekst": str(i.get("tekst") or i.get("label") or i.get("title") or "")[:180], "detail": str(i.get("detail") or i.get("subtitle") or "")[:180], "klaar": bool(i.get("klaar") or i.get("done") or False), "badge": str(i.get("badge") or "")[:36]} for i in _pl(args.get("items_json"), 14) if str(i.get("tekst") or i.get("label") or i.get("title") or "").strip()],
            "acties": [{"label": str(a.get("label") or "")[:48], "zeg": str(a.get("zeg") or a.get("prompt") or "")[:240]} for a in _pl(args.get("acties_json"), 6) if str(a.get("label") or "").strip() and str(a.get("zeg") or a.get("prompt") or "").strip()],
            "updated_at": utc_now_iso(),
        }
        with self._lock:
            write_private_json(self.spatial_cards_file, {"cards": [doc, *[c for c in self.list_spatial_cards() if c.get("card_id") != card_id]][:8]})
        return {"ok": True, "card_id": card_id, "titel": titel, "kaart_type": kt, "zichtbaar_op_podium": True}

    def toggle_spatial_card_item(self, card_id: str, item_index: int) -> dict[str, Any]:
        with self._lock:
            cards = self.list_spatial_cards()
            target = next((c for c in cards if c.get("card_id") == str(card_id or "").strip()), None)
            if target is None:
                return {"ok": False, "message_nl": "Kaart niet gevonden"}
            items = list(target.get("items") or [])
            if 0 <= item_index < len(items) and isinstance(items[item_index], dict):
                items[item_index]["klaar"] = not bool(items[item_index].get("klaar", False))
                target["items"], target["updated_at"] = items, utc_now_iso()
                write_private_json(self.spatial_cards_file, {"cards": cards[:8]})
            return {"ok": True, "card": target, "cards": cards[:8]}

    def dismiss_spatial_card(self, card_id: str) -> dict[str, Any]:
        clean = str(card_id or "").strip()
        with self._lock:
            kept = [] if clean in {"*", "all"} else [c for c in self.list_spatial_cards() if c.get("card_id") != clean]
            write_private_json(self.spatial_cards_file, {"cards": kept})
        return {"ok": True, "cards": kept}

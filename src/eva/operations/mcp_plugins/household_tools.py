"""Verbatim Household Knowledge Bank, Follow-up Goals & Spatial UI Cards (< 300 LOC)."""

from __future__ import annotations

from heapq import nlargest
import hashlib
import json
import os
from pathlib import Path
import re
import threading
from typing import Any, Mapping
from urllib.parse import quote
from uuid import uuid4

from eva.adapters.projection.hindsight import hindsight_http_json_request
from eva.operations.hermes_working_memory import HermesWorkingMemoryStore
from eva.operations.task_ledger_lock import task_ledger_mutation
from eva.operations.mcp_plugins.common import read_private_json, slugify_id, utc_now_iso, write_private_json
from eva.operations.personal_calendar_routes import _is_guest_mode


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
        return hindsight_http_json_request(hs_url, method, path, body, timeout=timeout, max_bytes=262_144)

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

    def list_knowledge_bank_items(self, *, limit: int = 64) -> list[dict[str, Any]]:
        items = read_private_json(self.knowledge_bank_file, {"items": {}}).get("items") or {}
        rows = nlargest(
            limit, ((item_id, row) for item_id, row in items.items() if isinstance(row, dict)),
            key=lambda entry: str(entry[1].get("updated_at") or ""),
        )
        return [
            {
                "item_id": str(item_id or ""), "title": str(r.get("title") or ""), "category": str(r.get("category") or "overig"),
                "preview": str(r.get("content") or "")[:180], "hindsight_synced": bool(r.get("hindsight_synced", False)), "updated_at": str(r.get("updated_at") or ""),
            }
            for item_id, r in rows
        ]

    def handle_knowledge_bank_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "zoeken").strip().lower()
        titel = str(args.get("titel") or args.get("title") or "").strip()
        body_or_q = str(args.get("inhoud_of_zoekterm") or args.get("content") or args.get("query") or "").strip()[:16000]
        cat = str(args.get("categorie") or args.get("category") or "overig").strip().lower()
        cat = cat if cat in {"handleiding", "code_of_serienummer", "recept", "garantie", "huisinfo", "overig"} else "overig"
        bank_path = f"/v1/default/banks/{self._HINDSIGHT_KB_BANK}"

        if action == "overzicht":
            rows = self.list_knowledge_bank_items()
            return {"ok": True, "aantal": len(rows), "items": [{"item_id": r["item_id"], "titel": r["title"], "categorie": r["category"], "voorbeeld": r["preview"], "hindsight_synced": r["hindsight_synced"], "updated_at": r["updated_at"]} for r in rows]}
        if action in {"opslaan", "corrigeer", "verwijder"}:
            if len(titel) > 120 or len(str(args.get("inhoud_of_zoekterm") or args.get("content") or args.get("query") or "").strip()) > 16000:
                return {"ok": False, "message_nl": "Maximaal 120 tekens voor de titel en 16.000 voor de inhoud."}
            # One transaction across gateway instances, including read/modify/write.
            with task_ledger_mutation(self.knowledge_bank_file):
                result = self._change_knowledge(action, titel, body_or_q, cat, bank_path, args)
            if result["ok"] and not result.get("unchanged"):
                self._sync_unified_skills_index()
            return result
        if action in {"zoeken", "zoek_vervolgdoelen", "zoek_gespreksgeschiedenis"}:
            query = (body_or_q or titel).strip()
            if action != "zoeken":
                goals = self._search_connection_goals(query, limit=12)
                return {"ok": True, "zoekvraag": query, "aantal_gevonden": len(goals),
                        "vervolgdoelen": goals, "open_vervolgdoelen": self.list_connection_goals()[:8],
                        "message_nl": "Alleen koppeldoelen, geen gespreksgeschiedenis."}
            if not query:
                return {"ok": True, "resultaten": self.list_knowledge_bank_items(limit=8)}
            bank_data = read_private_json(self.knowledge_bank_file, {})
            items = bank_data.get("items") or {}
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
            hs_hits: list[dict[str, Any]] = []
            if items and not self._is_guest_mode_active():
                st_hs, hs_data = self._hindsight_kb_request(
                    "POST", f"{bank_path}/memories/recall",
                    {"query": query[:240], "budget": "low", "max_tokens": 512}, timeout=1.2,
                )
                seen_docs = {f"kb_{r['item_id']}" for r in res if r.get("item_id")}
                raw_results = hs_data.get("results")
                if 200 <= st_hs < 300 and isinstance(raw_results, list):
                    for item in raw_results[:8]:
                        if not isinstance(item, dict):
                            continue
                        doc_id = str(item.get("document_id") or "")
                        txt = str(item.get("text") or "").strip()
                        if not doc_id.startswith("kb_") or doc_id in seen_docs:
                            continue
                        key = doc_id[3:]
                        if hashlib.sha256(key.encode()).hexdigest() in bank_data.get("removed", {}):
                            continue
                        # A semantic hit is a pointer. Prefer current verbatim
                        # content over an older projection of a local document.
                        if key in items:
                            txt = str(items[key].get("content") or "")
                        if not txt:
                            continue
                        seen_docs.add(doc_id)
                        hs_hits.append({"document_id": doc_id, "tekst": txt[:600], "bron": "hindsight"})
                        if len(hs_hits) >= 5:
                            break
            goals = self._search_connection_goals(query, limit=6)
            return {"ok": True, "zoekvraag": query, "aantal_gevonden": len(res) + len(hs_hits) + len(goals), "resultaten": res, "hindsight_knowledge_hits": hs_hits, "vervolgdoelen": goals}
        return {"ok": False, "message_nl": f"Onbekende kennisbank-actie: {action}"}

    def _change_knowledge(self, action, title, content, category, bank, args):
        data = read_private_json(self.knowledge_bank_file, {})
        if self.knowledge_bank_file.exists() and not isinstance(data.get("items"), dict):
            return {"ok": False, "message_nl": "De kennisbank kon niet veilig worden gelezen."}
        items = data.setdefault("items", {})
        item_id = slugify_id(title, fallback="kennis_item")
        if action != "opslaan":
            target = title or content
            matches = [k for k, v in items.items() if k == target or (
                isinstance(v, dict) and str(v.get("title", "")).casefold() == target.casefold())]
            if len(matches) != 1:
                return {"ok": False, "message_nl": "Geen uniek item gevonden. Geef de exacte titel of itemcode."}
            item_id = matches[0]
        old = items.get(item_id, {})
        digest = hashlib.sha256(item_id.encode()).hexdigest()
        if action == "verwijder":
            data.setdefault("removed", {})[digest] = old.get("operation_id")
            del items[item_id]
            write_private_json(self.knowledge_bank_file, data)
            status, _ = self._hindsight_kb_request("DELETE", f"{bank}/documents/kb_{quote(item_id, safe='')}", timeout=2.0)
            return {"ok": True, "status": "deleted", "item_id": item_id,
                    "remote_delete_acknowledged": 200 <= status < 300 or status == 404}
        if old and (not isinstance(old, dict) or any(not isinstance(old.get(k), str)
                                                   for k in ("title", "category", "content"))):
            return {"ok": False, "message_nl": "Dit kennisbankitem is beschadigd."}
        change = None
        if action == "corrigeer":
            replacement = args.get("inhoud_of_zoekterm") or args.get("content")
            if not isinstance(replacement, str) or not replacement.strip():
                return {"ok": False, "message_nl": "Geef de vervangende tekst op."}
            span = args.get("oude_tekst")
            text = old["content"]
            if not title or not isinstance(span, str) or not span.strip() or text.find(span) < 0 or text.find(span) != text.rfind(span):
                return {"ok": False, "message_nl": "De oude tekst moet exact één keer in dit item staan."}
            change = hashlib.sha256(json.dumps([span, replacement]).encode()).hexdigest()
            content = text if change == old.get("last_correction") else text.replace(span, replacement, 1)
            title, category = old["title"], old["category"]
        if not title or not content.strip() or len(content) > 16000:
            return {"ok": False, "message_nl": "Geef een titel en maximaal 16.000 tekens inhoud."}
        if old and old["title"].casefold() != title.casefold():
            return {"ok": False, "message_nl": "Kies een onderscheidende titel om overschrijven te voorkomen."}
        same = old and (old["title"], old["category"], old["content"]) == (title, category, content)
        row = old if same else {"item_id": item_id, "title": title, "category": category,
                                "content": content, "updated_at": utc_now_iso(), "hindsight_synced": False}
        if change:
            row["last_correction"] = change
        data.get("removed", {}).pop(digest, None)
        operation = row.get("operation_id")
        if operation and not row["hindsight_synced"]:
            code, info = self._hindsight_kb_request("GET", f"{bank}/operations/{quote(operation, safe='')}")
            if code == 200 and info.get("operation_id") == operation:
                if info.get("status") == "completed":
                    row["hindsight_synced"] = True
                    write_private_json(self.knowledge_bank_file, data)
                elif info.get("status") == "failed":
                    operation = None
            elif code == 404:
                # Replay a lost request with its original idempotency key.
                row.pop("submitted", None)
        if not row.get("hindsight_synced") and (not operation or not row.get("submitted")):
            row["operation_id"] = operation or str(uuid4())
            row["submitted"] = False
            items[item_id] = row
            write_private_json(self.knowledge_bank_file, data)
            code, ack = self._hindsight_kb_request("POST", f"{bank}/memories", {
                "async": True, "operation_id": row["operation_id"], "items": [{
                    "content": f"[{title} — {category}]\n{content}", "timestamp": "unset",
                    "context": f"Gezins-Kennisbank ({category}): {title}", "document_id": f"kb_{item_id}",
                    "tags": ["gezins_kennisbank", category]}]})
            if (200 <= code < 300 and ack.get("success") is True and ack.get("async") is True
                    and ack.get("items_count") == 1 and ack.get("operation_id") == row["operation_id"]):
                row["submitted"] = True
                write_private_json(self.knowledge_bank_file, data)
        return {"ok": True, "status": "saved", "item_id": item_id, "titel": title, "categorie": category,
                "unchanged": bool(same), "hindsight_1_3_synced": bool(row.get("hindsight_synced")),
                "projection": "completed" if row.get("hindsight_synced") else "queued" if row.get("submitted") else "unconfirmed"}

    def _is_guest_mode_active(self) -> bool:
        if _is_guest_mode(self.runtime_root):
            return True
        if os.name == "nt":
            return False
        try:
            from eva.application.holostage import HoloStageManager

            return bool(HoloStageManager(self.mp_dir).biometrics.is_privacy_shield_active()[0])
        except Exception:
            return False

    def _search_connection_goals(self, query: str, *, limit: int = 10) -> list[dict[str, Any]]:
        # Tool placement or guest mode is not proof of a journal audience.
        # Only Core's admitted turn has the scope to read conversation history.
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

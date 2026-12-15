"""Isolated Python capabilities (`build_and_run_capability`), Atelier creations & autonomous missions."""

from __future__ import annotations

import ast
from datetime import UTC, datetime
import hashlib
import html
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import select
import subprocess
import sys
import threading
import time
from typing import Any, Mapping
from urllib.parse import urlsplit

from eva.operations.mcp_plugins.skill_runner import _ISOLATED_CAPABILITY_RUNNER
from eva.operations.mcp_plugins.common import (
    CAPABILITY_ID_RE,
    atomic_write_private_blob,
    ensure_private_dir,
    read_private_json,
    slugify_id,
    utc_now_iso,
    write_private_json,
)

_SAFE_IMPORTS = frozenset({"json", "math", "re", "base64", "binascii", "hashlib", "hmac", "datetime", "csv", "io", "statistics", "struct", "decimal", "collections", "itertools", "urllib.parse", "xml.etree.ElementTree", "zipfile", "zlib"})
_FORBIDDEN_NAMES = frozenset({"eval", "exec", "compile", "open", "__import__", "input", "breakpoint", "globals", "locals", "vars", "dir", "getattr", "setattr", "delattr", "hasattr", "memoryview", "type", "object", "super", "classmethod", "staticmethod", "property"})
_FORBIDDEN_ATTRS = frozenset({"format", "format_map", "gi_frame", "gi_code", "cr_frame", "cr_code", "ag_frame", "ag_code", "tb_frame", "tb_next", "f_globals", "f_locals", "f_back", "f_builtins", "f_code", "subclasses", "mro", "os", "sys", "builtins"})

def validate_capability_python_ast(source_code: str) -> None:
    if not source_code or len(source_code) > 32_000:
        raise ValueError("Python-code mag niet leeg zijn of groter dan 32 KB")
    tree = ast.parse(source_code, filename="<eva_capability>")
    has_entry = False
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "run_capability":
            has_entry = True
        elif isinstance(node, ast.Import):
            for al in node.names:
                if al.name not in _SAFE_IMPORTS:
                    raise ValueError(f"Module '{al.name}' niet toegestaan in sandbox")
        elif isinstance(node, ast.ImportFrom):
            if node.level != 0 or (node.module or "") not in _SAFE_IMPORTS:
                raise ValueError(f"Import uit '{node.module}' niet toegestaan in sandbox")
        elif isinstance(node, ast.Name) and (node.id.startswith("__") or node.id in _FORBIDDEN_NAMES):
            raise ValueError(f"Naam '{node.id}' niet toegestaan in sandbox")
        elif isinstance(node, ast.Attribute) and (node.attr.startswith("__") or node.attr in _FORBIDDEN_ATTRS):
            raise ValueError(f"Attribuut '{node.attr}' niet toegestaan in sandbox")
    if not has_entry:
        raise ValueError("Vaardigheid moet `def run_capability(ctx, params):` bevatten")


class AtelierMissionsMixin:
    capabilities_dir: Path
    capability_state_dir: Path
    creations_dir: Path
    creations_index_file: Path
    missions_file: Path
    aide2: Any
    _lock: threading.Lock
    execute_service: Any
    _http_request: Any
    _sync_unified_skills_index: Any

    def list_capabilities(self, *, autonomous=False) -> list[dict[str, Any]]:
        from eva.operations.mcp_plugins.skill_maintenance import eligible_for_reuse

        out: list[dict[str, Any]] = []
        pending = self.aide2.pending_skill_checks() if autonomous else {}
        for path in sorted(self.capabilities_dir.glob("*.json")):
            if path.is_symlink():
                continue
            rec = read_private_json(path, {})
            if rec.get("capability_id"):
                verified = (eligible_for_reuse(rec, path.stem, pending) if autonomous
                            else bool(rec.get("verified", False)))
                out.append({"capability_id": str(rec["capability_id"]),
                            "title": str(rec.get("title") or rec["capability_id"]),
                            "description": str(rec.get("description") or ""),
                            "service_id": str(rec.get("service_id") or ""),
                            "code_sha256": str(rec.get("code_sha256") or ""),
                            "verified": verified, "last_run_at": rec.get("last_run_at"),
                            "updated_at": str(rec.get("updated_at") or "")})
        return out

    def _run_isolated_capability(self, *, capability_id: str, service_id: str, source_code: str, params: dict[str, Any],
                                 evaluation_only: bool = False) -> dict[str, Any]:
        validate_capability_python_ast(source_code)
        if evaluation_only:
            from eva.adapters.connectors.procedure_execution import configured_procedure_executor
            from eva.operations.mcp_plugins.skill_evaluation import _pure
            if service_id or not _pure(source_code):
                raise ValueError("Offline test requires a pure capability")
            client = configured_procedure_executor()
            if client is not None:
                from eva.application.cancellation import WorkInterrupted
                try:
                    report = client.execute(_ISOLATED_CAPABILITY_RUNNER, {"source_code": source_code, "params": params})
                except WorkInterrupted:
                    raise
                except (RuntimeError, OSError, subprocess.SubprocessError) as error:
                    raise OSError("Offline uitvoerder niet beschikbaar") from error
                result = report["result"]
                if result.get("exit_code") in (125, 126, 127) or result.get("timed_out") or result.get("cancelled"):
                    raise OSError("Offline uitvoerder onderbroken")
                if result.get("exit_code") != 0 or any(result.get(key) for key in
                        ("timed_out", "cancelled", "stdout_truncated", "stderr_truncated")):
                    raise RuntimeError("Offline vaardigheid niet voltooid")
                reply = json.loads(result["stdout"])
                if reply.get("rpc") != "result" or not isinstance(reply.get("data"), dict):
                    raise ValueError("Ongeldig testresultaat")
                return reply["data"]
        state_path = self.capability_state_dir / f"{capability_id}.json"
        proc = subprocess.Popen([sys.executable, "-I", "-c", _ISOLATED_CAPABILITY_RUNNER], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, env={})  # noqa: S603
        deadline, buf = time.monotonic() + 12.0, bytearray()
        try:
            assert proc.stdin and proc.stdout and proc.stderr
            proc.stdin.write(json.dumps({"source_code": source_code, "params": params}, allow_nan=False).encode("utf-8") + b"\n")
            proc.stdin.flush()
            fd = proc.stdout.fileno()
            while True:
                while b"\n" not in buf:
                    rem = deadline - time.monotonic()
                    if rem <= 0 or (os.name != "nt" and not select.select([fd], [], [], rem)[0]):
                        raise TimeoutError("Vaardigheid duurde langer dan 12s")
                    ch = os.read(fd, 16_384)
                    if not ch:
                        err = (proc.stderr.read(4096) or b"").decode("utf-8", errors="replace").strip()
                        raise RuntimeError(f"Sandbox gestopt: {(err.splitlines()[-1] if err else 'fout')[:220]}")
                    buf.extend(ch)
                nl = buf.index(b"\n")
                msg = json.loads(bytes(buf[:nl]).decode("utf-8"))
                del buf[: nl + 1]
                rpc = msg.get("rpc")
                if rpc == "result":
                    if not isinstance(msg.get("data"), dict):
                        raise ValueError("Resultaat moet een JSON-object zijn")
                    return msg["data"]
                if evaluation_only:
                    raise PermissionError("Test heeft geen toegang tot externe diensten of status")
                if rpc == "get_state":
                    reply = {"data": read_private_json(state_path, {})}
                elif rpc == "set_state":
                    ns = msg.get("data")
                    if isinstance(ns, dict) and len(json.dumps(ns)) <= 65_536:
                        write_private_json(state_path, ns)
                        reply = {"data": {"saved": True}}
                    else:
                        reply = {"error": "Ongeldige status"}
                elif rpc == "http_json":
                    try:
                        if service_id:
                            r = self.execute_service(service_id, "request", {"method": msg.get("method", "GET"), "path": msg.get("path", "/"), "body": msg.get("body")})
                            reply = {"data": r} if r.get("ok") else {"error": r.get("message_nl", "Fout")}
                        else:
                            u = str(msg.get("path") or "")
                            pu = urlsplit(u)
                            if pu.scheme != "https" or not pu.hostname or pu.hostname.endswith(".local"):
                                raise PermissionError("Zonder kluis-dienst is alleen publieke HTTPS toegestaan")
                            try:
                                if not ipaddress.ip_address(pu.hostname).is_global:
                                    raise PermissionError("Privé-IP geblokkeerd")
                            except ValueError:
                                pass
                            st_c, _, rb = self._http_request(u, str(msg.get("method") or "GET"), u, headers={"Accept": "application/json"}, body_bytes=json.dumps(msg["body"]).encode("utf-8") if msg.get("body") is not None else None, verify_tls=True)
                            reply = {"data": {"http_status": st_c, "body": json.loads(rb.decode("utf-8", errors="replace")) if rb else {}}}
                    except Exception as exc:
                        reply = {"error": str(exc)[:200]}
                else:
                    raise ValueError("Onbekende RPC")
                proc.stdin.write((json.dumps(reply, allow_nan=False) + "\n").encode("utf-8"))
                proc.stdin.flush()
        finally:
            if proc.poll() is None:
                proc.kill()
            for s in (proc.stdin, proc.stdout, proc.stderr):
                if s:
                    s.close()

    def handle_capability_tool(self, args: dict[str, Any], *, autonomous: bool = False) -> dict[str, Any]:
        from eva.operations.mcp_plugins.common import private_file_lock
        cid = slugify_id(str(args.get("capability_id") or ""), fallback="eigen_vaardigheid")
        with private_file_lock(self.capabilities_dir / (cid + ".workflow")):
            return self._capability_action(args, autonomous=autonomous)

    def _capability_action(self, args: dict[str, Any], *, autonomous: bool) -> dict[str, Any]:
        action = str(args.get("action") or "list")
        if action == "list":
            from eva.operations.mcp_plugins.skill_maintenance import search_skills
            try:
                options = json.loads(str(args.get("params_json") or "{}"))
            except (ValueError, RecursionError):
                return {"ok": False, "message_nl": "Gebruik een JSON-object voor params_json."}
            query = options.get("query", "") if isinstance(options, dict) else ""
            if not isinstance(query, str):
                return {"ok": False, "message_nl": "Gebruik tekst als zoekopdracht."}
            caps = (search_skills(self.capabilities_dir, query, require_proof=autonomous) if query.strip()
                    else self.list_capabilities(autonomous=autonomous))
            return {"ok": True, "count": len(caps), "capabilities": caps,
                    "aide2": self.aide2.summary().get("skill_check", {})}
        cid = slugify_id(str(args.get("capability_id") or ""), fallback="eigen_vaardigheid")
        if not CAPABILITY_ID_RE.fullmatch(cid):
            return {"ok": False, "message_nl": "Ongeldige capability_id"}
        cap_file = self.capabilities_dir / f"{cid}.json"
        if action == "inspect":
            rec = read_private_json(cap_file, {})
            return {"ok": True, "capability_id": cid, "title": str(rec.get("title") or cid), "description": str(rec.get("description") or ""), "service_id": str(rec.get("service_id") or ""), "python_code": str(rec.get("python_code") or ""), "updated_at": str(rec.get("updated_at") or "")} if rec.get("python_code") else {"ok": False, "status": "not_found", "capability_id": cid, "message_nl": f"'{cid}' niet gevonden."}
        if action == "delete":
            cap_file.unlink(missing_ok=True)
            self._sync_unified_skills_index()
            return {"ok": True, "deleted": cid}
        try:
            from eva.operations.mcp_plugins.skill_evaluation import _json, _unique
            params = json.loads(str(args.get("params_json") or "{}"), object_pairs_hook=_unique)
            if not isinstance(params, dict):
                raise ValueError
            _json(params)  # Reject non-finite numbers before a test or execution starts.
        except (ValueError, RecursionError):
            return {"ok": False, "status": "invalid_input", "message_nl": "Gebruik een geldig JSON-object voor params_json."}
        if action == "create_or_update":
            code = str(args.get("python_code") or "")
            sid = slugify_id(str(args.get("service_id") or "")) if str(args.get("service_id") or "").strip() else ""
            previous = read_private_json(cap_file, {})
            checks = params.pop("_checks", None)
            if autonomous or checks is not None or previous:
                from eva.operations.mcp_plugins.skill_maintenance import verified_build
                return verified_build(self, cid, args, params, checks, previous, autonomous=autonomous)
            t0 = time.monotonic()
            try:
                from eva.operations.mcp_plugins.skill_evaluation import _pure, _matches
                test_out = self._run_isolated_capability(capability_id=cid, service_id=sid, source_code=code,
                                                         params=params, evaluation_only=not sid and _pure(code))
                if not _matches(test_out, {}):
                    raise ValueError("De proef leverde geen bruikbaar resultaat op")
            except Exception as exc:
                self.aide2.record_incident(source=f"capability:{cid}", error_text=type(exc).__name__)
                return {"ok": False, "status": "verification_failed", "capability_id": cid, "message_nl": f"Test mislukt: {exc}"}
            code_sha, now_iso = hashlib.sha256(code.encode("utf-8")).hexdigest(), utc_now_iso()
            rec = {"contract": "EvaCustomCapability/v1", "capability_id": cid, "title": str(args.get("title") or cid)[:100], "description": str(args.get("description") or "")[:500], "service_id": sid, "python_code": code, "code_sha256": code_sha, "verified": True, "autonomous_verified": False, "last_run_at": now_iso, "updated_at": now_iso}
            write_private_json(cap_file, rec)
            self._sync_unified_skills_index()
            self.aide2.mark_incident_resolved(f"capability:{cid}", "Geverifieerd")
            node = self.aide2.record_aide2_node(tree_id=f"cap_{cid}", goal=rec["title"], target_kind="capability", stage="draft", hypothesis=rec["description"], passed=True, score=0.0, candidate_sha256=code_sha, metrics={"smoke_only": True, "latency_ms": round((time.monotonic() - t0) * 1000)})
            return {"ok": True, "status": "created_and_verified", "capability_id": cid, "code_sha256": code_sha, "test_output": test_out, "aide2_node": node}
        if action == "run":
            rec = read_private_json(cap_file, {})
            if not rec.get("python_code"):
                return {"ok": False, "status": "not_found", "message_nl": f"Vaardigheid '{cid}' bestaat nog niet."}
            code = str(rec["python_code"])
            if hashlib.sha256(code.encode("utf-8")).hexdigest() != rec.get("code_sha256"):
                return {"ok": False, "message_nl": "SHA-256 controle gefaald"}
            from eva.operations.mcp_plugins.skill_maintenance import run_saved
            return run_saved(self, cid, rec, params, autonomous=autonomous)
        return {"ok": False, "message_nl": f"Onbekende actie: {action}"}

    def list_creations(self, *, include_hidden: bool = False) -> list[dict[str, Any]]:
        rows = [dict(r) for r in (read_private_json(self.creations_index_file, {"creations": []}).get("creations") or []) if isinstance(r, dict) and r.get("slug")]
        known = {str(r["slug"]) for r in rows}
        if self.creations_dir.is_dir() and not self.creations_dir.is_symlink():
            for sub in sorted(self.creations_dir.iterdir(), reverse=True):
                cand = next((f for f in ("index.html", "rapport.html") if sub.is_dir() and not sub.is_symlink() and sub.name not in known and (sub / f).is_file()), None)
                if cand:
                    rows.append({"slug": sub.name, "titel": sub.name.replace("-", " ").title(), "soort": "interactieve_webapp", "samenvatting": "Atelier-creatie", "filename": cand, "media_type": "text/html; charset=utf-8", "url": f"/creaties/{sub.name}", "size_bytes": (sub / cand).stat().st_size, "updated_at": datetime.fromtimestamp((sub / cand).stat().st_mtime, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "hidden_on_stage": False})
        return rows[:16] if include_hidden else [r for r in rows if not r.get("hidden_on_stage")][:16]

    def get_creation_artifact(self, slug: str) -> tuple[bytes, str, str] | None:
        clean = re.sub(r"[^a-z0-9-]+", "-", (slug or "").strip().lower()).strip("-")[:60]
        meta = next((c for c in self.list_creations(include_hidden=True) if c.get("slug") == clean), None) if clean else None
        fpath = (self.creations_dir / clean / str(meta.get("filename") or "index.html")) if meta else None
        return (fpath.read_bytes(), str(meta.get("media_type") or "text/html; charset=utf-8"), fpath.name) if (meta and fpath and fpath.is_file() and not fpath.is_symlink()) else None

    def handle_creation_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        soort, raw_in, inhoud = str(args.get("soort") or "interactieve_webapp").strip().lower(), str(args.get("slug") or "").strip().lower(), str(args.get("inhoud") or "")
        if soort == "overzicht_en_lees" or (not inhoud.strip() and raw_in):
            all_r = self.list_creations(include_hidden=True)
            cl = re.sub(r"[^a-z0-9-]+", "-", raw_in).strip("-")
            m = next((c for c in all_r if cl and cl not in {"alle", "overzicht", "list"} and (c.get("slug") == cl or cl in str(c.get("slug") or ""))), None)
            if m:
                art = self.get_creation_artifact(str(m["slug"]))
                return {"ok": True, "creatie": m, "inhoud": art[0].decode("utf-8", errors="replace")[:48_000] if art else "", "alle_creaties": all_r}
            return {"ok": True, "alle_creaties": all_r}
        if not inhoud.strip():
            return {"ok": False, "message_nl": "Inhoud mag niet leeg zijn."}
        slug = re.sub(r"[^a-z0-9-]+", "-", str(args.get("slug") or args.get("titel") or "eva-creatie").strip().lower()).strip("-")[:60] or "eva-creatie"
        slug = f"{slug}-app" if len(slug) < 3 else slug
        titel = re.sub(r"\s+", " ", str(args.get("titel") or slug)).strip()[:120]
        soort = soort if soort in {"interactieve_webapp", "dashboard", "document_rapport", "data_csv", "python_script"} else "interactieve_webapp"
        fname, mtype = {"interactieve_webapp": ("index.html", "text/html; charset=utf-8"), "dashboard": ("index.html", "text/html; charset=utf-8"), "document_rapport": ("rapport.html", "text/html; charset=utf-8"), "data_csv": (f"{slug}.csv", "text/csv; charset=utf-8"), "python_script": (f"{slug}.py", "text/x-python; charset=utf-8")}[soort]
        if soort == "document_rapport" and "<html" not in inhoud.lower():
            inhoud = f"<!doctype html><html lang='nl'><head><meta charset='utf-8'><title>{html.escape(titel)}</title></head><body><h1>{html.escape(titel)}</h1><pre>{html.escape(inhoud)}</pre></body></html>"
        atomic_write_private_blob(ensure_private_dir(self.creations_dir / slug) / fname, inhoud.encode("utf-8"))
        entry = {"slug": slug, "titel": titel, "soort": soort, "samenvatting": re.sub(r"\s+", " ", str(args.get("samenvatting") or "")).strip()[:300], "filename": fname, "media_type": mtype, "url": f"/creaties/{slug}", "size_bytes": len(inhoud.encode("utf-8")), "updated_at": utc_now_iso(), "hidden_on_stage": False}
        with self._lock:
            write_private_json(self.creations_index_file, {"creations": [entry, *[c for c in self.list_creations(include_hidden=True) if c.get("slug") != slug]][:16]})
        return {"ok": True, "slug": slug, "titel": titel, "soort": soort, "live_url": f"/creaties/{slug}", "navigate_url": f"/creaties/{slug}" if soort == "dashboard" else "", "zichtbaar_in_atelier": True}

    def dismiss_creation(self, slug: str) -> dict[str, Any]:
        clean = re.sub(r"[^a-z0-9-]+", "-", (slug or "").strip().lower()).strip("-")
        with self._lock:
            rows = self.list_creations(include_hidden=True)
            for c in rows:
                if c.get("slug") == clean:
                    c["hidden_on_stage"] = True
            write_private_json(self.creations_index_file, {"creations": rows})
        return {"ok": True, "creations": [c for c in rows if not c.get("hidden_on_stage")]}

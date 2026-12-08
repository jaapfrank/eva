"""Home Assistant (`websockets.sync` + REST), SMB, and SSH vault protocol transports."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import posixpath
import re
import shlex
import shutil
import subprocess
import tempfile
from typing import Any
from urllib.parse import unquote, urlsplit

from eva.adapters.connectors.home_assistant_rooms import ha_http_request, ha_ws_url
from eva.data_paths import appliance_state_candidates
from eva.domain.lean_policy_gate import is_forbidden_ha_domain
from websockets.sync.client import connect as ws_connect

_WS_FORBIDDEN_TYPE_TOKENS = (
    "lock", "alarm_control_panel", "shell_command", "python_script", "command_line",
    "folder_watcher", "homeassistant_hardware", "hassio", "supervisor", "backup", "script", "ssh",
)


def _normalize_ha_rest_path(raw_path: str) -> str | None:
    """Strictly normalize an HA REST path; return None on traversal, control chars, or path-encoding bypass."""
    if not isinstance(raw_path, str):
        return None
    if any(bad in raw_path for bad in ("\r", "\n", "\x00", "\\")):
        return None
    path_part, has_q, query_part = raw_path.strip().partition("?")
    if any(bad in path_part for bad in ("..", "%")):
        return None
    decoded = unquote(path_part)
    if any(bad in decoded for bad in ("..", "\\", "\r", "\n", "\x00")):
        return None
    cleaned = re.sub(r"/+", "/", decoded)
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    if not cleaned.startswith("/api"):
        cleaned = "/api/" + cleaned.lstrip("/")
    norm = posixpath.normpath(cleaned)
    if cleaned.endswith("/") and not norm.endswith("/"):
        norm += "/"
    if not (norm == "/api" or norm.startswith("/api/")):
        return None
    return f"{norm}?{query_part}" if has_q else norm


def _contains_forbidden_ha_payload(value: Any, *, depth: int = 0) -> bool:
    """Recursively inspect HA REST body or WS message payloads for forbidden domains/entities/services."""
    if depth > 8:
        return True
    if isinstance(value, dict):
        for k, v in value.items():
            key = str(k or "").strip().lower()
            if key in {"entity_id", "entity_ids"}:
                items = v if isinstance(v, (list, tuple)) else [v]
                for item in items:
                    if not isinstance(item, str) or is_forbidden_ha_domain(item):
                        return True
            elif key in {"domain", "service"} and isinstance(v, str):
                if key == "domain" and is_forbidden_ha_domain(v):
                    return True
                if key == "service" and "." in v and is_forbidden_ha_domain(v):
                    return True
            if _contains_forbidden_ha_payload(v, depth=depth + 1):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(_contains_forbidden_ha_payload(item, depth=depth + 1) for item in value[:64])
    return False


def _is_forbidden_ha_ws_message(msg_in: dict[str, Any]) -> bool:
    ws_type = str(msg_in.get("type") or "").strip().lower()
    if not ws_type:
        return True
    ws_namespace = ws_type.split("/", 1)[0]
    if is_forbidden_ha_domain(ws_namespace) or any(bad in ws_type for bad in _WS_FORBIDDEN_TYPE_TOKENS):
        return True
    ws_domain_raw = msg_in.get("domain")
    if ws_type == "call_service":
        if not isinstance(ws_domain_raw, str) or not ws_domain_raw.strip() or is_forbidden_ha_domain(ws_domain_raw):
            return True
    elif ws_domain_raw is not None:
        if not isinstance(ws_domain_raw, str) or is_forbidden_ha_domain(ws_domain_raw):
            return True
    return _contains_forbidden_ha_payload(msg_in)


class VaultTransportsMixin:
    runtime_root: Path
    mp_dir: Path
    aide2: Any
    _get_credentials: Any
    _http_request: Any
    _ssl_context: Any

    def _exec_home_assistant_direct(self, operation: str, params: dict[str, Any]) -> dict[str, Any]:
        tok_file = self.runtime_root / "secrets" / "home-assistant-token"
        ha_url = os.environ.get("EVA_HOME_ASSISTANT_URL", "").strip()
        for st_cand in appliance_state_candidates(self.runtime_root, include_legacy_workspace=False):
            if st_cand.is_file():
                try:
                    st_doc = json.loads(st_cand.read_text(encoding="utf-8"))
                    ha_url = str((st_doc.get("modules") or {}).get("smart_home", {}).get("url") or ha_url).strip()
                    break
                except Exception:
                    pass
        ha_url = (ha_url or "http://homeassistant.local:8123").rstrip("/")
        if not tok_file.is_file():
            return {
                "ok": False, "status": "needs_credentials", "service_id": "home_assistant", "base_url": ha_url,
                "message_nl": "Home Assistant-token ontbreekt nog in de kluis; roep `request_owner_connection` aan.",
            }
        token = tok_file.read_text(encoding="utf-8").strip()
        op = (operation or "request").strip().lower()

        if op == "ws_rpc":
            messages = params.get("messages")
            if not isinstance(messages, list) or not messages:
                return {"ok": False, "message_nl": "Geef `messages` op als lijst van Home Assistant WebSocket commando's."}
            try:
                ws_url = ha_ws_url(ha_url)
            except ValueError as exc:
                return {"ok": False, "base_url": ha_url, "message_nl": str(exc)}
            try:
                with ws_connect(ws_url, open_timeout=4.0, close_timeout=2.0, max_size=2 * 1024 * 1024) as ws:
                    _ = json.loads(ws.recv(timeout=4.0))
                    ws.send(json.dumps({"type": "auth", "access_token": token}))
                    auth_reply = json.loads(ws.recv(timeout=4.0))
                    if auth_reply.get("type") != "auth_ok":
                        self.aide2.record_incident(source="home_assistant_ws", error_text=f"HA WS auth geweigerd op {ha_url}")
                        return {"ok": False, "status": "auth_invalid", "base_url": ha_url, "message_nl": f"Home Assistant op {ha_url} weigerde het token."}
                    results: list[dict[str, Any]] = []
                    for idx, msg_in in enumerate(messages[:16], start=1):
                        if not isinstance(msg_in, dict) or not msg_in.get("type"):
                            continue
                        if _is_forbidden_ha_ws_message(msg_in):
                            results.append({"id": idx, "success": False, "error": "blocked_domain"})
                            continue
                        ws.send(json.dumps({**msg_in, "id": idx}))
                        reply = json.loads(ws.recv(timeout=4.0))
                        results.append(reply if isinstance(reply, dict) else {})
                self.aide2.mark_incident_resolved("home_assistant", "Succesvolle Home Assistant WebSocket-actie")
                return {"ok": True, "base_url": ha_url, "results": results}
            except Exception as exc:
                self.aide2.record_incident(source="home_assistant_ws", error_text=str(exc))
                return {"ok": False, "base_url": ha_url, "message_nl": f"Home Assistant WebSocket fout: {exc}"}

        method = str(params.get("method") or "GET").upper()
        if method not in {"GET", "POST", "PUT", "DELETE"}:
            return {"ok": False, "message_nl": "Alleen GET/POST/PUT/DELETE toegestaan op Home Assistant REST API"}
        raw_path = str(params.get("path") or ("/api/states" if op == "summary" else "/api/"))
        path = _normalize_ha_rest_path(raw_path)
        if path is None:
            return {"ok": False, "message_nl": "Veiligheidsgrens: ongeldig Home Assistant API-pad geblokkeerd."}
        body = params.get("body")
        if method != "GET":
            low_path = path.lower()
            if low_path.startswith("/api/services/"):
                svc_domain = low_path.removeprefix("/api/services/").split("/", 1)[0]
                if is_forbidden_ha_domain(svc_domain):
                    return {"ok": False, "message_nl": "Veiligheidsgrens: sloten, alarm, scripts en shell_command zijn geblokkeerd."}
            if body is not None and _contains_forbidden_ha_payload(body):
                return {"ok": False, "message_nl": "Veiligheidsgrens: sloten, alarm, scripts en shell_command zijn geblokkeerd."}
        st, _, raw = ha_http_request(ha_url, token, method, path, body=body, timeout=6.0, max_bytes=1_048_576)
        if st == 0:
            self.aide2.record_incident(source="home_assistant_rest", error_text=f"HA onbereikbaar op {method} {path}")
            return {"ok": False, "http_status": 0, "status": "unreachable", "base_url": ha_url, "message_nl": f"Home Assistant op {ha_url} was niet bereikbaar voor `{method} {path}`."}
        txt = raw.decode("utf-8", errors="replace")[:40_000]
        if st in {401, 403}:
            self.aide2.record_incident(source="home_assistant_rest", error_text=f"HA HTTP {st} op {method} {path}")
            return {"ok": False, "http_status": st, "status": "auth_invalid", "base_url": ha_url, "message_nl": f"Home Assistant gaf HTTP {st} op `{path}`."}
        try:
            data: Any = json.loads(txt) if txt else {}
        except ValueError:
            data = {"raw_text": txt[:8000]}
        ok = 200 <= st < 400
        if ok:
            self.aide2.mark_incident_resolved("home_assistant", f"HTTP {st} op {path}")
        return {"ok": ok, "http_status": st, "base_url": ha_url, "data": data, "summary_nl": f"Home Assistant `{method} {path}` -> HTTP {st}."}

    def _exec_smb_service(self, sid: str, cfg: dict[str, Any], operation: str, params: dict[str, Any]) -> dict[str, Any]:
        raw_url = str(cfg.get("base_url") or "").strip()
        if raw_url.startswith("\\\\"):
            raw_url = "smb://" + raw_url.lstrip("\\").replace("\\", "/")
        if not raw_url.lower().startswith(("smb://", "cifs://")):
            raw_url = "smb://" + raw_url.lstrip("/")
        parsed = urlsplit(raw_url)
        host, port = (parsed.hostname or "").strip(), parsed.port or 445
        if not host:
            return {"ok": False, "message_nl": "Ongeldig SMB-hostadres in kluis."}
        parts = [p for p in (parsed.path or "").split("/") if p]
        share = str(params.get("share") or (parts[0] if parts else "config")).strip("/")
        base_sub = "/".join(parts[1:]) if len(parts) > 1 else ""
        req_rel = str(params.get("path") or params.get("file") or "").strip().replace("\\", "/").lstrip("/")
        if ".." in Path(req_rel).parts:
            return {"ok": False, "message_nl": "Ongeldig relatief pad ('..' niet toegestaan)."}
        full_rel = "/".join(x for x in (base_sub, req_rel) if x)
        user_raw, sec_raw = self._get_credentials(sid)
        user, secret_val = str(user_raw or "homeassistant").strip(), str(sec_raw or "").strip()
        smb_bin = shutil.which("smbclient")
        if not smb_bin:
            return {"ok": False, "message_nl": "`smbclient` is niet geïnstalleerd op dit systeem."}

        op = (operation or "list").strip().lower()
        fd, auth_s = tempfile.mkstemp(prefix=".eva-smb-auth-", dir=str(self.mp_dir))
        auth_path, tmp_data = Path(auth_s), None
        try:
            os.chmod(auth_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as af:
                af.write(f"username = {user}\npassword = {secret_val}\n")
            unc = f"//{host}/{share}"
            if op in {"summary", "list", "ls", "dir"}:
                smb_cmd = f'cd "{full_rel}"; ls' if full_rel else "ls"
            elif op in {"read", "read_file", "get", "cat"}:
                if not full_rel:
                    return {"ok": False, "message_nl": "Geef `path` op bij `read_file`."}
                fd_d, tmp_d = tempfile.mkstemp(prefix=".eva-smb-dl-", dir=str(self.mp_dir))
                os.close(fd_d)
                tmp_data = Path(tmp_d)
                os.chmod(tmp_data, 0o600)
                smb_cmd = f'get "{full_rel}" "{tmp_data}"'
            elif op in {"write", "write_file", "put", "save"}:
                if not full_rel:
                    return {"ok": False, "message_nl": "Geef `path` en `content` op bij `write_file`."}
                fd_u, tmp_u = tempfile.mkstemp(prefix=".eva-smb-ul-", dir=str(self.mp_dir))
                tmp_data = Path(tmp_u)
                os.chmod(tmp_data, 0o600)
                with os.fdopen(fd_u, "w", encoding="utf-8", newline="\n") as uf:
                    uf.write(str(params.get("content") or ""))
                p_dir, fname = str(Path(full_rel).parent).replace("\\", "/"), Path(full_rel).name
                if p_dir and p_dir != ".":
                    acc: list[str] = []
                    mkdirs = [f'mkdir "{"/".join(acc)}"' for seg in p_dir.split("/") if seg and not acc.append(seg)]
                    smb_cmd = "; ".join(mkdirs) + f'; cd "{p_dir}"; put "{tmp_data}" "{fname}"'
                else:
                    smb_cmd = f'put "{tmp_data}" "{fname}"'
            elif op == "mkdir" and full_rel:
                smb_cmd = f'mkdir "{full_rel}"'
            elif op in {"delete", "delete_file", "rm", "del"} and full_rel:
                smb_cmd = f'del "{full_rel}"'
            else:
                return {"ok": False, "message_nl": f"Onbekende of onvolledige SMB-operatie '{op}'."}
            proc = subprocess.run([smb_bin, unc, "-p", str(port), "-A", str(auth_path), "-c", smb_cmd], capture_output=True, text=True, timeout=14.0, check=False)  # noqa: S603
            raw_out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            if secret_val and len(secret_val) >= 3:
                raw_out = raw_out.replace(secret_val, "***")
            ok = proc.returncode == 0 or (op in {"write", "write_file", "put", "save"} and "putting file " in raw_out.lower())
            if not ok:
                return {"ok": False, "service_id": sid, "share": share, "message_nl": f"SMB `{op}` fout: {raw_out[:260]}"}
            if op in {"read", "read_file", "get", "cat"} and tmp_data and tmp_data.is_file():
                txt_r = tmp_data.read_text(encoding="utf-8", errors="replace")
                return {"ok": True, "service_id": sid, "share": share, "path": full_rel, "size_bytes": tmp_data.stat().st_size, "content": txt_r[:48_000], "summary_nl": f"`{full_rel}` gelezen van `{unc}`."}
            return {"ok": True, "service_id": sid, "share": share, "path": full_rel or "/", "listing": raw_out[-12_000:], "summary_nl": f"SMB `{op}` op `{unc}/{full_rel}` geslaagd."}
        finally:
            auth_path.unlink(missing_ok=True)
            if tmp_data is not None:
                tmp_data.unlink(missing_ok=True)

    def _exec_ssh_service(self, sid: str, cfg: dict[str, Any], operation: str, params: dict[str, Any]) -> dict[str, Any]:
        raw_url = str(cfg.get("base_url") or "").strip()
        parsed = urlsplit(raw_url if raw_url.lower().startswith(("ssh://", "sftp://")) else "ssh://" + raw_url)
        host, port = (parsed.hostname or "").strip(), parsed.port or 22
        user_raw, sec_raw = self._get_credentials(sid)
        user, secret_val = str(user_raw or parsed.username or "root").strip(), str(sec_raw or "").strip()
        if not host:
            return {"ok": False, "message_nl": "Ongeldig SSH-hostadres."}
        op, rel_p = (operation or "exec").strip().lower(), str(params.get("path") or "").strip()
        if op in {"read", "read_file", "cat"} and rel_p:
            remote_cmd = f"cat -- {shlex.quote(rel_p)}"
        elif op in {"write", "write_file"} and rel_p:
            b64_c = base64.b64encode(str(params.get("content") or "").encode("utf-8")).decode("ascii")
            remote_cmd = f"echo {b64_c} | base64 -d > {shlex.quote(rel_p)}"
        else:
            remote_cmd = str(params.get("command") or "uname -a").strip()
        env = dict(os.environ)
        argv = ["ssh", "-p", str(port), "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=6", f"{user}@{host}", remote_cmd]
        sshpass_bin = shutil.which("sshpass")
        if sshpass_bin and secret_val:
            env["SSHPASS"] = secret_val
            argv = [sshpass_bin, "-e", *argv]
        proc = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=14.0, check=False)  # noqa: S603
        out_s = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        if secret_val and len(secret_val) >= 3:
            out_s = out_s.replace(secret_val, "***")
        return {"ok": proc.returncode == 0, "service_id": sid, "stdout": out_s[-16_000:], "summary_nl": f"SSH `{op}` op `{user}@{host}`.", "message_nl": "" if proc.returncode == 0 else out_s[:240]}

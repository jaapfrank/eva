"""Sandboxed engineering workspace (`voer_systeem_en_engineering_uit`) with >11.5s continuation (< 170 LOC)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Mapping

from eva.data_paths import wizard_workspace
from eva.application.home_proprioception import is_safe_lan_ipv4
from eva.operations.mcp_plugins.common import (
    atomic_write_private_blob,
    ensure_private_dir,
    utc_now_iso,
    write_private_json,
)


class EngineeringRunnerMixin:
    runtime_root: Path
    mp_dir: Path
    services_file: Path
    creations_dir: Path
    creations_index_file: Path
    engineering_dir: Path
    _lock: threading.Lock
    _get_credentials: Any
    list_creations: Any
    start_task_entry: Any
    finish_task_entry: Any

    def _list_engineering_files(self) -> list[dict[str, Any]]:
        if not self.engineering_dir.is_dir():
            return []
        return [{"path": str(p.relative_to(self.engineering_dir)).replace("\\", "/"), "size_bytes": int(p.stat().st_size)} for p in sorted(self.engineering_dir.rglob("*")) if p.is_file() and not p.is_symlink() and not p.name.startswith(".")][:32]

    def _engineering_env_and_redactions(self) -> tuple[dict[str, str], list[str]]:
        """Build a secret-free execution environment (`/kluis` credentials never enter `os.environ`)."""
        secret_markers = ("TOKEN", "SECRET", "PASSWORD", "KEY", "AUTH", "DSN", "COOKIE", "SESSION")
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.upper().startswith("EVA_") and not any(s in k.upper() for s in secret_markers)
        }
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONNOUSERSITE"] = "1"
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["HOME"] = str(self.engineering_dir)
        vbin = str(Path(sys.executable).parent)
        cur_p = env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
        env["PATH"] = f"{vbin}{os.pathsep}{cur_p}" if vbin not in cur_p else cur_p
        return env, []

    @staticmethod
    def _resolve_container_sandbox() -> tuple[str | None, str]:
        """Return `(runtime_binary, image)` when container sandboxing (`docker` / `podman`) is enabled."""
        mode = os.environ.get("EVA_ENGINEERING_SANDBOX", "local").strip().lower()
        image = os.environ.get("EVA_ENGINEERING_CONTAINER_IMAGE", "").strip()
        if mode in {"local", "venv", "none", "0", "false"}:
            return None, ""
        candidates = ("docker", "podman") if mode == "auto" else ((mode,) if mode in {"docker", "podman"} else ())
        if mode == "auto" and not image:
            return None, ""
        eff_image = image or "python:3.12-slim"
        for cand in candidates:
            found = shutil.which(cand)
            if found:
                return found, eff_image
        return None, ""

    @staticmethod
    def _wrap_container_argv(*, runtime_bin: str, image: str, inner_argv: list[str], cwd: Path) -> list[str]:
        return [
            runtime_bin,
            "run",
            "--rm",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=128",
            "--memory=512m",
            "--user",
            "65534:65534",
            "-e",
            "HOME=/workspace",
            "-e",
            "PYTHONUNBUFFERED=1",
            "-v",
            f"{cwd.resolve()}:/workspace:rw",
            "-w",
            "/workspace",
            image,
            *inner_argv,
        ]

    def _run_engineering_with_live_continuation(self, *, argv: list[str], cwd: Path, label: str, clean_target: str = "", titel: str = "", script_name: str = "", sync_wait_s: float = 11.5, max_bg_s: float = 3600.0) -> dict[str, Any]:
        job_id = f"eng_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
        log_path = cwd / f".{job_id}.log"
        eng_env, reds = self._engineering_env_and_redactions()
        scrub = lambda t: re.sub("|".join(re.escape(s) for s in reds), "***GEHEIM***", t) if reds else t
        log_fh = open(log_path, "w+", encoding="utf-8", errors="replace")  # noqa: SIM115
        try:
            proc = subprocess.Popen(argv, cwd=str(cwd), env=eng_env, stdout=log_fh, stderr=subprocess.STDOUT, text=True)  # noqa: S603
        except FileNotFoundError:
            log_fh.close(); log_path.unlink(missing_ok=True)
            return {"ok": False, "message_nl": f"Tool `{label}` is niet geïnstalleerd."}
        try:
            rc = proc.wait(timeout=sync_wait_s)
        except subprocess.TimeoutExpired:
            log_fh.flush()
            partial = scrub(log_path.read_text(encoding="utf-8", errors="replace")[-3000:]) if log_path.is_file() else ""
            bg_tid = self.start_task_entry(prompt=titel or f"Engineering: {label}", channel="⚙️ Langlopende Build (tot 60m)", task_id=f"tsk_long_{job_id}")

            def _watch() -> None:
                t0, final_rc = time.monotonic(), None
                try:
                    while (time.monotonic() - t0) < max_bg_s:
                        try:
                            final_rc = proc.wait(timeout=1.5); break
                        except subprocess.TimeoutExpired:
                            log_fh.flush()
                    if final_rc is None:
                        proc.kill(); self.finish_task_entry(bg_tid, status="failed", outcome=f"`{label}` overschreed 60m."); return
                    log_fh.flush()
                    out_all = scrub(log_path.read_text(encoding="utf-8", errors="replace")) if log_path.is_file() else ""
                    pub_url = ""
                    if final_rc == 0 and clean_target and not clean_target.lower().endswith(".py"):
                        cand_bg = (cwd / clean_target).resolve()
                        if str(cand_bg).startswith(str(cwd.resolve())) and cand_bg.is_file() and not cand_bg.is_symlink():
                            pr_bg = self.handle_engineering_tool({"actie": "publiceer_bestand_naar_atelier", "doel_bestand_of_slug": clean_target, "titel": titel or clean_target, "code_of_commando": out_all.strip()[-240:]})
                            pub_url = str(pr_bg.get("download_url") or "") if pr_bg.get("ok") else ""
                    outcome_msg = f"Klaar én gepubliceerd op {pub_url}!" if pub_url else (out_all.strip().splitlines() or [label])[-1][:180]
                    self.finish_task_entry(bg_tid, status="completed" if final_rc == 0 else "failed", outcome=outcome_msg)
                finally:
                    log_fh.close(); log_path.unlink(missing_ok=True)

            threading.Thread(target=_watch, daemon=True, name=f"eva-{job_id}").start()
            return {"ok": True, "running_in_background": True, "job_id": job_id, "task_id": bg_tid, "script": script_name or label, "stdout": partial, "stderr": "", "workspace_files": self._list_engineering_files(), "summary_nl": f"`{label}` draait live op de achtergrond (tot 60m)."}
        finally:
            if proc.poll() is not None:
                log_fh.flush(); log_fh.close()
        out_txt = scrub(log_path.read_text(encoding="utf-8", errors="replace")) if log_path.is_file() else ""
        log_path.unlink(missing_ok=True)
        ok, pub = rc == 0, None
        if ok and clean_target and not clean_target.lower().endswith(".py"):
            cand = (cwd / clean_target).resolve()
            if str(cand).startswith(str(cwd.resolve())) and cand.is_file() and not cand.is_symlink():
                pr = self.handle_engineering_tool({"actie": "publiceer_bestand_naar_atelier", "doel_bestand_of_slug": clean_target, "titel": titel or clean_target, "code_of_commando": out_txt.strip()[-240:]})
                pub = pr if pr.get("ok") else None
        return {"ok": ok, "returncode": rc, "script": script_name or label, "stdout": out_txt[-12_000:], "stderr": "" if ok else out_txt[-4_000:], "workspace_files": self._list_engineering_files(), "published_artifact": pub, "summary_nl": f"`{script_name or label}` {'geslaagd' if ok else 'foutcode ' + str(rc)}."}

    @staticmethod
    def _tcp_ok(ip: str, port: int) -> bool:
        try:
            with socket.create_connection((ip, port), timeout=0.32):
                return True
        except OSError:
            return False

    def handle_engineering_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        actie, code_or_cmd = str(args.get("actie") or "ontdek_lan_usb_en_apparaten").strip().lower(), str(args.get("code_of_commando") or "")
        target_name, titel = str(args.get("doel_bestand_of_slug") or "").strip(), str(args.get("titel") or "").strip()
        eng_dir = ensure_private_dir(self.engineering_dir)
        if actie == "ontdek_lan_usb_en_apparaten":
            neighbors, ips = [], []
            if os.name != "nt" and shutil.which("ip"):
                for ln in (subprocess.run(["ip", "-4", "neigh", "show"], capture_output=True, text=True, timeout=2.0, check=False).stdout or "").splitlines():  # noqa: S603,S607
                    ps = ln.split()
                    if ps and is_safe_lan_ipv4(ps[0]) and "FAILED" not in ln:
                        neighbors.append({"ip": ps[0], "state": ps[-1]})
                        if ps[0] not in ips:
                            ips.append(ps[0])
            def _probe(ip: str) -> dict[str, Any] | None:
                pts = [p for p in (6053, 6052, 8123, 80) if self._tcp_ok(ip, p)]
                return {"ip": ip, "open_ports": pts, "kind_hint": "esphome_of_voice_pe" if 6053 in pts else "lan_apparaat"} if pts else None
            probed = [x for x in (ThreadPoolExecutor(max_workers=min(12, len(ips))).map(_probe, ips[:28]) if ips else []) if x]
            usb = [str(p) for pat in ("dev/ttyACM*", "dev/ttyUSB*") for p in sorted(Path("/").glob(pat))] if os.name != "nt" else []
            return {"ok": True, "summary_nl": f"{len(neighbors)} LAN-buren en {len(usb)} USB-poorten.", "esphome_and_lan_services": probed, "lan_arp_neighbors": neighbors[:32], "usb_serial_ports": usb, "workspace_dir": str(eng_dir), "workspace_files": self._list_engineering_files()}
        if actie == "draai_python_engineering":
            if not code_or_cmd.strip():
                return {"ok": False, "message_nl": "Geef Python 3 code op."}
            sf = re.sub(r"[^a-zA-Z0-9_.-]+", "_", target_name or "run_task.py").strip("._") or "run_task.py"
            sf = sf if sf.endswith(".py") else f"{sf}.py"
            sp = eng_dir / sf
            atomic_write_private_blob(sp, code_or_cmd.encode("utf-8"))
            rt_bin, rt_img = self._resolve_container_sandbox()
            if rt_bin:
                argv = self._wrap_container_argv(
                    runtime_bin=rt_bin,
                    image=rt_img,
                    inner_argv=["python3", "-I", f"/workspace/{sf}"],
                    cwd=eng_dir,
                )
                return self._run_engineering_with_live_continuation(argv=argv, cwd=eng_dir, label=sf, clean_target=target_name.strip().lstrip("/\\"), titel=titel, script_name=sf)
            blocked = [
                str((self.runtime_root / "secrets").resolve()),
                str((self.runtime_root / "private").resolve()),
                str(self.mp_dir.resolve()),
                "/var/lib/eva2-local/secrets",
                "/var/lib/eva2-local/private",
                "/var/lib/eva2-appliance",
                str(wizard_workspace(self.runtime_root).resolve()),
                "/.codex",
                "/.ssh",
            ]
            runner = (
                f"import os, runpy, sys\n_B = {blocked!r}\n_W = {str(eng_dir.resolve())!r}\n"
                "def _a(ev, args):\n"
                "    if ev in ('subprocess.Popen','os.system','os.exec','os.posix_spawn','os.fork'):\n"
                "        if args and any(x in str(args).lower() for x in ('sudo','pkexec','doas','runas')): raise PermissionError('Privilege-escalatie geweigerd')\n"
                "    if ev in ('open','os.listdir','os.scandir','os.remove','os.unlink','os.rename','os.replace') and args and isinstance(args[0], (str, bytes, os.PathLike)):\n"
                "        s = os.path.abspath(os.fsdecode(args[0])).replace('\\\\','/')\n"
                "        w = _W.replace('\\\\','/').rstrip('/')\n"
                "        if s == w or s.startswith(w + '/'): return\n"
                "        if any(b and (s == b.replace('\\\\','/') or s.startswith(b.replace('\\\\','/').rstrip('/') + '/') or '/.codex' in s or '/.ssh' in s or '/secrets' in s) for b in _B): raise PermissionError('Afgeschermd systeempad')\n"
                f"sys.addaudithook(_a)\nrunpy.run_path({str(sp)!r}, run_name='__main__')\n"
            )
            return self._run_engineering_with_live_continuation(argv=[sys.executable, "-I", "-c", runner], cwd=eng_dir, label=sf, clean_target=target_name.strip().lstrip("/\\"), titel=titel, script_name=sf)
        if actie == "draai_systeem_commando":
            raw_cmd = code_or_cmd.strip()
            if not raw_cmd:
                return {"ok": False, "message_nl": "Geef commando op."}
            if re.search(r"(?:^|[;&|()\s`])(?:sudo|su|pkexec|doas|runas)(?:\s|$)", raw_cmd, re.IGNORECASE):
                return {"ok": False, "message_nl": "Privilege-escalatie (`sudo`/`su`) is geweigerd in de code-sandbox."}
            norm_cmd = raw_cmd.replace("\\", "/").lower()
            forbidden_cmd_re = re.compile(
                r"(?:eva2-local|eva2-appliance|model-providers|installer-secrets|\.codex|\.ssh|"
                r"sessions\.private|vault-services|/secrets\b|/private\b|sec\*|priv\*)"
            )
            if forbidden_cmd_re.search(norm_cmd):
                return {"ok": False, "message_nl": "Toegang tot interne sleutel- of systeemmappen is geweigerd."}
            rt_bin, rt_img = self._resolve_container_sandbox()
            if rt_bin:
                argv = self._wrap_container_argv(
                    runtime_bin=rt_bin,
                    image=rt_img,
                    inner_argv=["/bin/sh", "-c", raw_cmd],
                    cwd=eng_dir,
                )
            else:
                argv = ["powershell.exe", "-NoProfile", "-Command", raw_cmd] if os.name == "nt" else [shutil.which("bash") or "/bin/bash", "-lc", raw_cmd]
            return self._run_engineering_with_live_continuation(argv=argv, cwd=eng_dir, label=f"bash: {raw_cmd.split()[0][:28]}", clean_target=target_name.strip().lstrip("/\\"), titel=titel)
        if actie == "publiceer_bestand_naar_atelier":
            cand = (eng_dir / target_name.lstrip("/\\")).resolve() if target_name else None
            if not cand or not str(cand).startswith(str(eng_dir.resolve())) or not cand.is_file() or cand.is_symlink():
                return {"ok": False, "message_nl": f"Bestand '{target_name}' niet gevonden.", "beschikbare_bestanden": self._list_engineering_files()}
            raw_b = cand.read_bytes()
            if len(raw_b) > 64 * 1024 * 1024:
                return {"ok": False, "message_nl": "Bestand > 64 MB."}
            slug = re.sub(r"[^a-z0-9-]+", "-", (titel or cand.stem).lower()).strip("-")[:56] or "engineering-output"
            slug = f"{slug}-bestand" if len(slug) < 3 else slug
            safe_f = re.sub(r"[^a-zA-Z0-9_.-]+", "_", cand.name)
            atomic_write_private_blob(ensure_private_dir(self.creations_dir / slug) / safe_f, raw_b)
            sha = hashlib.sha256(raw_b).hexdigest()
            mtype = {".html": "text/html; charset=utf-8", ".json": "application/json; charset=utf-8", ".csv": "text/csv; charset=utf-8", ".py": "text/x-python; charset=utf-8", ".txt": "text/plain; charset=utf-8", ".md": "text/markdown; charset=utf-8"}.get(cand.suffix.lower(), "application/octet-stream")
            entry = {"slug": slug, "titel": (titel or cand.name)[:120], "soort": "interactieve_webapp" if cand.suffix.lower() == ".html" else "engineering_artifact", "samenvatting": re.sub(r"\s+", " ", code_or_cmd.strip())[:260] or safe_f, "filename": safe_f, "media_type": mtype, "url": f"/creaties/{slug}", "download_url": f"/creaties/{slug}?download=1", "size_bytes": len(raw_b), "sha256": sha, "updated_at": utc_now_iso(), "hidden_on_stage": cand.suffix.lower() != ".html"}
            with self._lock:
                write_private_json(self.creations_index_file, {"creations": [entry, *[c for c in self.list_creations(include_hidden=True) if c.get("slug") != slug]][:16]})
            return {"ok": True, "slug": slug, "filename": safe_f, "size_bytes": len(raw_b), "sha256": sha, "live_url": f"/creaties/{slug}", "download_url": f"/creaties/{slug}?download=1", "summary_nl": f"`{safe_f}` gepubliceerd op `/creaties/{slug}?download=1`."}
        return {"ok": False, "message_nl": f"Onbekende engineering-actie: {actie}"}

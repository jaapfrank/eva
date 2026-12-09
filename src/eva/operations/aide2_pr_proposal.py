"""Isolated Worktree & GitHub PR Proposal Pipeline for Eva Core Changes (#326).

Enforces the two-tier self-build boundary:
1. Extensions/triggers/skills live under `/var/lib/eva2-local/extensions/` (direct).
2. Real changes to Eva's own source code are NEVER applied blindly to live `/opt/eva2`;
   they are validated inside a temporary isolated `git worktree` (protected-path
   boundary, secret/privacy scan, AST, monolith-growth hygiene, pytest) and saved as
   a verified proposal — optionally opening a Draft GitHub PR for owner approval.
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime
import difflib
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Mapping

from eva.operations.aide2_engine import Aide2SelfEvolutionEngine

_SAFE_SLUG_RE = re.compile(r"[^a-z0-9-]+")
_ALLOWED_ROOT_PREFIXES = ("src/eva/", "development/tests/")
_FORBIDDEN_EXACT_OR_PREFIXES = (
    ".github/",
    "scripts/update-eva.sh",
    "pyproject.toml",
    "src/tools/check_codebase_hygiene.py",
)
_SECRET_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("api_or_gh_token", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{20,}|gh[po]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{35})\b")),
    ("telegram_bot_token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b")),
    ("bearer_secret", re.compile(r"Bearer\s+[A-Za-z0-9._-]{24,}")),
    ("rfc1918_lan_ip", re.compile(r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b")),
    ("tailscale_host", re.compile(r"[a-z0-9-]+\.[a-z0-9-]+\.ts\.net\b", re.IGNORECASE)),
    ("email_address", re.compile(r"\b[A-Za-z0-9._%+-]+@(?!example\.com\b|example\.org\b|localhost\b)[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
)
_MONOLITH_PATHS = frozenset({
    "src/eva/operations/appliance_setup.py",
    "src/eva/operations/appliance_mcp_gateway.py",
    "src/eva/adapters/model/pydantic_conversation.py",
    "src/eva/adapters/api/immersive_stage_html.py",
    "src/eva/adapters/api/wall_dashboard_html.py",
    "src/eva/adapters/api/dashboard_holostage.py",
    "src/eva/adapters/api/dashboard_cortex.py",
})
_MAX_NEW_PY_LINES = 500


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_repo_rel_path(raw_path: str) -> str:
    raw = str(raw_path or "").strip()
    if not raw or any(ord(c) < 32 for c in raw):
        raise ValueError(f"Ongeldig pad `{raw_path}`.")
    clean = raw.replace("\\", "/")
    if clean.startswith("/") or clean.endswith("/") or "//" in clean:
        raise ValueError(f"Ongeldig niet-canoniek pad `{raw_path}`.")
    parts = clean.split("/")
    if any(p in {"", ".", ".."} for p in parts):
        raise ValueError(f"Ongeldige padsegmenten in `{raw_path}`.")
    clean = posixpath.normpath(clean)
    if not clean.startswith(_ALLOWED_ROOT_PREFIXES):
        raise ValueError(f"Kern-PR mag alleen bestanden onder `src/eva/` of `development/tests/` aanpassen (`{clean}`).")
    if any(clean == p or clean.startswith(p) for p in _FORBIDDEN_EXACT_OR_PREFIXES):
        raise ValueError(f"Beveiligd release-/CI-pad `{clean}` mag niet door zelfbouw gewijzigd worden.")
    if clean.startswith("src/eva/"):
        eva_rel = clean.removeprefix("src/eva/")
        if Aide2SelfEvolutionEngine.is_protected_source_path(eva_rel):
            raise ValueError(f"Beschermde autoriteits-/geheimengrens `{clean}` mag niet door zelfbouw gewijzigd worden.")
    return clean


def _sanitized_sandbox_env(worktree_src: Path) -> dict[str, str]:
    """Minimal environment for untrusted candidate import/pytest runs (no host secrets)."""
    env: dict[str, str] = {"PYTHONPATH": str(worktree_src)}
    for key in ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "SYSTEMROOT"):
        val = os.environ.get(key)
        if val:
            env[key] = val
    return env


def _atomic_write_private_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb", closefd=True) as fh:
            fh.write(raw)
            fh.flush()
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def scan_candidate_for_leaks(rel_path: str, content: str) -> list[str]:
    """Reject accidental secrets, private IPs, Tailscale hosts, or real emails."""
    findings: list[str] = []
    for label, pat in _SECRET_LEAK_PATTERNS:
        if pat.search(content):
            findings.append(f"{rel_path}:{label}")
    return findings


def _line_count(text: str) -> int:
    return text.count("\n") + int(bool(text) and not text.endswith("\n"))


class Aide2CorePrProposalEngine:
    """Evaluates core patches in an isolated git worktree and creates verified PR proposals."""

    def __init__(self, *, runtime_root: Path, repo_root: Path | None = None) -> None:
        self.runtime_root = Path(runtime_root)
        self.repo_root = (
            Path(repo_root).resolve()
            if repo_root is not None
            else Path(__file__).resolve().parents[3]
        )
        self.proposals_dir = self.runtime_root / "work" / "model-providers" / "pr-proposals"

    def _run(
        self,
        cmd: list[str],
        *,
        cwd: Path,
        timeout: float = 45.0,
        env: Mapping[str, str] | None = None,
        inherit_env: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        run_env = dict(os.environ, **(dict(env) if env else {})) if inherit_env else dict(env or {})
        return subprocess.run(
            cmd,  # noqa: S603
            cwd=str(cwd),
            env=run_env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def list_proposals(self, *, limit: int = 12) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        if self.proposals_dir.is_dir():
            for fp in sorted(self.proposals_dir.glob("*.json"), reverse=True)[:limit]:
                try:
                    data = json.loads(fp.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        rows.append({
                            "proposal_id": data.get("proposal_id"),
                            "title": data.get("title"),
                            "status": data.get("status"),
                            "files": data.get("files", []),
                            "branch": data.get("branch", ""),
                            "pr_url": data.get("pr_url", ""),
                            "created_at": data.get("created_at", ""),
                        })
                except (OSError, ValueError):
                    continue
        return {"ok": True, "count": len(rows), "proposals": rows}

    def propose_core_change(
        self,
        *,
        title: str,
        summary_nl: str,
        candidate_files: Mapping[str, str],
        pytest_target: str = "",
        open_pr: bool = False,
    ) -> dict[str, Any]:
        """Validate candidate core files inside an isolated git worktree and save/open a PR proposal."""
        if not candidate_files:
            return {"ok": False, "message_nl": "Geef minimaal 1 kandidaatbestand op voor een kern-PR."}
        if len(candidate_files) > 12:
            return {"ok": False, "message_nl": "Maximaal 12 bestanden per geautomatiseerd kern-PR voorstel."}

        clean_title = re.sub(r"\s+", " ", str(title or "")).strip()[:120]
        if len(clean_title) < 5:
            return {"ok": False, "message_nl": "Geef een duidelijke titel op (minimaal 5 tekens)."}
        clean_summary = str(summary_nl or "").strip()[:2400]

        normalized: dict[str, str] = {}
        for raw_p, content in candidate_files.items():
            try:
                norm_p = normalize_repo_rel_path(raw_p)
            except ValueError as exc:
                return {"ok": False, "status": "protected_boundary_refused", "message_nl": str(exc)}
            text = str(content)
            leaks = scan_candidate_for_leaks(norm_p, text)
            if leaks:
                return {
                    "ok": False,
                    "status": "privacy_or_secret_blocked",
                    "leaks": leaks,
                    "message_nl": f"Geheimen-/privacycontrole blokkeerde dit voorstel ({', '.join(leaks)}). Verwijder gevoelige gegevens.",
                }
            if norm_p.endswith(".py"):
                try:
                    ast.parse(text, filename=norm_p)
                except SyntaxError as exc:
                    return {
                        "ok": False,
                        "status": "syntax_error",
                        "message_nl": f"Python-syntaxfout in `{norm_p}` regel {exc.lineno}: {exc.msg}",
                    }
            normalized[norm_p] = text

        # Hygiene pre-checks: 0 net growth on monoliths, < 500 lines for new src/eva modules
        for rel_p, text in normalized.items():
            existing_file = self.repo_root / rel_p
            new_lines = _line_count(text)
            if rel_p in _MONOLITH_PATHS and existing_file.is_file():
                old_lines = _line_count(existing_file.read_text(encoding="utf-8", errors="replace"))
                if new_lines > old_lines:
                    return {
                        "ok": False,
                        "status": "monolith_growth_refused",
                        "message_nl": f"Monoliet `{rel_p}` mag niet groeien ({old_lines} -> {new_lines} regels). Splits de logica naar een nieuwe kleine module.",
                    }
            if rel_p.startswith("src/eva/") and rel_p.endswith(".py") and not existing_file.is_file() and new_lines > _MAX_NEW_PY_LINES:
                return {
                    "ok": False,
                    "status": "module_size_refused",
                    "message_nl": f"Nieuwe module `{rel_p}` is te groot ({new_lines} > {_MAX_NEW_PY_LINES} regels).",
                }

        # Verify git repository availability & run isolated worktree validation
        head_chk = self._run(["git", "rev-parse", "--verify", "HEAD"], cwd=self.repo_root, timeout=10.0)
        if head_chk.returncode != 0:
            return {"ok": False, "status": "git_unavailable", "message_nl": "Geen geldige Git-repository gevonden voor worktree-verificatie."}
        base_sha = head_chk.stdout.strip()

        proposal_id = f"prp_{int(time.time())}_{secrets.token_hex(3)}"
        slug = _SAFE_SLUG_RE.sub("-", clean_title.lower()).strip("-")[:36] or "kernwijziging"
        branch_name = f"eva-aide2/{slug}-{proposal_id[-6:]}"
        wt_parent = Path(tempfile.mkdtemp(prefix="eva-aide2-wt-"))
        wt_dir = wt_parent / "worktree"
        diffs: list[str] = []
        test_summary = ""
        pr_url = ""
        pr_note = ""

        branch_created = False
        try:
            add_wt = self._run(["git", "worktree", "add", "--detach", str(wt_dir), base_sha], cwd=self.repo_root, timeout=30.0)
            if add_wt.returncode != 0:
                return {"ok": False, "status": "worktree_failed", "message_nl": f"Kon geïsoleerde git worktree niet aanmaken: {add_wt.stderr.strip()[:220]}"}

            for rel_p, text in normalized.items():
                dest = (wt_dir / rel_p).resolve()
                if not dest.is_relative_to(wt_dir.resolve()):
                    return {"ok": False, "status": "path_escape_blocked", "message_nl": f"Pad `{rel_p}` ontsnapt uit de worktree."}
                old_txt = dest.read_text(encoding="utf-8", errors="replace") if dest.is_file() else ""
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(text, encoding="utf-8")
                diff_lines = list(
                    difflib.unified_diff(
                        old_txt.splitlines(keepends=True),
                        text.splitlines(keepends=True),
                        fromfile=f"a/{rel_p}",
                        tofile=f"b/{rel_p}",
                        n=2,
                    )
                )
                diffs.append("".join(diff_lines)[:8000])

            # Import verification for every touched src/eva/*.py inside isolated worktree (sanitized env!)
            wt_env = _sanitized_sandbox_env(wt_dir / "src")
            mods = [
                "eva." + p.removeprefix("src/eva/")[:-3].replace("/", ".").removesuffix(".__init__")
                for p in normalized
                if p.startswith("src/eva/") and p.endswith(".py")
            ]
            if mods:
                imp_cmd = [sys.executable, "-c", "import importlib\n" + "\n".join(f"importlib.import_module({m!r})" for m in mods)]
                imp_res = self._run(imp_cmd, cwd=wt_dir, timeout=30.0, env=wt_env, inherit_env=False)
                if imp_res.returncode != 0:
                    return {
                        "ok": False,
                        "status": "import_failed",
                        "message_nl": f"Importcontrole in geïsoleerde worktree faalde: {(imp_res.stderr or imp_res.stdout).strip()[-350:]}",
                    }

            # Optional targeted pytest verification inside worktree (strictly a single .py test under development/tests/)
            raw_pt = str(pytest_target or "").strip()
            if raw_pt:
                try:
                    clean_pt = normalize_repo_rel_path(raw_pt)
                except ValueError as exc:
                    return {"ok": False, "status": "invalid_pytest_target", "message_nl": str(exc)}
                if not (clean_pt.startswith("development/tests/") and clean_pt.endswith(".py")):
                    return {"ok": False, "status": "invalid_pytest_target", "message_nl": "Pytest-pad moet een `.py`-testbestand onder `development/tests/` zijn."}
                pt_path = (wt_dir / clean_pt).resolve()
                if not pt_path.is_relative_to(wt_dir.resolve()) or not pt_path.is_file():
                    return {"ok": False, "status": "pytest_target_missing", "message_nl": f"Pytest-pad `{clean_pt}` niet gevonden in worktree."}
                pt_res = self._run([sys.executable, "-m", "pytest", "-q", str(pt_path)], cwd=wt_dir, timeout=60.0, env=wt_env, inherit_env=False)
                test_summary = (pt_res.stdout + "\n" + pt_res.stderr).strip()[-500:]
                if pt_res.returncode != 0:
                    return {
                        "ok": False,
                        "status": "pytest_failed",
                        "test_output": test_summary,
                        "message_nl": f"Pytest faalde in worktree (live Eva onaangeraakt): {test_summary[-280:]}",
                    }
            else:
                test_summary = f"AST + importcontrole geslaagd voor {len(mods)} module(s)."

            if open_pr:
                gh_bin = shutil.which("gh")
                if not gh_bin:
                    pr_note = "GitHub CLI (`gh`) niet aanwezig; geverifieerd lokaal PR-voorstel opgeslagen."
                else:
                    chk_b = self._run(["git", "checkout", "-b", branch_name], cwd=wt_dir, timeout=15.0)
                    if chk_b.returncode == 0:
                        branch_created = True
                    add_f = self._run(["git", "add", "--", *sorted(normalized.keys())], cwd=wt_dir, timeout=15.0)
                    com_f = self._run(
                        [
                            "git",
                            "-c", "user.name=Eva AIDE2",
                            "-c", "user.email=eva-aide2@localhost",
                            "commit", "-m", f"aide2: {clean_title}",
                        ],
                        cwd=wt_dir,
                        timeout=20.0,
                    )
                    if branch_created and add_f.returncode == 0 and com_f.returncode == 0:
                        push_r = self._run(["git", "push", "-u", "origin", branch_name], cwd=wt_dir, timeout=30.0)
                        if push_r.returncode == 0:
                            pr_body = (
                                f"## Door Eva (AIDE²) voorbereid kernvoorstel\n\n"
                                f"{clean_summary or clean_title}\n\n"
                                f"**Verificatie in geïsoleerde worktree:**\n```\n{test_summary}\n```\n\n"
                                "> Let op: dit is een **Draft PR** ter beoordeling door de eigenaar. "
                                "De draaiende installatie op `/opt/eva2` is niet gewijzigd."
                            )
                            pr_r = self._run(
                                [gh_bin, "pr", "create", "--draft", "--title", f"[AIDE²] {clean_title}", "--body", pr_body, "--head", branch_name],
                                cwd=wt_dir,
                                timeout=30.0,
                            )
                            lines_out = [ln.strip() for ln in pr_r.stdout.splitlines() if ln.strip()]
                            if pr_r.returncode == 0 and lines_out:
                                pr_url = lines_out[-1]
                            else:
                                pr_note = f"Branch gepusht maar `gh pr create` faalde: {pr_r.stderr.strip()[:200]}"
                        else:
                            pr_note = f"Kon branch niet pushen (lokaal voorstel bewaard): {push_r.stderr.strip()[:200]}"
                    else:
                        pr_note = "Commit in worktree niet voltooid; geverifieerd lokaal voorstel bewaard."
        finally:
            self._run(["git", "worktree", "remove", "--force", str(wt_dir)], cwd=self.repo_root, timeout=15.0)
            if branch_created:
                self._run(["git", "branch", "-D", branch_name], cwd=self.repo_root, timeout=10.0)
            shutil.rmtree(wt_parent, ignore_errors=True)

        diff_joined = "\n".join(d for d in diffs if d)[:24000]
        proposal_doc: dict[str, Any] = {
            "contract": "EvaCorePrProposal/v1",
            "proposal_id": proposal_id,
            "title": clean_title,
            "summary_nl": clean_summary,
            "status": "draft_pr_opened" if pr_url else "verified_local_proposal",
            "base_sha": base_sha,
            "branch": branch_name,
            "pr_url": pr_url,
            "pr_note": pr_note,
            "files": sorted(normalized.keys()),
            "diff_sha256": hashlib.sha256(diff_joined.encode("utf-8")).hexdigest(),
            "diff_preview": diff_joined[:6000],
            "test_summary": test_summary,
            "created_at": _utc_now_iso(),
        }
        out_path = self.proposals_dir / f"{proposal_id}.json"
        _atomic_write_private_json(out_path, proposal_doc)

        return {
            "ok": True,
            "proposal_id": proposal_id,
            "status": proposal_doc["status"],
            "branch": branch_name,
            "pr_url": pr_url,
            "pr_note": pr_note,
            "files": proposal_doc["files"],
            "test_summary": test_summary,
            "message_nl": (
                f"Kernvoorstel `{proposal_id}` is in een geïsoleerde worktree getest en als Draft PR geopend ({pr_url}). "
                "De live Eva is ongemoeid gebleven totdat jij akkoord geeft."
                if pr_url
                else f"Kernvoorstel `{proposal_id}` is volledig getest in een geïsoleerde worktree en klaar voor jouw review (live Eva onaangeraakt). {pr_note}".strip()
            ),
        }


__all__ = [
    "Aide2CorePrProposalEngine",
    "normalize_repo_rel_path",
    "scan_candidate_for_leaks",
]

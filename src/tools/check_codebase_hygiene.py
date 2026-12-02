"""Mechanical CI bloat-ratchet & codebase hygiene guard (#80).

Enforces three hard rules on every PR so the codebase can only shrink and stay modular:
  1. Monolith ceiling ratchet: none of the 7 known oversized files may grow by even +1 line.
  2. New module hygiene: any newly added `src/eva/**/*.py` file in a PR must be <= 500 lines
     and transitively reachable via AST imports from at least one live entrypoint.
  3. Duplicate connector cap: distinct files calling HA `/api/states|/api/services` or
     `api.telegram.org` may never exceed their current ceilings (only decrease as refactored).
"""

from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import subprocess
import sys

MONOLITH_LINE_CEILINGS: dict[str, int] = {
    "src/eva/operations/appliance_setup.py": 10427,
    "src/eva/adapters/api/immersive_stage_html.py": 8702,
    "src/eva/operations/appliance_mcp_gateway.py": 6509,
    "src/eva/adapters/model/pydantic_conversation.py": 5235,
    "src/eva/adapters/api/dashboard_holostage.py": 4187,
    "src/eva/adapters/api/dashboard_cortex.py": 3361,
    "src/eva/adapters/api/wall_dashboard_html.py": 2669,
}

MAX_NEW_MODULE_LINES = 500
MAX_HA_CALLER_FILES = 14
MAX_TELEGRAM_CALLER_FILES = 4

LIVE_ENTRYPOINTS: tuple[str, ...] = (
    "eva.bootstrap.runtime",
    "eva.bootstrap.appliance_wizard_cli",
    "eva.bootstrap.delegated_work_service",
    "eva.bootstrap.telegram_ingress",
    "eva.bootstrap.appliance_mcp_gateway_cli",
    "eva.operations.model_credentials",
)


def _line_count(path: Path) -> int:
    with path.open("rb") as fh:
        return sum(1 for _ in fh)


def _compute_reachable_eva_modules(repo_root: Path) -> tuple[dict[str, Path], set[str]]:
    eva_root = repo_root / "src" / "eva"
    mod_to_path: dict[str, Path] = {}
    for p in eva_root.rglob("*.py"):
        if "__pycache__" in p.parts:
            continue
        parts = list(p.relative_to(eva_root).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        mod = "eva" + ("." + ".".join(parts) if parts else "")
        mod_to_path[mod] = p

    def imports_of(path: Path, mod_name: str) -> set[str]:
        found: set[str] = set()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
        except SyntaxError:
            return found
        pkg_parts = mod_name.split(".")
        if path.name != "__init__.py":
            pkg_parts = pkg_parts[:-1]
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("eva"):
                        found.add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    base = pkg_parts[: max(0, len(pkg_parts) - (node.level - 1))]
                    target = ".".join(base + (node.module.split(".") if node.module else []))
                else:
                    target = node.module or ""
                if target.startswith("eva"):
                    found.add(target)
                    for alias in node.names:
                        if alias.name != "*":
                            cand = f"{target}.{alias.name}"
                            if cand in mod_to_path:
                                found.add(cand)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                val = node.value.strip()
                if val.startswith("eva.") and val in mod_to_path:
                    found.add(val)
        expanded: set[str] = set()
        for imp in found:
            parts = imp.split(".")
            for i in range(1, len(parts) + 1):
                sub = ".".join(parts[:i])
                if sub in mod_to_path:
                    expanded.add(sub)
        return expanded

    visited: set[str] = set()
    queue = [ep for ep in LIVE_ENTRYPOINTS if ep in mod_to_path]
    while queue:
        cur = queue.pop()
        if cur in visited or cur not in mod_to_path:
            continue
        visited.add(cur)
        parts = cur.split(".")
        for i in range(1, len(parts)):
            parent = ".".join(parts[:i])
            if parent in mod_to_path and parent not in visited:
                queue.append(parent)
        for nxt in imports_of(mod_to_path[cur], cur):
            if nxt not in visited:
                queue.append(nxt)
    return mod_to_path, visited


def _added_eva_files(repo_root: Path, base_ref: str) -> list[str]:
    if not base_ref:
        return []
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--name-only", "--diff-filter=A", f"origin/{base_ref}...HEAD", "--", "src/eva/*.py", "src/eva/**/*.py"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip().endswith(".py")]


def check_hygiene(repo_root: Path, *, base_ref: str = "") -> list[str]:
    errors: list[str] = []

    # 1. Monolith ceiling ratchet
    for rel, max_lines in MONOLITH_LINE_CEILINGS.items():
        p = repo_root / rel
        if p.is_file():
            actual = _line_count(p)
            if actual > max_lines:
                errors.append(
                    f"Monolith bloat blocked: {rel} grew to {actual} lines (ceiling {max_lines}; split or delete code instead!)."
                )

    # 2. Duplicate HA & Telegram caller count ceilings
    eva_root = repo_root / "src" / "eva"
    if eva_root.is_dir():
        ha_callers = 0
        tg_callers = 0
        ha_rx = re.compile(r"/api/(states|services)")
        for p in eva_root.rglob("*.py"):
            if "__pycache__" in p.parts:
                continue
            txt = p.read_text(encoding="utf-8", errors="ignore")
            if ha_rx.search(txt):
                ha_callers += 1
            if "api.telegram.org" in txt:
                tg_callers += 1
        if ha_callers > MAX_HA_CALLER_FILES:
            errors.append(
                f"Duplicate HA HTTP callers increased: {ha_callers} files > ceiling {MAX_HA_CALLER_FILES}."
            )
        if tg_callers > MAX_TELEGRAM_CALLER_FILES:
            errors.append(
                f"Duplicate Telegram API callers increased: {tg_callers} files > ceiling {MAX_TELEGRAM_CALLER_FILES}."
            )

    # 3. Newly added src/eva modules: <= 500 lines & live-reachable
    added = _added_eva_files(repo_root, base_ref)
    if added:
        mod_to_path, reachable = _compute_reachable_eva_modules(repo_root)
        path_to_mod = {p.resolve(): m for m, p in mod_to_path.items()}
        for rel in added:
            p = (repo_root / rel).resolve()
            if not p.is_file():
                continue
            actual = _line_count(p)
            if actual > MAX_NEW_MODULE_LINES:
                errors.append(
                    f"New module too large: {rel} has {actual} lines (max {MAX_NEW_MODULE_LINES})."
                )
            mod = path_to_mod.get(p)
            if mod and mod not in reachable:
                errors.append(
                    f"New unreachable dead module in src/eva: {rel} ({mod}) is not imported by any live service entrypoint."
                )

    return errors


def main() -> int:
    repo_root = Path.cwd()
    base_ref = os.environ.get("BASE_REF", "") if os.environ.get("EVENT_NAME") == "pull_request" else ""
    errors = check_hygiene(repo_root, base_ref=base_ref)
    if errors:
        print(f"ERROR: Codebase hygiene ratchet failed ({len(errors)} violation(s)):")
        for err in errors:
            print(f"  - {err}")
        return 1
    print("Codebase hygiene & monolith bloat-ratchet check passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

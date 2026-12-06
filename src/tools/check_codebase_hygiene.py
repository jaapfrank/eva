"""Git-tree-based size and reachability checks for Eva's CI (#80)."""

from __future__ import annotations

import argparse
import ast
from importlib.util import resolve_name
from pathlib import Path
import subprocess
import sys

MONOLITHS = (
    "src/eva/operations/appliance_setup.py",
    "src/eva/operations/appliance_mcp_gateway.py",
    "src/eva/adapters/model/pydantic_conversation.py",
    "src/eva/adapters/api/immersive_stage_html.py",
    "src/eva/adapters/api/wall_dashboard_html.py",
    "src/eva/adapters/api/dashboard_holostage.py",
    "src/eva/adapters/api/dashboard_cortex.py",
)
MAX_NEW_MODULE_LINES = 500
# Appliance services plus optional packaged transports. More entrypoints can be
# added as they're verified. The graph cannot prove a module is unused.
ENTRYPOINTS = (
    "eva.bootstrap.runtime",
    "eva.bootstrap.appliance_wizard_cli",
    "eva.bootstrap.compose_appliance",
    # Loaded by the Alembic environment and 4D revision, outside this import graph.
    "eva.operations.migration_admission",
    "eva.bootstrap.delegated_work_service",
    "eva.bootstrap.telegram_ingress",
    "eva.bootstrap.appliance_mcp_gateway_cli",
    "eva.operations.model_credentials",
    "eva.operations.browser_session",
    "eva.operations.local_face_identity_bridge",
    "eva.voice_service.server",
)
CONNECTOR_MARKERS = {
    "Home Assistant": r"/api/(states|services)",
    "Telegram": r"api\.telegram\.org",
}


def _git(repo: Path, *args: str, allow_no_match: bool = False) -> bytes:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)
    if result.returncode != 0 and not (result.returncode == 1 and allow_no_match):
        raise ValueError(f"Git {args[0]} failed: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout


def _commit(repo: Path, revision: str) -> str:
    return _git(repo, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}").decode().strip()


def _files(repo: Path, commit: str) -> set[str]:
    return {
        name for name in _git(repo, "ls-tree", "-r", "--name-only", "-z", commit, "--", "src/eva").decode().split("\0")
        if name.endswith(".py")
    }


def _blob(repo: Path, commit: str, name: str) -> bytes:
    return _git(repo, "show", f"{commit}:{name}")


def _line_count(source: bytes) -> int:
    return source.count(b"\n") + int(bool(source) and not source.endswith(b"\n"))


def _module(path: str) -> str:
    name = path.removeprefix("src/").removesuffix(".py").replace("/", ".")
    return name.removesuffix(".__init__")


def _imports(source: bytes, module: str, *, is_package: bool) -> set[str]:
    package = module if is_package else module.rpartition(".")[0]
    targets: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            targets.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            target = node.module or ""
            if node.level:
                target = resolve_name("." * node.level + target, package)
            targets.add(target)
            targets.update(f"{target}.{alias.name}" for alias in node.names if alias.name != "*")
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
            fn, value = node.func, node.args[0].value
            if isinstance(value, str) and (
                (isinstance(fn, ast.Name) and fn.id in {"__import__", "import_module"})
                or (isinstance(fn, ast.Attribute) and fn.attr == "import_module"
                    and isinstance(fn.value, ast.Name) and fn.value.id == "importlib")
            ):
                targets.add(value)
    return targets


def _reachable(repo: Path, head: str, paths: set[str]) -> set[str]:
    modules = {_module(path): path for path in paths}
    seen: set[str] = set()
    queue: list[str] = list(ENTRYPOINTS)
    while queue:
        name = queue.pop()
        if name in seen:
            continue
        seen.add(name)
        parent, _, _ = name.rpartition(".")
        if parent.startswith("eva"):
            queue.append(parent)
        path = modules.get(name)
        if path is not None:
            targets = _imports(_blob(repo, head, path), name, is_package=path.endswith("/__init__.py"))
            queue.extend(target for target in targets if target == "eva" or target.startswith("eva."))
    return seen


def check(repo: Path, base: str, head: str = "HEAD") -> tuple[list[str], list[str]]:
    """Compare committed trees, not a local working copy or a mutable remote branch."""
    base_sha, head_sha = _commit(repo, base), _commit(repo, head)
    base_files, head_files = _files(repo, base_sha), _files(repo, head_sha)
    errors: list[str] = []
    warnings: list[str] = []
    for path in MONOLITHS:
        if path in base_files and path in head_files:
            before, after = (_line_count(_blob(repo, sha, path)) for sha in (base_sha, head_sha))
            if after > before:
                errors.append(f"{path}: monolith grew by {after - before} lines ({before} -> {after})")

    for label, marker in CONNECTOR_MARKERS.items():
        counts = [
            len(_git(repo, "grep", "-l", "-z", "-E", marker, sha, "--", ":(glob)src/eva/**/*.py",
                     allow_no_match=True).split(b"\0")) - 1
            for sha in (base_sha, head_sha)
        ]
        if counts[1] > counts[0]:
            errors.append(f"{label} endpoint references increased in Python files ({counts[0]} -> {counts[1]})")

    added = head_files - base_files
    if added:
        seen = _reachable(repo, head_sha, head_files)
        for path in sorted(added):
            lines = _line_count(_blob(repo, head_sha, path))
            if lines > MAX_NEW_MODULE_LINES:
                errors.append(f"{path}: new module has {lines} lines (limit {MAX_NEW_MODULE_LINES})")
            if _module(path) not in seen:
                warnings.append(f"{path}: no static import route from known entrypoints; verify dynamic registration")
    return errors, warnings


def _annotation(level: str, message: str) -> None:
    encoded = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::{level}::{encoded}")


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, help="Git commit to compare against")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    cfg = parser.parse_args(args)
    try:
        errors, warnings = check(cfg.repo, cfg.base, cfg.head)
    except (ValueError, SyntaxError, ImportError) as error:
        print(f"Code hygiene could not run: {error}", file=sys.stderr)
        return 2
    for message in warnings:
        _annotation("warning", message)
    for message in errors:
        _annotation("error", message)
    if not errors:
        print("Code hygiene passed.")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())

"""Run source checks against the candidate tree, without inheriting the live patch loader."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import subprocess
import sys


def validation_env(root: Path) -> dict[str, str]:
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR") if k in os.environ}
    return {**env, "PYTHONPATH": str(root), "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}


def validate(root: Path, repo: Path, names: list[str], code: str, target: str) -> tuple[int, int, str | None]:
    passed = 0
    commands = []
    imports = (
        "import importlib, pathlib\n"
        f"for name in {names!r}:\n"
        "    mod = importlib.import_module(name)\n"
        "    assert pathlib.Path(mod.__file__).resolve().is_relative_to(pathlib.Path.cwd() / 'eva'), name\n"
    )
    if code.strip():
        try:
            body = ast.parse(code).body
        except SyntaxError as exc:
            return 0, 1, f"Ongeldige Python-test op regel {exc.lineno}: {exc.msg}"
        if any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test_") for n in body):
            path = root / "test_candidate.py"
            path.write_text(code, encoding="utf-8")
            commands.append(["-m", "pytest", "-q", "-p", "no:cacheprovider", str(path)])
        elif any(isinstance(n, ast.Assert) for n in body):
            imports += code + "\n"
        else:
            return 0, 1, "Geef een uitvoerbare assert op hoofdniveau of een test_ functie."
    if target:
        path = (repo / target).resolve()
        if not path.is_relative_to(repo / "development/tests") or not path.is_file() or path.suffix != ".py":
            return 0, 1, "Gebruik één bestaand pytest-bestand onder development/tests/."
        commands.append(["-m", "pytest", "-q", "-p", "no:cacheprovider", "--import-mode=importlib", str(path)])
    for args in [["-c", imports], *commands]:
        try:
            proc = subprocess.run([sys.executable, *args], cwd=root, env=validation_env(root),
                                  capture_output=True, text=True, timeout=25 if args[0] == "-c" else 45)
        except subprocess.TimeoutExpired:
            return passed, 1, "Proef duurde te lang."
        if proc.returncode:
            error = (proc.stderr or proc.stdout or "Validatie mislukt").strip()[-400:]
            if "ModuleNotFoundError" in error:
                error += " Importeer met eva. voor het modulepad."
            return passed, 1, error
        passed += 1
    return passed, 0, None

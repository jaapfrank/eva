"""Independent, fail-closed checks for an AIDE² worktree. No install or live state."""
from __future__ import annotations

import ast
from difflib import SequenceMatcher
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
from typing import Any, Callable
from xml.etree import ElementTree

from eva.operations.aide2_validation import validation_env

INTEGRATION = "development/tests/application/test_reassessment_boundaries.py"
PREFERENCE = "development/tests/application/test_preference_policy.py"
LEAN = ("development/tests/operations/test_wyoming_voice_pe.py"
        "::test_lean4_golden_vectors_and_native_rust_bridge_equivalence")
GOLDEN = "native/eva-policy-lean/golden_vectors.json"
REHEARSAL = "development/tools/rehearse_compose_update.py"
_IMAGE = re.compile(r"sha256:[a-f0-9]{64}")
_PROTECTED = re.compile(
    r"(?<![a-z0-9])(?:aide2|agent|policy|policies|permission|privilege|access|auth|approval|authority|credential|secret|"
    r"token|api_key|vault|private|mandate|rights|role|consent|privacy|safety|security|guard|gate|identity|"
    r"schema|migration|storage|store|persist|postgres|database|sqlite|sql|repository|ledger|memory|cache|"
    r"practice|outcome|learning|regression|skill|evaluator|evaluate|evaluation|assess|assessment|reassess|reassessment|review|reward|score|oracle|test|proof|evidence|golden|"
    r"lean|native|rust|tool|mcp|sandbox|capability|capabilities|exec|dispatch|provider|extension|plugin|runtime|"
    r"bootstrap|install|release|restore|update|deploy|audit|budget|validate|validation|constraint|rule|"
    r"allow|denied|deny|restricted|protected|threshold|bypass|unsafe|trusted|enabled|disabled|admin|acl|rbac|"
    r"scope|grant|shield|config|feedback|replay|control|receipt|enforce|authorization|authorisation|authentication|"
    r"admission|sqlalchemy|execution|passwd|password|db|validator|verification|verify|verifier|evolution|"
    r"eligibility|allowed|allowlist|denylist|scoring|decision|boundary|boundaries|scorer|ranking|baseline|verdict|api_key|private_key|signing_key|encryption_key)"
    r"(?:s|d|ed|ing)?(?![a-z0-9])|(?:drop|create|alter)\s+table", re.I,
)
_SAFE_IMPORTS = {"__future__", "collections", "datetime", "decimal", "math", "re", "statistics",
                 "string", "typing", "unicodedata"}
_SAFE_CALLS = set("abs all any bool dict enumerate float int len list max min range round set sorted str sum tuple zip".split())
_SAFE_METHODS = set("capitalize casefold endswith isdigit join lower lstrip partition replace rsplit rstrip split startswith strip upper".split())
Run = Callable[..., subprocess.CompletedProcess[str]]


class Rejected(Exception):
    def __init__(self, status: str, reason: str) -> None:
        super().__init__(reason)
        self.status = status


def check_path(path: str) -> None:
    # A proposal may edit small Python helpers, never tests, policy or infrastructure.
    python = re.fullmatch(r"src/eva/(operations|application|adapters/connectors)/[a-z][a-z0-9_]*\.py", path)
    asset = re.fullmatch(r"src/eva/adapters/api/[a-z][a-z0-9_-]*\.(css|js|html)", path)
    if not (python or asset) or _PROTECTED.search(Path(path).stem):
        raise ValueError(f"Beschermd of niet toegestaan kernpad: {path}.")


def check_source(path: str, old: str, text: str, *, static_only: bool = False) -> None:
    """Check both versions: deleting a control is just as sensitive as adding one."""
    def refuse() -> None:
        raise Rejected("protected_boundary_refused", f"{path} valt buiten gewone, zelfstandige Python-logica.")

    if re.search(r"coding\s*[:=]", "\n".join(text.splitlines()[:2])):
        refuse()
    if not path.endswith(".py"):
        if not static_only or _PROTECTED.search(old + "\n" + text):
            refuse()
        return
    before, after = ast.parse(old, filename=path).body, ast.parse(text, filename=path).body
    matcher = SequenceMatcher(None, [ast.dump(n) for n in before], [ast.dump(n) for n in after], autojunk=False)
    touched = []
    for op, i, j, a, b in matcher.get_opcodes():
        if op != "equal":
            touched.extend(before[i:j] + after[a:b])
    tree = ast.Module(body=touched, type_ignores=[])
    if _PROTECTED.search(re.sub(r"([a-z])([A-Z])", r"\1_\2", ast.unparse(tree))):
        refuse()
    for node in ast.walk(tree):
        if isinstance(node, (ast.ClassDef, ast.Global, ast.Nonlocal, ast.Delete, ast.With,
                             ast.AsyncWith, ast.AsyncFunctionDef, ast.Lambda)):
            refuse()
        if isinstance(node, ast.FunctionDef) and (node.decorator_list or node.name.startswith("__")):
            refuse()
        if isinstance(node, ast.ImportFrom) and (node.level or node.module not in _SAFE_IMPORTS):
            refuse()
        if isinstance(node, ast.Import) and any(n.name not in _SAFE_IMPORTS and not (static_only and n.name == "os") for n in node.names):
            refuse()
        if isinstance(node, ast.alias) and (node.asname or node.name == "*"):
            refuse()
        if isinstance(node, ast.Attribute) and (not isinstance(node.ctx, ast.Load) or node.attr.startswith("_")):
            refuse()
        if isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load):
            refuse()
        if isinstance(node, ast.Name) and (
            node.id.startswith("__") or node.id.lower() in {"key", "open", "eval", "compile", "getattr", "setattr",
                                                            "globals", "locals", "vars", "breakpoint", "input"}
            or (node.id in _SAFE_CALLS and not isinstance(node.ctx, ast.Load))
        ):
            refuse()
        if isinstance(node, ast.Call):
            fn = node.func
            if not ((isinstance(fn, ast.Name) and fn.id in _SAFE_CALLS)
                    or (isinstance(fn, ast.Attribute) and fn.attr in _SAFE_METHODS)):
                refuse()


def _required_file(root: Path, name: str) -> Path:
    path = root / name
    if path.resolve() != path or not path.is_file():
        raise Rejected("verification_input_missing", f"Ontbrekend of omgeleid bewijsbestand: {name}.")
    return path


def source_manifest(root: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for folder in ("src", "deploy"):
        for path in (root / folder).rglob("*"):
            name = path.relative_to(root).as_posix()
            if folder == "deploy" and not name.startswith(("deploy/schemas/", "deploy/migrations/", "deploy/alembic.ini")):
                continue
            if path.is_symlink():
                raise Rejected("path_escape_blocked", "Geen koppelingen in een te bewijzen image.")
            if path.is_file():
                files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    if not files:
        raise Rejected("missing_manifest", "Geen bronbestanden voor de imagecontrole.")
    return files


def _check_archive(stream: bytes, expected: dict[str, str]) -> None:
    """Verify Docker's /opt/eva/. tar stream without extracting any path or executing the image."""
    pending = dict(expected)
    with tarfile.open(fileobj=io.BytesIO(stream), mode="r:") as archive:
        for member in archive:
            if member.isdir():
                continue
            name = member.name.removeprefix("./")
            if name == "eva-release.sha256" and member.isfile():
                continue
            if not member.isfile() or name not in pending:
                raise Rejected("image_mismatch", "Onverwacht bestand in de image.")
            body = archive.extractfile(member)
            if not body or hashlib.sha256(body.read()).hexdigest() != pending.pop(name):
                raise Rejected("image_mismatch", "Inhoud in de image wijkt af van de werkmap.")
    if pending:
        raise Rejected("image_mismatch", "Bestanden ontbreken in de image.")


def _check_image(run: Run, root: Path, image: str, expected: dict[str, str]) -> str:
    created = run(["docker", "create", "--network", "none", "--pull", "never", image], cwd=root)
    cid = created.stdout.strip()
    if created.returncode or not re.fullmatch("[a-f0-9]{64}", cid):
        raise Rejected("image_missing", "Lokale image niet beschikbaar.")
    try:
        stream = subprocess.run(["docker", "cp", f"{cid}:/opt/eva/.", "-"], cwd=root,
                                capture_output=True, timeout=60, check=True).stdout
        _check_archive(stream, expected)
    finally:
        if run(["docker", "rm", "-v", cid], cwd=root).returncode:
            raise Rejected("cleanup_failed", "De tijdelijke imagecontrole is niet opgeruimd.")
    return hashlib.sha256(json.dumps(expected, sort_keys=True).encode()).hexdigest()


def _test(run: Run, root: Path, target: str, env: dict[str, str]) -> int:
    _required_file(root, target.split("::")[0])
    report = root.parent / "result.xml"
    report.unlink(missing_ok=True)
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--junitxml", str(report), target]
    result = run(command, cwd=root, env=env, inherit_env=False, timeout=120)
    if result.returncode or not report.is_file():
        raise Rejected("pytest_failed", f"Geen geslaagde test voor {target}.")
    cases = ElementTree.parse(report).findall(".//testcase")
    if not cases or any(case.find(tag) is not None for case in cases for tag in ("error", "skipped", "failure")):
        raise Rejected("pytest_failed", f"Test mislukt of overgeslagen: {target}.")
    return len(cases)


def run_checks(run: Run, root: Path, files: dict[str, str], target: str,
               baseline: str, candidate: str, original: dict[str, str]) -> dict[str, Any]:
    evidence: dict[str, Any] = {"tests": {}, "image_rehearsal_passed": False}
    images = bool(baseline or candidate)
    if images and not (_IMAGE.fullmatch(baseline) and _IMAGE.fullmatch(candidate) and baseline != candidate):
        raise Rejected("invalid_images", "Geef twee verschillende volledige lokale sha256-image-ID's.")
    if not target:
        if images:
            raise Rejected("pytest_required", "Voor een imageproef is een bestaande gedragstest verplicht.")
        return evidence
    protected = [target]
    if images:
        protected.extend([INTEGRATION, PREFERENCE, LEAN.split("::")[0], GOLDEN, REHEARSAL])
    fingerprints = {p: hashlib.sha256(_required_file(root, p).read_bytes()).hexdigest() for p in protected}
    env = validation_env(root / "src")
    env["HOME"] = str(root.parent)
    env["PYTHONPATH"] += os.pathsep + str(root / "development")
    modules = [path[4:-3].replace("/", ".") for path in files]
    code = ("import importlib, pathlib\n"
            f"for name in {modules!r}:\n"
            "    p = importlib.import_module(name).__file__\n"
            "    assert pathlib.Path(p).resolve() == pathlib.Path('src', *name.split('.')).with_suffix('.py').resolve()\n")
    if run([sys.executable, "-c", code], cwd=root, env=env, inherit_env=False).returncode:
        raise Rejected("import_failed", "Import uit de kandidaatwerkmap mislukt.")
    evidence["tests"][target] = _test(run, root, target, env)
    if not images:
        return evidence
    script = _required_file(root, REHEARSAL)
    check = ("from eva.operations.native_rust_bridge import has_native_policy_abi\n"
             "assert has_native_policy_abi()\n")
    if run([sys.executable, "-c", check], cwd=root, env=env, inherit_env=False).returncode:
        raise Rejected("native_abi_missing", "De Rust-koppeling met het Lean-beleid is niet aangetoond.")
    for suite in (INTEGRATION, PREFERENCE, LEAN):
        evidence["tests"][suite] = _test(run, root, suite, env)
    updated = {**original, **{name: hashlib.sha256(text.encode()).hexdigest() for name, text in files.items()}}
    if (source_manifest(root) != updated or
            any(hashlib.sha256(_required_file(root, p).read_bytes()).hexdigest() != h for p, h in fingerprints.items())):
        raise Rejected("workspace_changed", "De geteste bron is gewijzigd.")
    evidence.update(baseline_image=baseline, candidate_image=candidate, native_policy_abi=True,
                    golden_sha256=fingerprints[GOLDEN], verified_files=fingerprints,
                    baseline_manifest=_check_image(run, root, baseline, original),
                    candidate_manifest=_check_image(run, root, candidate, updated))
    process = run([sys.executable, "-I", str(script), baseline, candidate], cwd=root, timeout=1000)
    if process.returncode != 0 or "Both candidate services passed staging on the existing rehearsal database." not in process.stdout.splitlines():
        raise Rejected("image_rehearsal_failed", f"Imageproef niet geslaagd (exitcode {process.returncode}).")
    evidence.update(image_rehearsal_passed=True, rehearsal_exitcode=0,
                    rehearsal_sha256=fingerprints[REHEARSAL])
    return evidence

"""Source and synthetic case validation for local skills. Never run candidate code here."""
from __future__ import annotations

import ast
from datetime import date
import hashlib
import json
import re
from typing import Any

from eva.application.restricted_steps import validate_steps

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
    validate_steps(tree, "run_capability")
    if not has_entry:
        raise ValueError("Vaardigheid moet `def run_capability(ctx, params):` bevatten")


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate key")
    return result


def _safe_key(key):
    return (isinstance(key, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,39}", key)
            and not re.search(r"token|passw|wachtwoord|secret|api_?key|cookie|credential|auth|private|"
                              r"mail|address|adres|phone|telefoon|username|naam|name|chat_id|member_id|"
                              r"principal|account|birth|geboorte|latitude|longitude|(?:^|_)(?:pin|id|user|key)$", key, re.I))


def _synthetic(value, depth=0):
    # Do not keep arbitrary text, identifiers, large numeric strings or user records.
    if depth > 5:
        return False
    if isinstance(value, dict):
        return all(_safe_key(k) and _synthetic(v, depth + 1) for k, v in value.items())
    if isinstance(value, list):
        return all(_synthetic(v, depth + 1) for v in value)
    if isinstance(value, str):
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            try:
                return date.fromisoformat(value).isoformat() == value
            except ValueError:
                return False
        return bool(re.fullmatch(r"(?:[a-z]|abc|xyz|foo|bar|test|sample|example|demo|fixture|ok)(?:[_-]?[0-9]{1,3})?", value, re.I))
    return value is None or (type(value) in (int, float, bool) and abs(value) < 10_000_000)


def _valid_cases(cases, *, smoke=False):
    if not isinstance(cases, list) or not 1 <= len(cases) <= 12:
        return False
    try:
        if len(_json(cases)) > 8192:
            return False
    except (ValueError, TypeError, RecursionError):
        return False
    for case in cases:
        if not isinstance(case, dict) or not case:
            return False
        params = {k: v for k, v in case.items() if k not in {"_expect", "_expect_keys"}}
        if not _synthetic(params):
            return False
        if smoke:
            if len(params) != len(case):
                return False
        elif "_expect" in case:
            expected = case["_expect"]
            if "_expect_keys" in case or not isinstance(expected, dict) or not expected or not _synthetic(expected):
                return False
        else:
            keys = case.get("_expect_keys")
            if not isinstance(keys, list) or not keys or not all(map(_safe_key, keys)) or len(keys) != len(set(keys)):
                return False
    return True


def _equivalent(actual, expected):
    """JSON has one numeric type. Match 2.0 and 2, never True and 1."""
    if type(expected) in (float, int):
        import math
        return type(actual) in (float, int) and math.isclose(actual, expected, rel_tol=1e-14, abs_tol=0.0)
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(_equivalent(actual[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(_equivalent(a, b) for a, b in zip(actual, expected))
    return actual == expected


def exact_checks(cases):
    """Two distinct synthetic inputs with full expectations, never two copies of one test."""
    if not _valid_cases(cases) or any("_expect" not in case for case in cases):
        return False
    seen = []
    for case in cases:
        params = {k: v for k, v in case.items() if k != "_expect"}
        if not any(_equivalent(params, prior) for prior in seen):
            seen.append(params)
    return len(seen) >= 2


def _matches(output, case):
    if (not isinstance(output, dict) or not output or output.get("error") or output.get("errors")
            or ("fout" in output and "fout" not in case.get("_expect", {}))
            or any(output.get(k, True) is not True for k in ("ok", "success"))
            or str(output.get("status", "")).strip().lower() in {"error", "failed", "failure", "unavailable", "partial", "fout"}):
        return False
    if "_expect" in case:
        return _equivalent(output, case["_expect"])
    return all(k in output and output[k] is not None for k in case.get("_expect_keys", ()))


def supported_skill(code):
    """Old verification evidence may describe operations unavailable in this runtime."""
    try:
        validate_capability_python_ast(code)
    except (SyntaxError, ValueError, RecursionError, TypeError):
        return False
    return True


def _pure(code):
    # Reject even aliases of the context parameter before starting any test.
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return False
    entry = [f for f in tree.body if isinstance(f, ast.FunctionDef) and f.name == "run_capability"]
    if len(entry) != 1 or len(entry[0].args.args) != 2 or entry[0].args.posonlyargs or entry[0].decorator_list:
        return False
    context = entry[0].args.args[0].arg
    return not any(isinstance(n, ast.Name) and n.id == context for n in ast.walk(entry[0]))


def local_state_only(record):
    """Recognize an installed manual counter, never a new candidate or a network skill."""
    if (record.get("contract") != "EvaCustomCapability/v1" or record.get("service_id")
            or record.get("autonomous_verified") is True or record.get("regression_cases")):
        return False
    try:
        tree = ast.parse(record["python_code"])
    except (SyntaxError, ValueError, RecursionError):
        return False
    functions = [f for f in tree.body if isinstance(f, ast.FunctionDef) and f.name == "run_capability"]
    if len(functions) != 1:
        return False
    entry = functions[0]
    if len(entry.args.args) != 2 or entry.args.posonlyargs or entry.decorator_list:
        return False
    ctx = entry.args.args[0].arg
    refs = {n for n in ast.walk(entry) if isinstance(n, ast.Name) and n.id == ctx}
    allowed = {n.func.value for n in ast.walk(entry)
               if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
               and n.func.attr in ("get_state", "set_state")}
    return bool(refs) and refs <= allowed

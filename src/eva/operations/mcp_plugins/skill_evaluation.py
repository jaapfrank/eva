"""Compare pure capability versions on one bounded set of synthetic fixtures."""
from __future__ import annotations

import ast
from datetime import date
import hashlib
import json
import re
from typing import Any

from eva.application.cancellation import WorkInterrupted, check_cancellation
from eva.operations.mcp_plugins.common import (
    atomic_write_private_blob, private_file_lock, read_private_json, utc_now_iso,
)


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


def _matches(output, case):
    if (not isinstance(output, dict) or not output or output.get("error") or output.get("errors")
            or ("fout" in output and "fout" not in case.get("_expect", {}))
            or any(output.get(k, True) is not True for k in ("ok", "success"))
            or str(output.get("status", "")).strip().lower() in {"error", "failed", "failure", "unavailable", "partial", "fout"}):
        return False
    if "_expect" in case:
        return _equivalent(output, case["_expect"])
    return all(k in output and output[k] is not None for k in case.get("_expect_keys", ()))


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


def _check(hub, cid, code, cases):
    errors, samples, passed = [], [], 0
    mismatches = 0
    interrupted = False
    if not _pure(code):
        errors.append("Gebruik een zelfstandige berekening zonder context of dienst.")
    else:
        for i, case in enumerate(cases, 1):
            check_cancellation()
            try:
                params = {k: v for k, v in case.items() if not k.startswith("_")}
                result = hub._run_isolated_capability(capability_id=cid, service_id="", source_code=code,
                                                       params=params, evaluation_only=True)
                if not _matches(result, case):
                    mismatches += 1
                    errors.append(f"Proef {i} voldoet niet aan de verwachting.")
                else:
                    passed += 1
                    if len(samples) < 3:
                        samples.append(result)
            except WorkInterrupted:
                raise
            except OSError:
                interrupted = True
                errors.append(f"Proef {i} is onderbroken.")
                break
            except Exception:
                errors.append(f"Proef {i} kon niet worden uitgevoerd.")
    check_cancellation()
    return {"ok": not errors, "passed_cases": passed, "total_cases": len(cases),
            "score": passed / len(cases), "errors": errors, "sample_outputs": samples,
            "suite_sha256": _sha(_json(cases)), "interrupted": interrupted, "mismatches": mismatches}


def check_regressions(hub, *, cid: str, code: str, cases: list[dict]) -> dict:
    """Check stored evidence without promotion, state writes or service access."""
    try:
        if isinstance(code, str) and _valid_cases(cases):
            return _check(hub, cid, code, cases)
    except (ValueError, TypeError, RecursionError):
        pass
    return {"ok": False, "passed_cases": 0, "total_cases": 0, "score": 0.0, "sample_outputs": [],
            "errors": ["Ongeldige regressieproeven."], "suite_sha256": ""}


def _candidates(code, hypothesis):
    versions = json.loads(code, object_pairs_hook=_unique) if code.lstrip().startswith("[") else [code]
    if not isinstance(versions, list) or not 1 <= len(versions) <= 3:
        raise ValueError
    for item in versions:
        source = item.get("python_code") if isinstance(item, dict) else item
        if not isinstance(source, str) or not source.strip() or len(source) > 32000:
            raise ValueError
        source.encode("utf-8")
        yield source, str(item.get("hypothesis") or hypothesis) if isinstance(item, dict) else hypothesis


def evaluate_skill(hub, *, cid, hypothesis, code, tests, apply_live):
    path = hub.capabilities_dir / f"{cid}.json"
    prev = read_private_json(path, {})
    original = prev.get("python_code")
    failure = {"ok": False, "installed": False, "promoted": False, "capability_id": cid}
    if (not cid or path.is_symlink() or prev.get("service_id") or (path.exists() and (
            prev.get("capability_id") != cid or not isinstance(original, str)
            or prev.get("code_sha256") != _sha(original) or not _pure(original)))):
        return {**failure, "message_nl": "Alleen zelfstandige vaardigheden met een geldige bron zijn testbaar."}
    try:
        if len(tests) > 8192 or len(code) > 64000:
            raise ValueError
        proposed = list(_candidates(code, hypothesis or cid))
        tests = json.loads(tests, object_pairs_hook=_unique)
        cases = tests if isinstance(tests, list) else [tests]
        smoke = not prev and _valid_cases(cases, smoke=True)
        if not smoke:
            old = prev.get("regression_cases", [])
            if not _valid_cases(cases) or not isinstance(old, list) or (old and not _valid_cases(old)):
                raise ValueError
            cases = list({_json(c): c for c in [*old, *cases]}.values())
            if not _valid_cases(cases):
                raise ValueError
    except (ValueError, TypeError, RecursionError):
        return {**failure, "message_nl": "Geef geldige kandidaten en kleine synthetische proeven met "
                "een niet-leeg _expect-object of _expect_keys-lijst. Gebruik geen privégegevens."}

    previous = _check(hub, cid, original, cases) if prev else None
    if previous and previous["interrupted"]:
        return {**failure, "message_nl": "De meting van de bestaande versie is onderbroken."}
    attempts = []
    for index, (source, goal) in enumerate(proposed):
        result = _check(hub, cid, source, cases)
        digest = _sha(source)
        metrics = {k: result[k] for k in ("suite_sha256", "passed_cases", "total_cases")}
        node = hub.aide2.record_aide2_node(
            tree_id=f"cap_{cid}", goal=goal, target_kind="capability",
            stage="draft" if not prev and not index else ("improve" if result["ok"] else "debug"),
            hypothesis=goal, passed=result["ok"], score=result["score"], candidate_sha256=digest,
            metrics={**metrics, "smoke_only": smoke}, error_trace=" ".join(result["errors"])[:240])
        attempts.append({**result, "attempt": index + 1, "code_sha": digest, "hypothesis": goal, "aide2_tree": node})
    best = max(attempts, key=lambda a: a["passed_cases"])
    improved = previous is None or best["passed_cases"] > previous["passed_cases"]
    promoted = bool(apply_live and best["ok"] and improved and best["code_sha"] != prev.get("code_sha256"))
    if (apply_live and previous and not promoted and not previous["ok"]
            and all("_expect" in case for case in cases)
            and previous["mismatches"] == len(previous["errors"])
            and read_private_json(path, {}) == prev):
        hub.aide2.queue_skill_check(cid, prev["code_sha256"], cases)
    if (apply_live and previous and previous["ok"] and best["ok"]
            and all("_expect" in c for c in cases) and prev.get("regression_cases") != cases):
        # Keep new evidence even when a rewrite would give the same answer.
        with private_file_lock(path):
            if not path.is_symlink() and json.loads(path.read_bytes()) == prev:
                check_cancellation()
                atomic_write_private_blob(path, _json({**prev, "regression_cases": cases}).encode())
    if promoted:
        now = utc_now_iso()
        record = {"contract": "EvaCustomCapability/v1", "capability_id": cid, "service_id": "", "title": cid,
                  "description": best["hypothesis"][:500], "last_run_at": now, **prev,
                  "python_code": proposed[best["attempt"] - 1][0], "code_sha256": best["code_sha"],
                  "aide2_score": best["score"], "verified": True, "updated_at": now,
                  "regression_cases": [] if smoke else cases}
        with private_file_lock(path):
            try:
                current = json.loads(path.read_text()) if path.is_file() and not path.is_symlink() else None
            except (OSError, ValueError):
                current = None
            if path.is_symlink() or current != (prev or None) or (current is None and path.exists()):
                return {**failure, "message_nl": "De vaardigheid is tijdens de proef gewijzigd. Test de actuele versie."}
            check_cancellation()
            atomic_write_private_blob(path, _json(record).encode())
        if read_private_json(path, {}) != record:
            return {**failure, "message_nl": "Opslag van de gekozen vaardigheid kon niet worden bevestigd."}
        hub.aide2.select_tested_skill(best["aide2_tree"], best["code_sha"])
        if prev:
            hub.aide2.clear_skill_check(cid, prev["code_sha256"])
        hub._sync_unified_skills_index()
        hub.aide2.mark_incident_resolved(f"capability:{cid}", "AIDE²-proeven geslaagd")
    return {**best, "capability_id": cid, "previous_score": None if previous is None else previous["score"],
            "smoke_only": smoke, "installed": promoted, "promoted": promoted, "attempts": attempts}

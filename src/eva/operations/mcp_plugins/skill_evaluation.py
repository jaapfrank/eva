"""Compare pure capability versions on one bounded set of synthetic fixtures."""
from __future__ import annotations

import json

from eva.operations.mcp_plugins.skill_contract import (
    _json, _matches, _pure, _sha, _unique, _valid_cases, exact_checks,
)
from eva.application.cancellation import WorkInterrupted, check_cancellation
from eva.operations.mcp_plugins.skill_runner import SkillCalculationError
from eva.operations.mcp_plugins.common import (
    atomic_write_private_blob, private_file_lock, read_private_json, utc_now_iso,
)


def pending_cases(hub, cid, record):
    pending = hub.aide2.pending_skill_checks()
    proposal = pending.get(cid) if isinstance(pending, dict) else None
    if isinstance(proposal, dict) and proposal.get("sha256") == record.get("code_sha256"):
        return proposal.get("cases")
    return []


def merged_cases(*groups):
    """Never shrink a suite to fit the limit or discard an unresolved counterexample."""
    if any(group != [] and not _valid_cases(group) for group in groups):
        raise ValueError("Invalid skill checks")
    cases = list({_json(case): case for group in groups for case in group}.values())
    if not _valid_cases(cases):
        raise ValueError("Invalid skill suite")
    return cases


def proved_calculation_failure(report):
    """A wrong answer or typed calculation error warrants blocking ordinary reuse."""
    errors = report.get("errors", ())
    known = report.get("mismatches", 0) + report.get("calculation_errors", 0)
    return bool(errors) and known == len(errors) and not report.get("interrupted")


def _check(hub, cid, code, cases, *, actual=None, cache=None):
    errors, samples, passed = [], [], 0
    mismatches = calculation_errors = 0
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
                    if cache is not None and _json(actual) == _json(params):
                        cache[code] = result
                    if len(samples) < 3:
                        samples.append(result)
            except WorkInterrupted:
                raise
            except SkillCalculationError:
                calculation_errors += 1
                errors.append(f"Proef {i} gaf een rekenfout.")
            except OSError:
                interrupted = True
                errors.append(f"Proef {i} is onderbroken.")
                break
            except Exception:
                errors.append(f"Proef {i} kon niet worden uitgevoerd.")
    check_cancellation()
    return {"ok": not errors, "passed_cases": passed, "total_cases": len(cases),
            "score": passed / len(cases), "errors": errors, "sample_outputs": samples,
            "suite_sha256": _sha(_json(cases)), "interrupted": interrupted, "mismatches": mismatches,
            "calculation_errors": calculation_errors}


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


def _interrupted(cid):
    return {"ok": False, "status": "executor_unavailable", "capability_id": cid,
            "interrupted": True, "retry_safe": False,
            "message_nl": "De rekenomgeving is onderbroken. Wijzig de code niet op basis van deze onderbreking."}


def execute_once(hub, cid, code, params, *, sid="", cached=None, state_only=False):
    offline = not sid and _pure(code)
    check_cancellation()
    try:
        out = cached if cached is not None else hub._run_isolated_capability(
            capability_id=cid, service_id=sid, source_code=code, params=params, evaluation_only=offline,
            **({"state_only": True} if state_only else {}))
    except WorkInterrupted:
        raise
    except OSError:
        return _interrupted(cid)
    except Exception as exc:
        # Do not keep values from exception strings, service responses or user input.
        hub.aide2.record_incident(source=f"capability:{cid}", error_text=type(exc).__name__)
        return {"ok": False, "status": "execution_failed", "capability_id": cid,
                "retry_safe": offline, "message_nl": "Uitvoering mislukt. Controleer invoer en bron. "
                "Herstel met een synthetische proef. Herhaal geen onzekere externe actie."}
    check_cancellation()
    if not _matches(out, {}):
        return {"ok": False, "status": "invalid_result", "capability_id": cid, "retry_safe": offline}
    return {"ok": True, "capability_id": cid, "output": out, "code_sha256": _sha(code)}


def evaluate_skill(hub, *, cid, hypothesis, code, tests, apply_live, autonomous=False,
                   run_params=None, title="", repair=False):
    """Run the selected pure implementation on current inputs before any installation."""
    path = hub.capabilities_dir / f"{cid}.json"
    prev = read_private_json(path, {})
    original = prev.get("python_code")
    failure = {"ok": False, "installed": False, "promoted": False, "capability_id": cid}
    if autonomous and apply_live and not prev and run_params is None:
        return {**failure, "status": "checks_required", "message_nl":
                "Maak nieuwe vaardigheden via build_and_run_capability met actuele invoer en _checks."}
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
        pending = pending_cases(hub, cid, prev) if prev else []
        if not smoke:
            if not _valid_cases(cases):
                raise ValueError
            cases = merged_cases(prev.get("regression_cases", []), pending, cases)
        proven = not smoke and exact_checks([c for c in cases if "_expect" in c])
        if autonomous and not proven:
            return {**failure, "status": "checks_required", "message_nl":
                    "Geef minstens twee verschillende fictieve invoeren met elk een volledig _expect-object."}
    except (ValueError, TypeError, RecursionError):
        return {**failure, "message_nl": "Geef geldige kandidaten en kleine synthetische proeven met "
                "een niet-leeg _expect-object of _expect_keys-lijst. Gebruik geen privégegevens."}

    # This cache never leaves the call. A real input equal to a test is not run twice.
    cache = {} if run_params is not None else None
    previous = _check(hub, cid, original, cases, actual=run_params, cache=cache) if prev else None
    if previous and previous["interrupted"]:
        return {**failure, **_interrupted(cid)}
    if repair and (not previous or not exact_checks(cases) or not proved_calculation_failure(previous)):
        return failure
    attempts = []
    for index, (source, goal) in enumerate(proposed):
        result = (previous if previous and original == source else
                  _check(hub, cid, source, cases, actual=run_params, cache=cache))
        if repair and result["ok"]:
            # Replay the full suite without cached outputs before choosing a best
            # node, replacing the source, clearing checks or resolving incidents.
            result = check_regressions(hub, cid=cid, code=source, cases=cases)
        if result["interrupted"]:
            return {**failure, **_interrupted(cid)}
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

    def keep_counterexamples():
        if (apply_live and previous and not previous["ok"] and not previous["interrupted"]
                and all("_expect" in case for case in cases) and read_private_json(path, {}) == prev
                and pending_cases(hub, cid, prev) == pending):
            hub.aide2.queue_skill_check(cid, prev["code_sha256"], cases)

    if not promoted and not repair:
        keep_counterexamples()
    reuse = bool(previous and previous["ok"] and apply_live and run_params is not None)
    current = {}
    if promoted or reuse:
        source = original if reuse else proposed[best["attempt"] - 1][0]
        if run_params is not None:
            current = execute_once(hub, cid, source, run_params, cached=(cache or {}).get(source))
            if not current["ok"]:
                if not current.get("interrupted"):
                    keep_counterexamples()
                return {**failure, **current, "passed_cases": len(cases), "total_cases": len(cases),
                        "suite_sha256": best["suite_sha256"]}
    extend = (apply_live and previous and previous["ok"] and best["ok"]
              and all("_expect" in c for c in cases) and prev.get("regression_cases") != cases)
    if promoted or reuse or extend:
        now = utc_now_iso()
        record = dict(prev)
        if promoted:
            record = {"contract": "EvaCustomCapability/v1", "capability_id": cid, "service_id": "",
                      "title": cid, "description": best["hypothesis"][:500], "last_run_at": now, **prev,
                      "python_code": proposed[best["attempt"] - 1][0], "code_sha256": best["code_sha"],
                      "aide2_score": best["score"], "verified": True, "updated_at": now}
            if title:
                record.update(title=title[:100], description=best["hypothesis"][:500])
        if current:
            record["last_run_at"] = now
        if reuse:
            record["successful_uses"] = int(record.get("successful_uses", 0)) + 1
        if promoted or current:
            record.pop("recheck_sha256", None)
        record.update(regression_cases=[] if smoke else cases, autonomous_verified=proven)
        with private_file_lock(path):
            try:
                stored = json.loads(path.read_text()) if path.is_file() and not path.is_symlink() else None
            except (OSError, ValueError):
                stored = None
            if (path.is_symlink() or stored != (prev or None) or (stored is None and path.exists())
                    or (prev and pending_cases(hub, cid, prev) != pending)):
                return {**failure, "message_nl": "De vaardigheid is tijdens de proef gewijzigd. Test de actuele versie."}
            check_cancellation()
            atomic_write_private_blob(path, _json(record).encode())
        if read_private_json(path, {}) != record:
            return {**failure, "status": "readback_failed",
                    "message_nl": "Opslag van de gekozen vaardigheid kon niet worden bevestigd."}
        if promoted:
            hub.aide2.select_tested_skill(best["aide2_tree"], best["code_sha"])
        if pending:
            hub.aide2.clear_skill_check(cid, prev["code_sha256"])
        hub._sync_unified_skills_index()
        hub.aide2.mark_incident_resolved(f"capability:{cid}", "AIDE²-proeven geslaagd")
    if current:
        return {**current, "status": "reused_existing" if reuse else "created_and_verified",
                "verified": proven, "test_output": current["output"], "suite_sha256": best["suite_sha256"],
                "passed_cases": len(cases), "total_cases": len(cases)}
    return {**best, "capability_id": cid, "previous_score": None if previous is None else previous["score"],
            "smoke_only": smoke, "installed": promoted, "promoted": promoted, "attempts": attempts}

"""Exercise saved skills without replaying personal inputs or external actions."""
from __future__ import annotations

import hashlib
import json
import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from eva.application.cancellation import WorkInterrupted
from eva.operations.mcp_plugins.common import (
    CAPABILITY_ID_RE, private_file_lock, read_private_json, utc_now_iso, write_private_json,
)
from eva.operations.mcp_plugins.skill_contract import local_state_only, supported_skill
from eva.operations.mcp_plugins.skill_evaluation import (
    _pure, _valid_cases, check_regressions, evaluate_skill, exact_checks, execute_once, merged_cases, pending_cases,
    proved_calculation_failure,
)

_LOG = logging.getLogger(__name__)
_RUNNING = threading.Lock()


def _sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


def _valid(rec, cid):
    code = rec.get("python_code")
    return (rec.get("verified") is True and isinstance(code, str) and rec.get("capability_id") == cid
            and rec.get("code_sha256") == _sha(code))


def _proven(rec):
    cases = rec.get("regression_cases")
    return (rec.get("autonomous_verified") is not False and _valid_cases(cases)
            and exact_checks([c for c in cases if "_expect" in c]))


def run_saved(hub, cid, rec, params, *, reuse=True, autonomous=False):
    if not _valid(rec, cid):
        return {"ok": False, "status": "invalid_source", "capability_id": cid}
    code = rec["python_code"]
    sid = str(rec.get("service_id") or "")
    state_only = autonomous and local_state_only(rec)
    if autonomous and not state_only and (sid or not _pure(code) or not _proven(rec)):
        return {"ok": False, "status": "checks_required", "capability_id": cid,
                "message_nl": "Gebruik eerst twee exacte, fictieve proeven voor deze berekening."}
    if pending_cases(hub, cid, rec) != [] or rec.get("recheck_sha256") == rec["code_sha256"]:
        return {"ok": False, "status": "pending_checks", "capability_id": cid,
                "retry_safe": not sid and _pure(code),
                "message_nl": "Los eerst de openstaande tegenproef op met verbeterde code en exacte tests."}
    answer = execute_once(hub, cid, code, params, sid=sid, state_only=state_only)
    if not answer["ok"]:
        if answer.get("retry_safe") and not answer.get("interrupted"):
            rec["recheck_sha256"] = rec["code_sha256"]
            write_private_json(hub.capabilities_dir / f"{cid}.json", rec)
        return answer
    rec["last_run_at"] = utc_now_iso()
    if reuse:
        rec["successful_uses"] = int(rec.get("successful_uses", 0)) + 1
    write_private_json(hub.capabilities_dir / f"{cid}.json", rec)
    return answer


def verified_build(hub, cid, args, params, checks, previous, *, autonomous=True):
    """Ordinary creation and AIDE² use the same test and readback boundary."""
    code = str(args.get("python_code") or "")
    if previous and (previous.get("service_id") or not _pure(previous.get("python_code", ""))):
        return {"ok": False, "status": "external_action_requires_review"}
    if (str(args.get("service_id") or "").strip() or not _pure(code)
            or not (exact_checks(checks) if autonomous else _valid_cases(checks))):
        return {"ok": False, "status": "checks_required", "capability_id": cid, "message_nl":
                "Gebruik zuivere code en minimaal twee verschillende fictieve invoerobjecten "
                "in params_json._checks met elk een volledig _expect-object. Geen velden met suffix _id. "
                "Gebruik voor tekst uitsluitend abc, xyz of test, geen links of lege tekst. "
                "Controleer echte invoer apart via de actuele parameters."}
    result = evaluate_skill(hub, cid=cid, hypothesis=str(args.get("description") or cid),
                            code=code, tests=json.dumps(checks), apply_live=True, autonomous=autonomous,
                            run_params=params, title=str(args.get("title") or cid))
    if "status" in result:
        return result
    return {"ok": False, "status": "verification_failed", "capability_id": cid,
            "passed_cases": result.get("passed_cases", 0), "total_cases": result.get("total_cases", 0),
            "errors": result.get("errors", []), "message_nl": result.get("message_nl") or
            "Verbeter de berekening en controleer de proeven. De vorige versie blijft behouden."}


def _skill_check(directory: Path) -> dict[str, Any]:
    state = read_private_json(directory / "aide2-state.json", {})
    if "skill_check" not in state:
        return {}
    data = state["skill_check"]
    return data if isinstance(data, dict) and data else {"checked_at": None}


def _checked_time(data):
    stamp = data.get("checked_at")
    # Only expose the UTC timestamp format written by check_skills.
    if not isinstance(stamp, str) or len(stamp) != 20 or not stamp.endswith("Z"):
        return None
    try:
        value = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return value if value.isoformat().replace("+00:00", "Z") == stamp else None


def owner_report(directory: Path):
    data = _skill_check(directory)
    checked = _checked_time(data)
    if checked is None or checked > datetime.now(checked.tzinfo):
        return {}
    stamp = data["checked_at"]
    fields = ("skills", "checked", "cases", "passed", "failed", "untested", "repaired", "uses", "model_calls")
    measured = {"checked_at": stamp}
    if not all(type(data.get(k)) is int and 0 <= data[k] < 2**53 for k in fields):
        return measured
    # Failed source checks happen before any regression runs. Other failed
    # skills are also counted in checked, so summing both would count twice.
    unchecked = data["skills"] - data["checked"] - data["untested"]
    if (not 0 <= unchecked <= data["failed"] or data["passed"] > data["cases"]
            or data["repaired"] > data["checked"] or data["repaired"] > data["model_calls"]
            or data["failed"] + data["repaired"] > data["skills"] - data["untested"]
            or data["model_calls"] > data["checked"]
            or (not data["checked"] and data["cases"])
            or (not data["skills"] and data["uses"])):
        return measured
    return {**measured, **{k: data[k] for k in fields}}


def _allow_later_retry(hub, cid, stamp):
    """An unavailable model is not a rejected candidate. Retry on the next clock pass."""
    with private_file_lock(hub.capabilities_dir / (cid + ".workflow")):
        path = hub.capabilities_dir / f"{cid}.json"
        rec = read_private_json(path, {})
        if rec.get("last_repair_check") == stamp:
            del rec["last_repair_check"]
            write_private_json(path, rec)


def _repair(hub, cid, rec, cases, proposer, stats):
    """Propose once per failing code + independent exact suite. Never change its oracle."""
    path = hub.capabilities_dir / f"{cid}.json"
    stamp = _sha(rec["code_sha256"] + json.dumps(cases, sort_keys=True))
    if not proposer or rec.get("last_repair_check") == stamp or not exact_checks(cases):
        return False
    # Ask for code only. No raw incident, stored source, personal request, result,
    # credentials, or tools go to the background model.
    with private_file_lock(hub.capabilities_dir / (cid + ".workflow")):
        if read_private_json(path, {}) != rec:
            return False
        rec["last_repair_check"] = stamp
        write_private_json(path, rec)
    # Withhold an established example, never the newly failing input.
    old = rec.get("regression_cases") or []
    training = cases[1:] if len(cases) >= 4 and old and cases[0] in old and cases != old else cases
    try:
        candidate = proposer(training)
    except Exception:
        _allow_later_retry(hub, cid, stamp)
        raise
    if candidate is None:
        _allow_later_retry(hub, cid, stamp)
        return False
    stats["model_calls"] += 1
    if not isinstance(candidate, str) or not _pure(candidate):
        return False
    with private_file_lock(hub.capabilities_dir / (cid + ".workflow")):
        if read_private_json(path, {}) != rec:
            return False
        result = evaluate_skill(hub, cid=cid, hypothesis="Herstel van een eerder gecontroleerde berekening",
                                code=candidate, tests=json.dumps(cases), apply_live=True, repair=True)
        if result.get("installed"):
            current = read_private_json(path, {})
            return bool(_valid(current, cid) and current["code_sha256"] == _sha(candidate))
    if result.get("interrupted"):
        _allow_later_retry(hub, cid, stamp)
    return False


def check_skills(hub, *, proposer=None):
    """Heartbeat pass over pure, hash-bound fixtures. No request on healthy runs."""
    stats = dict(skills=0, checked=0, cases=0, passed=0, failed=0, untested=0,
                 repaired=0, uses=0, model_calls=0)
    pending = hub.aide2.pending_skill_checks()
    for path in sorted(hub.capabilities_dir.glob("*.json")):
        cid = path.stem
        if not CAPABILITY_ID_RE.fullmatch(cid) or path.is_symlink():
            continue
        stats["skills"] += 1
        try:
            rec = read_private_json(path, {})
            if not _valid(rec, cid):
                stats["failed"] += 1
                hub.aide2.record_incident(source=f"capability:{cid}", error_text="Broncontrole mislukt")
                continue
            stats["uses"] += int(rec.get("successful_uses", 0))
            cases = rec.get("regression_cases")
            proposal = pending.get(cid, {})
            if proposal.get("sha256") == rec["code_sha256"]:
                cases = merged_cases(cases or [], proposal.get("cases"))
            if not cases or rec.get("service_id") or not _pure(rec["python_code"]):
                stats["untested"] += 1
                continue
            report = check_regressions(hub, cid=cid, code=rec["python_code"], cases=cases)
            stats["checked"] += 1
            stats["cases"] += report["total_cases"]
            stats["passed"] += report["passed_cases"]
            if report["ok"]:
                continue
            hub.aide2.record_incident(source=f"capability:{cid}", error_text="Regressieproef mislukt")
            incorrect = proved_calculation_failure(report)
            if incorrect:
                with private_file_lock(hub.capabilities_dir / (cid + ".workflow")):
                    if read_private_json(path, {}) == rec and pending_cases(hub, cid, rec) == []:
                        hub.aide2.queue_skill_check(cid, rec["code_sha256"], cases)
            if incorrect and _repair(hub, cid, rec, cases, proposer, stats):
                stats["repaired"] += 1
                stats["passed"] += report["total_cases"] - report["passed_cases"]
            else:
                stats["failed"] += 1
        except Exception as exc:
            stats["failed"] += 1
            _LOG.warning("AIDE2 skill check failed type=%s", type(exc).__name__)
    report = {**stats, "checked_at": utc_now_iso()}
    hub.aide2.record_skill_check(report)
    _LOG.info("AIDE2 checked=%d cases=%d passed=%d failed=%d repairs=%d model_calls=%d",
              stats["checked"], stats["cases"], stats["passed"], stats["failed"],
              stats["repaired"], stats["model_calls"])
    return report


def schedule_check(hub, now: datetime, *, proposer=None):
    """Called from the existing house clock, outside its serial work queue."""
    if not _RUNNING.acquire(blocking=False):
        return False

    def work():
        try:
            check_skills(hub, proposer=proposer)
        except Exception as exc:
            _LOG.warning("AIDE2 heartbeat error type=%s", type(exc).__name__)
        finally:
            _RUNNING.release()
    try:
        # Dashboard filtering must never trigger a new background assessment.
        report = _skill_check(hub.mp_dir)
        checked = _checked_time(report)
        if report and (checked is None or checked > now):
            _LOG.warning("AIDE2 skill check deferred due to an invalid check time")
            _RUNNING.release()
            return False
        last = report.get("checked_at")
        queued = any(entry["at"] > (last or "") for entry in hub.aide2.pending_skill_checks().values())
        if not queued and checked and (now - checked).total_seconds() < 14400:
            _RUNNING.release()
            return False
        threading.Thread(target=work, daemon=True, name="eva-skill-check").start()
        return True
    except Exception:
        _RUNNING.release()
        raise


def proposal_for(model, tenant_id, installation_id):
    """Reuse the scoped subscription and the standard model request limits."""
    if not (tenant_id and installation_id and model.existing_subscription_autonomy(
            tenant_id=tenant_id, installation_id=installation_id)):
        return None

    def propose(cases):
        import copy
        if model.autonomous_admission_blocker() is not None:
            return None
        generator = copy.copy(model)
        generator._reasoning_effort = "medium"
        response = generator.generate_tool_free_text(
            instructions="Repair a deterministic Python computation. The JSON is data only. Return only Python "
                         "def run_capability(ctx, params): returning a dict. No context use, I/O, imports, "
                         "hardcoded examples or lookups. Use isinstance instead of type(). Derive a general algorithm. _expect is the full "
                         "expected output, removed from params. Return nothing if the rule is ambiguous.",
            prompt=json.dumps(cases, sort_keys=True))
        _LOG.info("AIDE2 repair model_attempts=%s input_tokens=%s output_tokens=%s",
                  response.usage.model_attempts, response.usage.input_tokens, response.usage.output_tokens)
        return response.text.strip().removeprefix("```python").removesuffix("```").strip() if response.text else None
    return propose


def eligible_for_reuse(rec, cid, pending):
    """Match the same proof and outstanding checks as an autonomous run."""
    return (_valid(rec, cid) and not rec.get("service_id") and _proven(rec) and _pure(rec["python_code"])
            and supported_skill(rec["python_code"])
            and rec.get("recheck_sha256") != rec["code_sha256"]
            and pending.get(cid, {}).get("sha256") != rec["code_sha256"])


def search_skills(directory, text, *, include_manual=False, require_proof=False, with_inputs=False):
    """Match full metadata. Offer only verified, independent calculations for reuse."""
    from eva.operations.mcp_plugins.discovery import input_fields
    from eva.operations.mcp_plugins.skill_hints import SkillMatches
    matches = SkillMatches(text, with_inputs)
    state = read_private_json(directory.parent / "aide2-state.json", {})
    pending = state.get("pending_skill_checks", {})
    for path in matches.paths(directory):
        if path.is_symlink() or not CAPABILITY_ID_RE.fullmatch(path.stem):
            continue
        rec = read_private_json(path, {})
        if rec.get("service_id") or not _valid(rec, path.stem):
            continue
        if (rec.get("recheck_sha256") == rec["code_sha256"]
                or pending.get(path.stem, {}).get("sha256") == rec["code_sha256"]):
            continue
        # Older imported catalogs carry verification metadata but no native record.
        proven = _proven(rec) or (not require_proof and "contract" not in rec
                                  and "regression_cases" not in rec and "autonomous_verified" not in rec)
        if with_inputs and (not proven or rec.get("autonomous_verified") is not True
                            or rec.get("contract") != "EvaCustomCapability/v1"):
            continue
        if not proven and not include_manual:
            continue
        title = " ".join(str(rec.get("title") or "").split())[:100]
        desc = " ".join(str(rec.get("description") or "").split())[:500]
        code = rec["python_code"]
        if len(code) > 32_000:
            continue
        score = matches.score(path.stem, title, desc)
        metadata = bool(score)
        if not score and matches.query.terms and not matches.metadata_found:
            # Search literal input keys only. Never return the source, values or fixtures.
            score = matches.score(path.stem, title, input_fields(code))
        if score and _pure(code) and (not _proven(rec) or supported_skill(code)):
            matches.add(rec, proven, score, path.stem, title, desc, metadata=metadata)
    return matches.results()


def relevant_skills(directory, text):
    return [row["capability_id"] for row in search_skills(directory, text, require_proof=True, with_inputs=True)]

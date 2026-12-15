"""Exercise saved skills without replaying personal inputs or external actions."""
from __future__ import annotations

import hashlib
import json
import logging
import threading
from datetime import datetime
from pathlib import Path

from eva.application.cancellation import WorkInterrupted
from eva.operations.mcp_plugins.common import (
    CAPABILITY_ID_RE, private_file_lock, read_private_json, utc_now_iso, write_private_json,
)
from eva.operations.mcp_plugins.skill_evaluation import (
    _matches, _pure, _valid_cases, check_regressions, evaluate_skill,
)

_LOG = logging.getLogger(__name__)
_RUNNING = threading.Lock()


def _sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


def _valid(rec, cid):
    code = rec.get("python_code")
    return (rec.get("verified") is True and isinstance(code, str) and rec.get("capability_id") == cid
            and rec.get("code_sha256") == _sha(code))


def run_saved(hub, cid, rec, params, *, reuse=True):
    if not _valid(rec, cid):
        return {"ok": False, "status": "invalid_source", "capability_id": cid}
    code = rec["python_code"]
    sid = str(rec.get("service_id") or "")
    offline = not sid and _pure(code)
    try:
        out = hub._run_isolated_capability(capability_id=cid, service_id=sid, source_code=code,
                                           params=params, evaluation_only=offline)
    except WorkInterrupted:
        raise
    except Exception as exc:
        # Do not keep values from exception strings, service responses or user input.
        hub.aide2.record_incident(source=f"capability:{cid}", error_text=type(exc).__name__)
        return {"ok": False, "status": "execution_failed", "capability_id": cid,
                "retry_safe": offline, "message_nl": "Uitvoering mislukt. Controleer invoer en bron. "
                "Herstel met een synthetische proef. Herhaal geen onzekere externe actie."}
    if not _matches(out, {}):
        return {"ok": False, "status": "invalid_result", "capability_id": cid, "output": out}
    rec["last_run_at"] = utc_now_iso()
    if reuse:
        rec["successful_uses"] = int(rec.get("successful_uses", 0)) + 1
    write_private_json(hub.capabilities_dir / f"{cid}.json", rec)
    return {"ok": True, "capability_id": cid, "output": out, "code_sha256": rec["code_sha256"]}


def verified_build(hub, cid, args, params, checks, previous):
    """The ordinary build tool and AIDE² share one comparison and promotion gate."""
    code = str(args.get("python_code") or "")
    if previous and (previous.get("service_id") or not _pure(previous.get("python_code", ""))):
        return {"ok": False, "status": "external_action_requires_review"}
    if previous and previous.get("python_code") == code and checks is None and not args.get("service_id"):
        return run_saved(hub, cid, previous, params)
    if (str(args.get("service_id") or "").strip() or not _pure(code) or not _valid_cases(checks)):
        return {"ok": False, "status": "checks_required", "message_nl":
                "Gebruik voor deze proef alleen pure code. Geef in params_json een _checks-lijst met "
                "kleine fictieve invoerobjecten met _expect per geval. Houd echte gegevens erbuiten."}
    result = evaluate_skill(hub, cid=cid, hypothesis=str(args.get("description") or cid),
                            code=code, tests=json.dumps(checks), apply_live=True)
    if previous and result.get("ok") and result.get("previous_score") == 1:
        current = read_private_json(hub.capabilities_dir / f"{cid}.json", {})
        answer = run_saved(hub, cid, current, params)
        return {**answer, "status": "reused_existing" if answer["ok"] else answer["status"]}
    if not result.get("installed"):
        return {"ok": False, "status": "retained" if result.get("ok") else "verification_failed",
                "capability_id": cid, "passed_cases": result.get("passed_cases", 0),
                "errors": result.get("errors", []), "message_nl": result.get("message_nl") or
                "Controleer de proeven. De bestaande versie blijft bij gelijke of mindere uitkomst."}
    path = hub.capabilities_dir / f"{cid}.json"
    rec = read_private_json(path, {})
    if not _valid(rec, cid) or rec["code_sha256"] != _sha(code):
        return {"ok": False, "status": "readback_failed"}
    rec["title"] = str(args.get("title") or rec["title"])[:100]
    rec["description"] = str(args.get("description") or rec["description"])[:500]
    write_private_json(path, rec)
    hub._sync_unified_skills_index()
    answer = run_saved(hub, cid, rec, params, reuse=False)
    if not answer["ok"]:
        return answer
    return {**answer, "status": "created_and_verified", "test_output": answer["output"],
            "passed_cases": result["passed_cases"], "total_cases": result["total_cases"]}


def owner_report(directory: Path):
    state = read_private_json(directory / "aide2-state.json", {})
    data = state.get("skill_check") or {}
    if not isinstance(data, dict) or not data.get("checked_at"):
        return {}
    fields = ("skills", "checked", "cases", "passed", "failed", "untested", "repaired", "uses", "model_calls")
    return {"checked_at": str(data["checked_at"])[:25],
            **{k: data[k] if type(data.get(k)) is int else 0 for k in fields}}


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
    if (not proposer or rec.get("last_repair_check") == stamp or len(cases) < 2
            or not all("_expect" in c for c in cases) or not _valid_cases(cases)):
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
                                code=candidate, tests=json.dumps(cases), apply_live=True)
        if not result.get("installed"):
            return False
        current = read_private_json(path, {})
        return bool(_valid(current, cid) and current["code_sha256"] == _sha(candidate)
                    and check_regressions(hub, cid=cid, code=candidate, cases=cases)["ok"])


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
            if proposal.get("sha256") == rec["code_sha256"] and _valid_cases(proposal.get("cases")):
                cases = proposal["cases"]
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
            # Execution/transport failure is not evidence that the program is wrong.
            incorrect = (bool(report["errors"]) and not report.get("interrupted")
                         and report.get("mismatches") == len(report["errors"]))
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
        last = owner_report(hub.mp_dir).get("checked_at")
        queued = any(entry["at"] > (last or "") for entry in hub.aide2.pending_skill_checks().values())
        if not queued and last and 0 <= (now - datetime.fromisoformat(last.replace("Z", "+00:00"))).total_seconds() < 14400:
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


def search_skills(directory, text):
    """Match full metadata. Offer only verified, independent calculations for reuse."""
    from eva.operations.mcp_plugins.discovery import Search, input_fields

    search = Search(text)
    scored = []
    for path in directory.glob("*.json"):
        if path.is_symlink() or not CAPABILITY_ID_RE.fullmatch(path.stem):
            continue
        rec = read_private_json(path, {})
        if rec.get("service_id") or not _valid(rec, path.stem):
            continue
        title = " ".join(str(rec.get("title") or "").split())[:100]
        desc = " ".join(str(rec.get("description") or "").split())[:500]
        code = rec["python_code"]
        if len(code) > 32_000:
            continue
        score = search.score(path.stem, title, desc)
        if not score and search.terms:
            # Search literal input keys only. Never return the source, values or fixtures.
            score = search.score(path.stem, title, input_fields(code))
        if score and _pure(code):
            scored.append((score, str(rec.get("last_run_at") or ""), path.stem, title, desc))
    return [{"capability_id": cid, "title": title, "description": desc, "verified": True}
            for _, _, cid, title, desc in sorted(scored, reverse=True)[:8]]


def relevant_skills(directory, text):
    return [f"{row['capability_id']} ({row['title'][:60]} · {row['description'][:140]})"
            for row in search_skills(directory, text)]

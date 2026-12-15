"""Persist the closed AIDE² decision program. No payloads, free text or tool arguments."""
from __future__ import annotations

from datetime import datetime, UTC, timedelta
import logging
import re

from eva.application.guest_conversation import guest_turn
from eva.application.outcome_learning import (
    empty, only_discovery, receipt_failures, revisit, service_case, valid, validated_evolution,
)
from eva.contracts.canonical_json import canonical_sha256
from eva.data_paths import core_model_provider_dir
from eva.operations.mcp_plugins.common import private_file_lock, read_private_json, write_private_json

_LOG = logging.getLogger(__name__)
_FILE = "aide2-decisions-v1.json"
_COUNTERS = ("observations", "rejected", "incomplete", "corrections", "clarifications", "rules", "before", "after", "cases", "uses")


def scope_key(tenant, installation, principal):
    # Separate evidence with a confirmed private retention record from older sender-only trials.
    return canonical_sha256(["private-retained/v1", tenant, installation, principal])


def _load(directory):
    path = directory / _FILE
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 8192:
        return {}
    doc = read_private_json(path, {})
    if not isinstance(doc, dict):
        return {}
    digest = doc.pop("sha256", None)
    if not valid(doc.get("program")) or digest != canonical_sha256(doc):
        return {}
    return doc


def _save(directory, doc):
    write_private_json(directory / _FILE, {**doc, "sha256": canonical_sha256(doc)})


_HOLDOUT = ("holdout_count", "holdout_before", "holdout_after")
_STAGES = ("opportunities", "advised", "bypassed", "changed", "unchanged", "pending",
           "verified", "failed", "unchanged_verified", "unchanged_failed")
_MAX_AGE = timedelta(minutes=30)


def _windows(doc):
    rows = doc.get("impact")
    if not isinstance(rows, list) or len(rows) > 4:
        return []
    for row in rows:
        try:
            if (not isinstance(row, dict) or set(row) != {"version", "started_at", "ended_at", *_STAGES}
                    or not re.fullmatch("[a-f0-9]{64}", row["version"])
                    or any(type(row[k]) is not int or row[k] < 0 for k in _STAGES)
                    or row["advised"] + row["bypassed"] + row["pending"] != row["opportunities"]
                    or row["changed"] + row["unchanged"] != row["advised"]
                    or row["verified"] + row["failed"] > row["changed"]
                    or row["unchanged_verified"] + row["unchanged_failed"] > row["unchanged"]):
                return []
            start, end = (datetime.fromisoformat(row[key]) for key in ("started_at", "ended_at"))
            if start.tzinfo is None or end.tzinfo is None or end < start:
                return []
        except (ValueError, TypeError):
            return []
    return rows


def _advance(old, program, now):
    rows = _windows(old)
    version = canonical_sha256(program)
    stamp = now.isoformat()
    if rows and rows[0]["version"] == version:
        last_check = datetime.fromisoformat(old["report"]["checked_at"])
        if timedelta(0) <= now - last_check < _MAX_AGE:
            rows[0]["ended_at"] = max(rows[0]["ended_at"], stamp)
            return rows
    # Do not silently include unobserved gaps in a window, even on the same version.
    return [{"version": version, "started_at": stamp, "ended_at": stamp,
             **dict.fromkeys(_STAGES, 0)}, *rows[:3]]


def owner_report(directory, *, scopes=None):
    doc = _load(directory)
    if not doc or (scopes is not None and doc.get("scopes") != sorted(scopes)):
        return {}
    report = doc["report"]
    return {"checked_at": report["checked_at"], "impact": _windows(doc),
            **{k: report[k] for k in (*_COUNTERS, *_HOLDOUT) if k in report}}


def update(engine, directory, scopes, cases, corrections, now):
    if not scopes:
        raise ValueError("private decision scope required")
    with private_file_lock(directory / (_FILE + ".workflow")):
        old = _load(directory)
        if old.get("scopes") != sorted(scopes):
            old = {}
        reference = old.get("program", empty())
        program, before, after, size, base, candidate = validated_evolution(cases, reference)
        counts = dict(observations=sum(c.kind == "service" for c in cases),
                      rejected=sum(c.kind == "service" and c.negative for c in cases),
                      incomplete=sum(c.kind == "work" and c.negative for c in cases),
                      clarifications=sum(c.kind == "clarification" for c in cases),
                      holdout_count=size, holdout_before=base, holdout_after=candidate,
                      corrections=corrections, cases=len(cases), before=before, after=after,
                      rules=len(program["fields"]) + len(program["pressure"]))
        # A second pass on unchanged evidence should not erase the last comparison.
        suite = canonical_sha256([[c.kind, c.negative, list(c.fields), c.calls, c.limit, c.group] for c in cases])
        if after == before and old.get("suite") == suite and old.get("program") == program:
            for name in ("before", *_HOLDOUT):
                counts[name] = old["report"].get(name, counts[name])
        report = {**counts, "uses": old.get("report", {}).get("uses", 0), "checked_at": now.isoformat()}
        impact = _advance(old, program, now)
        doc = {"program": program, "suite": suite, "report": report, "scopes": sorted(scopes),
               "impact": impact}
        version = impact[0]["version"]
        selected = None
        if after > before:
            selected = engine.record_aide2_node(tree_id="core_outcome_decisions", target_kind="core_policy",
                goal="Herken mislukte dienstresultaten en dreigend onvoltooid werk", stage="improve",
                hypothesis="Verbeter de beslissing op herhaalde uitkomsten zonder verlies op eerdere controles",
                passed=True, score=candidate / size, candidate_sha256=version,
                metrics={**counts, "evidence_sha256": suite, "suite_sha256": suite})
        _save(directory, doc)
        if _load(directory) != doc:
            raise RuntimeError("decision policy readback failed")
        # Register selection only after the installed policy passed readback.
        # A previous score on another suite is not the reference for this set.
        if selected is not None:
            engine.select_tested_skill(selected, version)
        return report


def _active(turn):
    if (guest_turn(turn) or turn.audience.kind != "private_person" or turn.audience.principal_id != turn.principal_id
            or turn.project_id is not None or turn.observation_binding is not None):
        return None
    directory = core_model_provider_dir()
    doc = _load(directory)
    scope = scope_key(turn.tenant_id, turn.installation_id, turn.principal_id)
    if scope not in doc.get("scopes", []):
        return None
    age = datetime.now(UTC) - datetime.fromisoformat(doc["report"]["checked_at"])
    if not timedelta(0) <= age < _MAX_AGE:
        return None
    return directory, doc


def _result(receipt):
    """Check only the directly requested step. A transport ack is not service proof."""
    data = receipt.output
    if (only_discovery(receipt) or data.get("action_admitted") is False
            or data.get("source") == "stored_connector_result"
            or receipt.call.name in {"start_delegated_work", "start_background_research",
                                     "start_digital_work", "schedule_digital_work"}):
        return None
    if data.get("status") != "verified":
        return None
    if receipt_failures(receipt):
        return "failed"
    if data.get("external_state_verified") is False:
        return None
    proof = data.get("proof")
    evidence = proof.get("evidence") if isinstance(proof, dict) else None
    observation = evidence.get("observation") if isinstance(evidence, dict) else None
    for value in (data.get("result"), data.get("operation_result"), observation):
        if service_case(value) is not None:
            return "verified"
    return None


class DecisionMeasurement:
    """One matched decision, never a request identifier, conversation or tool payload."""

    def __init__(self, directory, doc):
        self.directory = directory
        self.scopes = doc["scopes"]
        windows = _windows(doc)
        self.window = (windows[0]["version"], windows[0]["started_at"]) if windows else None
        self.stage = None
        self._record("pending")

    def _record(self, state):
        if self.window is None:
            return
        try:
            with private_file_lock(self.directory / (_FILE + ".workflow")):
                doc = _load(self.directory)
                if self.scopes != doc.get("scopes"):
                    return
                for index, row in enumerate(_windows(doc)):
                    if (row["version"], row["started_at"]) != self.window:
                        continue
                    if state == "pending":
                        row["opportunities"] += 1
                    elif state in ("changed", "unchanged", "bypassed"):
                        row["pending"] -= 1
                        if state != "bypassed":
                            row["advised"] += 1
                            doc["report"]["uses"] += 1
                    row[state] += 1
                    if index == 0:
                        row["ended_at"] = max(row["ended_at"], datetime.now(UTC).isoformat())
                    if not _windows(doc):
                        return
                    _save(self.directory, doc)
                    self.stage = state
                    return
        except Exception as error:
            _LOG.warning("AIDE2 decision counter unavailable type=%s", type(error).__name__)

    def bypass(self):
        if self.stage == "pending":
            self._record("bypassed")

    def advised(self, *, changed):
        if self.stage == "pending":
            self._record("changed" if changed else "unchanged")

    def result(self, requested, receipt):
        if self.stage not in ("changed", "unchanged"):
            return
        try:
            result = _result(receipt) if requested == receipt.call else None
            if result is not None:
                self._record(("unchanged_" if self.stage == "unchanged" else "") + result)
        except Exception as error:
            _LOG.warning("AIDE2 step result unavailable type=%s", type(error).__name__)
        finally:
            self.stage = None


def decision_for(turn, receipt, recent=(), *, calls=None, limit=None):
    """Apply only typed, tested decisions inside the already authorized model turn."""
    try:
        fields = receipt_failures(receipt)
        recheck = revisit(turn, recent) if receipt is None and calls is None else None
        if not fields and calls is None and not recheck:
            return (), None
        active = _active(turn)
        if active is None:
            return (), None
        directory, doc = active
        program = doc["program"]
        advice = []
        if recheck in program["fields"]:
            advice.append("Herlees de vorige vraag en jouw antwoord. Bepaal precies wat nu wordt verduidelijkt, "
                          "behoud de rest van het doel en controleer de betwiste aanname bij de bron. "
                          "Een herformulering is geen nieuwe toestemming. Herhaal geen uitgevoerde handeling.")
        if set(fields).intersection(program["fields"]):
            advice.append("Dienstfout vastgesteld na technisch geslaagde overdracht. Het gevraagde resultaat "
                          "ontbreekt. Gebruik een andere toegestane bron of herstel de invoer. Controleer een "
                          "mogelijke wijziging eerst alleen-lezen. Herhaal geen onzekere actie. Bij ontbrekende "
                          "toegang gebruik je de bestaande koppelroute. Geef geen succesmelding zonder bewijs.")
        if any(limit == ceiling and type(calls) is int and calls >= threshold
               for ceiling, threshold in program["pressure"]):
            advice.append("Verhoogd risico op onvoltooid werk. Rond de vereiste controle en oplevering eerst af. "
                          "Sla concreet resultaat en open stappen nu op. Stop optioneel verkennen. Laat verplichte "
                          "stappen staan en benut een andere toegestane bron bij een blokkade.")
        return tuple(advice), DecisionMeasurement(directory, doc) if advice else None
    except Exception as error:
        _LOG.warning("AIDE2 decision unavailable type=%s", type(error).__name__)
        return (), None

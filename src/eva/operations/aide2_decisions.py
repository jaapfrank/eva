"""Persist the closed AIDE² decision program. No payloads, free text or tool arguments."""
from __future__ import annotations

from datetime import datetime, UTC, timedelta
import logging

from eva.application.task_runtime import engine as native_engine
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
_MAX_AGE = timedelta(minutes=30)


def _windows(doc):
    return native_engine().decision_windows(doc)


def owner_report(directory, *, scopes=None):
    doc = _load(directory)
    if not doc or (scopes is not None and doc.get("scopes") != sorted(scopes)):
        return {}
    report = doc["report"]
    extra = {}
    if scopes and directory.parts[-2:] == ("work", "model-providers"):
        from eva.operations.aide2_engine import Aide2SelfEvolutionEngine
        from eva.operations.aide2_practice import totals
        extra["practice"] = totals(Aide2SelfEvolutionEngine(runtime_root=directory.parent.parent), set(scopes))
    return {"checked_at": report["checked_at"], "impact": _windows(doc), **extra,
            **{k: report[k] for k in (*_COUNTERS, *_HOLDOUT) if k in report}}


def update(engine, directory, scopes, cases, corrections, now):
    if not scopes:
        raise ValueError("private decision scope required")
    with private_file_lock(directory / (_FILE + ".workflow")):
        old = _load(directory)
        if old.get("scopes") != sorted(scopes):
            old = {}
        reference = old.get("program", empty())
        comparison = validated_evolution(cases, reference)
        _, before, after, size, _, candidate = comparison
        doc, counts = native_engine().decision_update(old, cases, corrections, comparison, sorted(scopes), now, _MAX_AGE)
        suite, report = doc["suite"], doc["report"]
        version = doc["impact"][0]["version"]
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
    from eva.application.practice_skill import is_read_evidence
    return native_engine().decision_result(receipt, only_discovery, receipt_failures, service_case, is_read_evidence)


def same_subject(original, requested):
    from eva.application.practice_skill import subject
    source = subject(original)
    return bool(source) and source == subject(requested)


def _related(practice, requested):
    if practice.signal == "correction":
        return False
    if practice.signal != "tool_detour":
        return same_subject(practice.original.call, requested)
    tools = practice.original.output["proof"]["evidence"]["observation"]["tools"]
    if requested.name == "use_connector_tool":
        key, value = "tool_id", requested.arguments.get("tool_id")
    else:
        key, value = "name", requested.name
    return bool(value) and isinstance(tools, list) and any(
        isinstance(tool, dict) and tool.get(key) == value for tool in tools)


class DecisionMeasurement:
    """One matched decision, never a request identifier, conversation or tool payload."""

    def __init__(self, directory, doc, practice=None):
        self.practice = practice
        self.directory = directory
        self.scopes = doc["scopes"]
        windows = _windows(doc)
        self.window = (windows[0]["version"], windows[0]["started_at"]) if windows else None
        self.stage = None
        self._record("pending")

    def _record(self, state, elapsed_ms=None, usage=None):
        if self.window is None:
            return
        try:
            with private_file_lock(self.directory / (_FILE + ".workflow")):
                doc = _load(self.directory)
                if native_engine().decision_record(doc, self.scopes, self.window, state, elapsed_ms, usage,
                                                   datetime.now(UTC).isoformat()):
                    _save(self.directory, doc)
                    self.stage = state
        except Exception as error:
            _LOG.warning("AIDE2 decision counter unavailable type=%s", type(error).__name__)

    def bypass(self):
        if self.stage == "pending":
            self._record("bypassed")

    def advised(self, *, changed, elapsed_ms=None, usage=None):
        if self.stage == "pending":
            self._record("changed" if changed else "unchanged", elapsed_ms, usage)
            if self.practice is not None and self.stage in ("changed", "unchanged"):
                try:
                    self.practice.record(elapsed_ms, usage)
                except Exception as error:
                    _LOG.warning("AIDE2 practice counter unavailable type=%s", type(error).__name__)

    def result(self, requested, receipt):
        if self.stage not in ("changed", "unchanged"):
            return
        try:
            result = _result(receipt) if requested == receipt.call else None
            if result is not None:
                final = ("unchanged_" if self.stage == "unchanged" else "") + result
                self._record(final)
                if self.stage == final and self.practice is not None:
                    from eva.application.practice_skill import is_read_evidence
                    proof = receipt.output.get("proof")
                    evidence = proof.get("evidence") if isinstance(proof, dict) else None
                    if (receipt.output.get("durable") is True and is_read_evidence(evidence)
                            and receipt.output.get("external_state_verified") is not False
                            and _related(self.practice, requested)):
                        self.practice.record(outcome=result)
        except Exception as error:
            _LOG.warning("AIDE2 step result unavailable type=%s", type(error).__name__)
        finally:
            self.stage = None


def decision_for(turn, receipt, recent=(), *, calls=None, limit=None, previous=None):
    """Apply only typed, tested decisions inside the already authorized model turn."""
    try:
        fields = receipt_failures(receipt)
        recheck = revisit(turn, recent) if receipt is None and calls is None else None
        from eva.application.practice_skill import feature
        signal = feature(receipt, previous, recheck) if calls is None and not fields else ""
        if not fields and calls is None and not recheck and not signal:
            return (), None
        active = _active(turn)
        if active is None:
            return (), None
        directory, doc = active
        program = doc["program"]
        advice = []
        practice = None
        if signal and directory.parts[-2:] == ("work", "model-providers"):
            try:
                from eva.application.practice_skill import attempt_key
                from eva.operations.aide2_engine import Aide2SelfEvolutionEngine
                from eva.operations.aide2_practice import PracticeUse, hint
                engine = Aide2SelfEvolutionEngine(runtime_root=directory.parent.parent)
                scope = scope_key(turn.tenant_id, turn.installation_id, turn.principal_id)
                text, node_id, kind, key = hint(engine, scope, signal)
                if text:
                    origin = receipt.call.call_id if receipt else recent[-1].source_turn_sha256
                    digest = attempt_key(scope, turn.conversation_id, turn.message_id, origin)
                    practice = PracticeUse(engine, scope, kind, node_id, key, digest, receipt)
                    advice.append(text)
            except Exception as error:
                _LOG.warning("AIDE2 practice unavailable type=%s", type(error).__name__)
        selected = native_engine().decision_advice(program, fields, recheck, calls, limit, advice)
        return selected, DecisionMeasurement(directory, doc, practice) if selected else None
    except Exception as error:
        _LOG.warning("AIDE2 decision unavailable type=%s", type(error).__name__)
        return (), None

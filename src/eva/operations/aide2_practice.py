"""Private rehearsal in the existing AIDE² incident log and skill tree."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from time import monotonic
from datetime import datetime, UTC, timedelta
import logging
from typing import Any

from eva.application.task_runtime import engine as native_engine
from eva.application.conversation import ConversationTurn
from eva.application.orchestration import ToolProofObservation, ToolRequest
from eva.application.practice_skill import ROUTES, comparison, package, rules
from eva.contracts.canonical_json import canonical_sha256
from eva.operations.aide2_engine import Aide2SelfEvolutionEngine as Engine

Record = dict[str, Any]
_LOG = logging.getLogger(__name__)
_HINT = {
    "readback": "Controleer de afwijking via een toegestane onafhankelijke teruglezing. Herhaal geen wijziging.",
    "check_proof": "Controleer eerst of het ontbrekende bewijs inmiddels beschikbaar is. Herhaal de actie niet.",
    "continue": "Benut de gecontroleerde lezing alleen binnen het huidige mandaat. Hervat bij het ontbrekende deel.",
    "reuse": "Benut de gevonden mogelijkheden. Herhaal geen identieke verkenning zonder nieuwe aanleiding.",
    "revisit": ("Herlees de vorige vraag en jouw antwoord. Behoud het doel en controleer de betwiste "
                "aanname bij de bron. Een herformulering is geen nieuwe toestemming. "
                "Herhaal geen uitgevoerde handeling."),
}


def _tree(scope: str) -> str:
    return "practice_" + scope[:48]


def _selected(tree: Record) -> Record:
    for node in tree.get("nodes", []):
        if node["node_id"] == tree.get("best_node_id") and node["passed"] is True:
            signals = tuple(node["metrics"]["signals"])
            if (node["candidate_sha256"] == package(signals).sha256
                    and node["metrics"].get("routes") == rules(signals)):
                return node
    return {}


def sync(engine: Engine, rows: list[Record], executor: Any) -> None:
    # Each input is a complete, bounded snapshot, including expiry and revocation.
    snapshot, confirmations, recovered = native_engine().practice_input(rows, ROUTES)
    stamp = datetime.now(UTC).isoformat()
    with engine.state_lock():
        doc = engine._load_state_unlocked()
        groups, changed = native_engine().practice_sync(doc, snapshot, confirmations, recovered, _selected, stamp)
        if changed:
            engine._save_state_unlocked(doc)
    for tid, signals in groups.items():
        tree = doc["trees"].get(tid, {})
        chosen = _selected(tree)
        previous = tuple(chosen.get("metrics", {}).get("signals", ()))
        proposed = tuple(sorted(signals))
        if set(previous) == signals:
            continue
        evidence = sorted(k for k, r in snapshot.items() if _tree(r["scope_sha256"]) == tid)
        last = tree.get("nodes", [{}])[-1]
        digest = canonical_sha256([*evidence])
        if last.get("metrics", {}).get("evidence_sha256") == digest and last.get("passed") is False:
            continue
        try:
            if executor is None:
                from eva.adapters.connectors.procedure_execution import configured_procedure_executor
                executor = configured_procedure_executor()
            if executor is None:
                return
            # Rebuild the incumbent from the still authorized signals only.
            baseline = tuple(s for s in previous if s in signals)
            result = comparison(executor, baseline, proposed)
        except Exception as exc:
            _LOG.warning("AIDE2 skill rehearsal unavailable type=%s", type(exc).__name__)
            return
        result["metrics"].update(signals=list(proposed), evidence_sha256=digest)
        trial = engine.record_aide2_node(
            tree_id=tid, target_kind="skill_package", stage="improve" if chosen else "draft",
            goal="Controle van de eerstvolgende herstelstap",
            hypothesis="Selecteer bestaand bewijs vóór nieuwe uitvoering bij " + ", ".join(proposed),
            parent_node_id=last.get("node_id", ""), **result)
        if result["passed"]:
            engine.select_tested_skill(trial, package(proposed).sha256)


def _match(doc: Record, scope: str, signal: str, selected: Record | None = None) -> tuple[Record, Record] | None:
    node = selected if selected is not None else _selected(doc["trees"].get(_tree(scope), {}))
    return native_engine().practice_match(doc, node, scope, signal, ROUTES, datetime.now(UTC), timedelta(minutes=30))


def bind_proposal(turn: Any, args: Record) -> bool:
    """Bind the host-authorized private turn to the exact local draft, never to a model-supplied scope."""
    from eva.operations.aide2_decisions import _active, scope_key
    active = _active(turn)
    if not active or active[0].parts[-2:] != ("work", "model-providers"):
        return False
    scope = scope_key(turn.tenant_id, turn.installation_id, turn.principal_id)
    return _proposal(Engine(runtime_root=active[0].parent.parent), args, scope)


def eligible(engine: Engine, args: Record) -> bool:
    return _proposal(engine, args, None)


def _proposal(engine: Engine, args: Record, scope: str | None) -> bool:
    if args.get("actie") != "stel_kern_pr_voor":
        return False
    with engine.state_lock():
        doc = engine._load_state_unlocked()
        for item in doc["incidents"]:
            if item.get("incident_id") != args.get("doel_pad_of_id") or "practice" not in item:
                continue
            row = item["practice"]
            if scope is not None and row["scope_sha256"] != scope:
                return False
            pair = _match(doc, row["scope_sha256"], row["signal"])
            if not pair or pair[0] is not item or item.get("failed_node") != pair[1]["node_id"]:
                return False
            digest = canonical_sha256([row["scope_sha256"], pair[1]["node_id"], args])
            now = datetime.now(UTC)
            if scope is not None:
                item["draft"] = {"digest": digest, "at": now.isoformat()}
            else:
                pending = item.pop("draft", {})
                if pending.get("digest") != digest or not (
                        timedelta(0) <= now - datetime.fromisoformat(pending["at"]) < timedelta(minutes=2)):
                    return False
            engine._save_state_unlocked(doc)
            return True
    return False


def hint(engine: Engine, scope: str, feature: str) -> tuple[str, str, str, str]:
    with engine.state_lock():
        doc = engine._load_state_unlocked()
        selected = _selected(doc["trees"].get(_tree(scope), {}))
        route = selected.get("metrics", {}).get("routes", {}).get(feature)
        signal = next((name for name, value in ROUTES.items() if value == route), "")
        pair = _match(doc, scope, signal, selected)
        if not pair:
            return "", "", "", ""
        item, node = pair
        text = _HINT[route]
        if item.get("failed_node") == node["node_id"]:
            text += " Voor lokaal kernonderzoek is het incident-ID " + item["incident_id"] + "."
        return text, node["node_id"], signal, item["incident_id"]


def totals(engine: Engine, scopes: set[str]) -> dict[str, int]:
    """Only show counters for retained incidents inside the current private binding."""
    with engine.state_lock():
        return native_engine().practice_totals(engine._load_state_unlocked(), scopes)


@dataclass(frozen=True)
class PracticeUse:
    engine: Engine
    scope: str
    signal: str
    node_id: str
    key: str
    attempt: str
    original: Any

    def record(self, elapsed_ms: int | None = None, usage: Any = None, *, outcome: str = "") -> None:
        with self.engine.state_lock():
            doc = self.engine._load_state_unlocked()
            pair = _match(doc, self.scope, self.signal)
            if pair and native_engine().practice_record(pair[0], pair[1], self, elapsed_ms, usage, outcome):
                self.engine._save_state_unlocked(doc)


Readback = Callable[[ToolRequest, ToolProofObservation], Awaitable[ToolProofObservation | None]]


async def recheck_conflict(
    turn: ConversationTurn, request: ToolRequest, first: ToolProofObservation,
    retry: Readback,
    ensure_running: Callable[[ConversationTurn], None],
) -> ToolProofObservation:
    """Apply a selected readback skill to an opt-in provider, never repeat a dispatch."""
    from eva.application.background_execution import background_execution_namespace
    from eva.application.cancellation import check_cancellation, WorkInterrupted
    from eva.application.conversation import ConversationConflict, ConversationStopped
    from eva.application.practice_skill import attempt_key
    from eva.application.voice_context import current_voice_context
    from eva.operations.aide2_decisions import _active, scope_key

    if (first.disposition != "conflict" or current_voice_context() is not None
            or background_execution_namespace(turn) is not None
            or turn.conversation_id.startswith(("household:", "telegram:-"))):
        return first
    try:
        active = _active(turn)
        if not active or active[0].parts[-2:] != ("work", "model-providers"):
            return first
        scope = scope_key(turn.tenant_id, turn.installation_id, turn.principal_id)
        engine = Engine(runtime_root=active[0].parent.parent)
        _, node, kind, key = hint(engine, scope, "failed:verification_conflict")
        if not node or kind != "conflict":
            return first
        digest = attempt_key(scope, turn.conversation_id, turn.message_id, request.operation_id)
        use = PracticeUse(engine, scope, kind, node, key, digest, None)
        started = monotonic()
        await asyncio.to_thread(ensure_running, turn)
        check_cancellation()
        try:
            second = await asyncio.wait_for(retry(request, first), timeout=0.65)
        except (WorkInterrupted, ConversationConflict, ConversationStopped):
            raise
        except (OSError, RuntimeError, ValueError):
            second = first
        check_cancellation()
        if second is None:
            return first
        await asyncio.to_thread(ensure_running, turn)
        check_cancellation()
        use.record(round(1000 * (monotonic() - started)))
        if second.disposition != "verified" or second.observed != request.expected_proof:
            return replace(first, evidence={**first.evidence, "practice_readback": {"unresolved": True}})
        # Credit only after the retained PostgreSQL proof has been independently replayed.
        return replace(second, evidence={**second.evidence, "practice_readback": {
            "previous": first.evidence, "observed": first.observed}})
    except (WorkInterrupted, ConversationConflict, ConversationStopped):
        raise
    except Exception as error:
        _LOG.warning("AIDE2 readback unavailable type=%s", type(error).__name__)
        return first

"""Private rehearsal in the existing AIDE² incident log and skill tree."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from time import monotonic
from datetime import datetime, UTC, timedelta
import logging
import re
from typing import Any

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


def _id(row: Record) -> str:
    if (set(row) != {"event_sha256", "scope_sha256", "signal", "outcome", "task_outcome", "steps", "elapsed_ms"}
            or any(not re.fullmatch("[a-f0-9]{64}", row[k]) for k in ("scope_sha256", "event_sha256"))
            or row["signal"] not in ROUTES or row["outcome"] not in {"step_failed", "step_verified", "corrected"}
            or row["task_outcome"] not in {"reply_committed", "unknown"}
            or any(type(row[k]) is not int or row[k] < 0 for k in ("steps", "elapsed_ms"))):
        raise ValueError("invalid practice observation")
    return "inc_" + canonical_sha256([row["scope_sha256"], row["event_sha256"], row["signal"]])[:32]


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
    confirmations: dict[tuple[str, str, str], str] = {}
    recovered: set[tuple[str, str, str]] = set()
    snapshot: dict[str, Record] = {}
    for raw in rows:
        row = dict(raw)
        confirmation = row.pop("recheck", None)
        snapshot[_id(row)] = row
        if confirmation is not None:
            digest, outcome = confirmation
            if (not re.fullmatch("[a-f0-9]{64}", digest)
                    or outcome not in ("failed", "verified", "unresolved")):
                raise ValueError("invalid practice proof")
            identity = (row["scope_sha256"], row["signal"], digest)
            confirmations[identity] = outcome
            if row["signal"] == "conflict" and row["outcome"] == "step_verified" and outcome == "verified":
                recovered.add(identity)
    if len(rows) > 64 or len(snapshot) != len(rows):
        raise ValueError("unbounded or duplicate practice records")
    groups: dict[str, set[str]] = {}
    stamp = datetime.now(UTC).isoformat()
    with engine.state_lock():
        doc = engine._load_state_unlocked()
        old = {i["incident_id"]: i for i in doc["incidents"] if "practice" in i}
        incidents = [i for i in doc["incidents"] if "practice" not in i]
        for key, row in snapshot.items():
            tid = _tree(row["scope_sha256"])
            groups.setdefault(tid, set()).add(row["signal"])
            item = old.get(key, dict(incident_id=key, source="outcome_replay", status="open",
                                     first_seen_at=stamp, occurrences=1))
            item.update(practice=row, last_seen_at=stamp)
            if item.get("attempts"):
                # Recompute from the retained pair. Losing either source revokes its result and draft.
                scope, signal = row["scope_sha256"], row["signal"]
                node = _selected(doc["trees"].get(tid, {}))
                item["attempts"] = [use for use in item["attempts"] if (scope, signal, use["digest"]) in confirmations]
                for use in item["attempts"]:
                    result = confirmations[scope, signal, use["digest"]]
                    # Non-correction checks must agree with the live resource and receipt checks.
                    if (scope, signal, use["digest"]) in recovered:
                        use["outcome"] = "verified"
                    elif signal == "correction" or result != use["outcome"]:
                        use["outcome"] = result if signal == "correction" else "unresolved"
                last = next((use for use in reversed(item["attempts"])
                             if use["outcome"] != "unresolved" and use["node"] == node.get("node_id")), None)
                if last and last["outcome"] == "failed":
                    item["failed_node"] = last["node"]
                else:
                    item.pop("failed_node", None)
                    item.pop("draft", None)
            incidents.append(item)
        doc["incidents"] = incidents
        for tid in list(doc["trees"]):
            if tid.startswith("practice_") and tid not in groups:
                del doc["trees"][tid]
        if old or snapshot:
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


def _match(doc: Record, scope: str, signal: str) -> tuple[Record, Record] | None:
    node = _selected(doc["trees"].get(_tree(scope), {}))
    if signal not in node.get("metrics", {}).get("signals", ()):
        return None
    latest = None
    for incident in reversed(doc["incidents"]):
        row = incident.get("practice")
        if not row or row["scope_sha256"] != scope or row["signal"] != signal:
            continue
        age = datetime.now(UTC) - datetime.fromisoformat(incident["last_seen_at"])
        if (not timedelta(0) <= age < timedelta(minutes=30) or incident["incident_id"] != _id(row)
                or incident.get("status") != "open"):
            continue
        if incident.get("failed_node") == node["node_id"]:
            return incident, node
        if latest is None:
            latest = incident
    return (latest, node) if latest is not None else None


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
        pair = _match(doc, scope, signal)
        if not pair:
            return "", "", "", ""
        item, node = pair
        text = _HINT[route]
        if item.get("failed_node") == node["node_id"]:
            text += " Voor lokaal kernonderzoek is het incident-ID " + item["incident_id"] + "."
        return text, node["node_id"], signal, item["incident_id"]


_COST = ("timed", "elapsed_ms", "measured", "input_tokens", "output_tokens", "tool_calls")


def totals(engine: Engine, scopes: set[str]) -> dict[str, int]:
    """Only show counters for retained incidents inside the current private binding."""
    result: dict[str, int] = dict.fromkeys(("incidents", "trials", "advised", "verified", "failed", "unresolved", *_COST), 0)
    with engine.state_lock():
        doc = engine._load_state_unlocked()
        for scope in scopes:
            result["trials"] += len(doc["trees"].get(_tree(scope), {}).get("nodes", []))
        for item in doc["incidents"]:
            if item.get("practice", {}).get("scope_sha256") not in scopes:
                continue
            result["incidents"] += 1
            for use in item.get("attempts", []):
                result["advised"] += 1
                result[use["outcome"]] += 1
                for field in _COST:
                    result[field] += use.get(field, 0)
    return result


def _finish(item: Record, node: Record, use: Record, outcome: str) -> None:
    if (outcome not in {"verified", "failed"} or use["outcome"] != "unresolved"
            or use["node"] != node.get("node_id")):
        return
    use["outcome"] = outcome
    # Late proof must not override a more recent decision.
    if use is next(a for a in reversed(item["attempts"]) if a["outcome"] != "unresolved"):
        item.pop("draft", None)
        if outcome == "failed":
            item["failed_node"] = use["node"]
        else:
            item.pop("failed_node", None)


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
            if not pair or pair[1]["node_id"] != self.node_id or pair[0]["incident_id"] != self.key:
                return
            item, node = pair
            attempts = item.setdefault("attempts", [])
            prior = next((a for a in attempts if a["digest"] == self.attempt), None)
            if outcome:
                if not prior or self.signal == "correction":
                    return  # Only the retained PostgreSQL pair can confirm a correction.
                _finish(item, node, prior, outcome)
            elif not prior:
                use: Record = dict(digest=self.attempt, node=self.node_id, outcome="unresolved")
                if type(elapsed_ms) is int and elapsed_ms >= 0:
                    use.update(timed=1, elapsed_ms=elapsed_ms)
                if getattr(usage, "measurement", None) == "measured":
                    use.update(measured=1, input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                               tool_calls=usage.tool_calls)
                attempts.append(use)
                del attempts[:-32]
                if not any(a["outcome"] == "failed" for a in attempts):
                    item.pop("draft", None)
                    item.pop("failed_node", None)
            else:
                return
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

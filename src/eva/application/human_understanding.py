"""Typed provisional learning records carried by existing conversation memory."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any

from eva.application.memory import ConversationMemoryDocument
from eva.contracts.canonical_json import canonical_json_bytes, canonical_sha256

CONTENT_PREFIX = "Eva human understanding v1\n"
EVIDENCE_PREFIX = "human-understanding:"
MAX_LEARNING_RECORDS = 8
_ARGUMENT_FIELDS = frozenset({
    "kind", "interpretation", "uncertainty_reason", "review_at", "outcome",
    "previous_source_ref", "previous_evidence_ref",
})
_RECORD_FIELDS = _ARGUMENT_FIELDS | {"version", "source_text_sha256", "recorded_at"}
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def validate_feedback_application(value, *, source=None):
    """One provisional, source-bound explanation of a changed initiative choice."""
    dimensions = ("usefulness", "timing", "nuisance")
    fields = {"intent_id", "feedback_sha256", "adjustment"} | set(dimensions) | {
        key + "_quote" for key in dimensions}
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError("feedback application fields differ")
    if (not isinstance(value["intent_id"], str) or not 1 <= len(value["intent_id"]) <= 200
            or not isinstance(value["feedback_sha256"], str)
            or not _SHA256.fullmatch(value["feedback_sha256"])
            or not isinstance(value["adjustment"], str)
            or not 1 <= len(value["adjustment"].strip()) <= 400):
        raise ValueError("feedback application reference differs")
    for key in dimensions:
        rating, quote = value[key], value[key + "_quote"]
        if (not isinstance(rating, str) or rating not in {"unknown", "positive", "negative", "mixed"}
                or not isinstance(quote, str) or len(quote) > 240
                or (rating == "unknown") != (not quote.strip())):
            raise ValueError("feedback assessment requires actual evidence or unknown")
    if source is not None:
        if (source.get("intent_id") != value["intent_id"]
                or source.get("owner_feedback_sha256") != value["feedback_sha256"]
                or not isinstance(source.get("owner_feedback"), str)
                or any(value[key + "_quote"] and value[key + "_quote"] not in source["owner_feedback"]
                       for key in dimensions)):
            raise ValueError("feedback assessment source differs")
    return dict(value)


def is_human_understanding_reference(value: object) -> bool:
    return (isinstance(value, str) and value.startswith(EVIDENCE_PREFIX)
            and _SHA256.fullmatch(value[len(EVIDENCE_PREFIX):]) is not None)


def _timestamp(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("learning timestamp must be canonical UTC")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise ValueError("learning timestamp must be canonical UTC") from None
    if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != value:
        raise ValueError("learning timestamp must be canonical UTC")
    return value


def _record(payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.keys() != _RECORD_FIELDS:
        raise ValueError("learning record fields differ")
    if type(payload["version"]) is not int or payload["version"] not in (1, 2):
        raise ValueError("learning record version differs")
    if payload["kind"] not in ("person_hypothesis", "expectation", "personality_delta"):
        raise ValueError("learning kind differs")
    for key, maximum in (("interpretation", 1600), ("uncertainty_reason", 600)):
        value = payload[key]
        if not isinstance(value, str) or not value.strip() or len(value) > maximum:
            raise ValueError("learning text is empty or too large")
    if payload["kind"] == "personality_delta" and len(payload["interpretation"]) > 400:
        raise ValueError("personality adjustment must remain compact")
    if payload["outcome"] not in ("open", "confirmed", "refuted", "unknown"):
        raise ValueError("learning outcome differs")
    _timestamp(payload["recorded_at"])
    if payload["review_at"] is not None:
        _timestamp(payload["review_at"])
    elif payload["kind"] == "expectation" and payload["outcome"] not in ("confirmed", "refuted"):
        raise ValueError("unresolved expectation review time is required")
    source, evidence = payload["previous_source_ref"], payload["previous_evidence_ref"]
    if (source is None) != (evidence is None):
        raise ValueError("learning predecessor references must be paired")
    if source is not None:
        if (not isinstance(source, str) or not source.strip() or len(source) > 1024
                or not is_human_understanding_reference(evidence)):
            raise ValueError("learning predecessor reference differs")
    elif (payload["outcome"] in ("confirmed", "refuted")
          or (payload["kind"] == "expectation" and payload["outcome"] != "open")):
        raise ValueError("learning outcome requires a predecessor")
    if (not isinstance(payload["source_text_sha256"], str)
            or _SHA256.fullmatch(payload["source_text_sha256"]) is None):
        raise ValueError("learning source hash differs")
    return dict(payload)


def parse_human_understanding_record(content: str, *, evidence_ref: str) -> dict[str, Any]:
    """Parse exact canonical source bytes; extraction text is never a record."""
    if (not isinstance(content, str) or not content.startswith(CONTENT_PREFIX)
            or len(content.encode("utf-8")) > 16384
            or not is_human_understanding_reference(evidence_ref)):
        raise ValueError("learning source envelope differs")
    try:
        payload = _record(json.loads(content[len(CONTENT_PREFIX):]))
    except (TypeError, json.JSONDecodeError):
        raise ValueError("learning source JSON differs") from None
    if (content != CONTENT_PREFIX + canonical_json_bytes(payload).decode("utf-8")
            or evidence_ref != EVIDENCE_PREFIX + canonical_sha256(payload)):
        raise ValueError("learning source bytes or evidence hash differ")
    return payload


def human_understanding_document_id(*, tenant_id: str, installation_id: str,
                                    principal_id: str, conversation_id: str,
                                    source_ref: str, evidence_ref: str) -> str:
    return EVIDENCE_PREFIX + canonical_sha256([
        tenant_id, installation_id, principal_id, conversation_id, source_ref, evidence_ref,
    ])


def build_human_understanding_document(turn, arguments: dict[str, Any], *,
                                      retention_until: str | None = None,
                                      replay_version: int | None = None) -> ConversationMemoryDocument:
    """Bind model meaning to the current real private ingress and host-owned scope."""
    if (turn.audience.kind != "private_person"
            or turn.audience.principal_id != turn.principal_id
            or turn.observation_binding is not None
            or not isinstance(arguments, dict) or arguments.keys() != _ARGUMENT_FIELDS):
        raise ValueError("learning arguments or private source scope differ")
    from eva.application.preference_feedback import local_preference
    version = 2 if replay_version is None else replay_version
    if version == 2 and local_preference(turn.text, arguments["kind"]):
        raise ValueError("one-off adjustment is outside lasting person context")
    payload = _record({
        **arguments, "version": version, "recorded_at": _timestamp(turn.occurred_at),
        "source_text_sha256": hashlib.sha256(turn.text.encode("utf-8")).hexdigest(),
    })
    evidence_ref = EVIDENCE_PREFIX + canonical_sha256(payload)
    return ConversationMemoryDocument(
        tenant_id=turn.tenant_id, installation_id=turn.installation_id,
        principal_id=turn.principal_id, conversation_id=turn.conversation_id,
        document_id=human_understanding_document_id(
            tenant_id=turn.tenant_id, installation_id=turn.installation_id,
            principal_id=turn.principal_id, conversation_id=turn.conversation_id,
            source_ref=turn.message_id, evidence_ref=evidence_ref),
        content=CONTENT_PREFIX + canonical_json_bytes(payload).decode("utf-8"),
        occurred_at=turn.occurred_at, source_ref=turn.message_id, evidence_ref=evidence_ref,
        privacy_class="confidential", trust="model_inference_unconfirmed",
        audience=turn.audience, project_id=turn.project_id, retention_until=retention_until,
    )


def validate_human_understanding_context(context: object, *, source_ref: str,
                                         evidence_ref: str) -> dict[str, Any]:
    """Validate a host-resolved chain before it enters model context."""
    if (not isinstance(context, dict) or context.keys() != {"contract", "records"}
            or context["contract"] != "EvaHumanUnderstandingContext/v1"
            or not isinstance(context["records"], list)
            or not 1 <= len(context["records"]) <= MAX_LEARNING_RECORDS):
        raise ValueError("learning context differs")
    selected = (source_ref, evidence_ref)
    first = context["records"][0]
    if not isinstance(first, dict):
        raise ValueError("learning context reference differs")
    source_ref, evidence_ref = first.get("source_ref"), first.get("evidence_ref")
    seen, child = set(), None
    for item in context["records"]:
        if not isinstance(item, dict) or item.keys() != {"source_ref", "evidence_ref", "record"}:
            raise ValueError("learning context reference differs")
        record = _record(item["record"])
        ref = (item["source_ref"], item["evidence_ref"])
        if (ref != (source_ref, evidence_ref) or ref in seen
                or evidence_ref != EVIDENCE_PREFIX + canonical_sha256(record)
                or (child is not None and (record["kind"] != child["kind"]
                    or record["recorded_at"] >= child["recorded_at"]))):
            raise ValueError("learning context chain differs")
        seen.add(ref)
        child = record
        source_ref, evidence_ref = record["previous_source_ref"], record["previous_evidence_ref"]
    if source_ref is not None or evidence_ref is not None or selected not in seen:
        raise ValueError("learning context dependency is absent")
    return context


def _learning_heads(memory):
    """Resolve overlaps before ranking, including corrections outside the display budget."""
    heads, replaced = {}, set()
    for index, fact in enumerate(memory.confirmed_facts):
        value = fact.value
        if not isinstance(value, dict) or value.get("learning_context") is None:
            continue
        provenance = value.get("reference_provenance", {})
        if not isinstance(provenance, dict):
            continue
        try:
            records = validate_human_understanding_context(value["learning_context"],
                source_ref=provenance.get("source_ref", fact.source_ref),
                evidence_ref=provenance.get("evidence_ref", fact.evidence_ref))["records"]
        except (ValueError, TypeError, KeyError):
            continue
        head = records[0]
        heads[index] = (fact.subject, head["source_ref"], head["evidence_ref"])
        replaced.update((fact.subject, r["source_ref"], r["evidence_ref"]) for r in records[1:])
    return heads, replaced


def current_person_context(memory, *, maximum_bytes: int = 8192) -> dict[str, Any]:
    """Project current, already source-checked memory; never infer another profile.

    Native Hindsight observations provide synthesis. Typed records provide exact
    corrections and expectations. Neither becomes a proven trait or a mandate.
    Unbound legacy facts stay in ordinary recall, outside this current view.
    """
    result = {
        "contract": "EvaCurrentPersonContext/v1",
        "as_of": memory.recall.requested_valid_at,
        "coverage": "selected_current_sources_only",
        "history_deferred": memory.recall.projection_version == "conversation-not-retrieved-v1",
        "is_execution_permission": False,
        "entries": [],
        "omitted_by_limit": 0,
    }
    seen = set()
    heads, replaced = _learning_heads(memory)
    for index, fact in enumerate(memory.confirmed_facts):
        value = fact.value
        if not isinstance(value, dict):
            continue
        learning = value.get("learning_context")
        entry = None
        if learning is not None:
            key = heads.get(index)
            if key is None or key in replaced:
                continue
            head = learning["records"][0]
            record = head["record"]
            entry = {
                "fact_id": fact.fact_id, "kind": record["kind"],
                "text": record["interpretation"], "recorded_at": record["recorded_at"],
                "epistemic_status": "model_inference_unconfirmed",
                "outcome": record["outcome"], "uncertainty_reason": record["uncertainty_reason"],
                "source_refs": [{"principal_id": fact.subject,
                    "source_ref": head["source_ref"], "evidence_ref": head["evidence_ref"],
                    "source_text_sha256": record["source_text_sha256"]}],
                "supersedes": None if record["previous_source_ref"] is None else {
                    "source_ref": record["previous_source_ref"],
                    "evidence_ref": record["previous_evidence_ref"]},
                "review_at": record["review_at"],
                "review_due": bool(record["review_at"] is not None
                    and record["outcome"] in ("open", "unknown")
                    and record["review_at"] <= memory.recall.requested_valid_at),
            }
        elif fact.predicate == "memory.observation":
            sources = value.get("observation_sources")
            refs = value.get("observation_source_refs")
            if (not isinstance(sources, list) or not 1 <= len(sources) <= 3
                    or not isinstance(refs, list) or len(sources) != len(refs)
                    or value.get("semantic_trust") != "model_inference_unconfirmed"
                    or not isinstance(value.get("text"), str)):
                continue
            keys = ("principal_id", "source_ref", "evidence_ref")
            if any(not isinstance(s, dict) or not isinstance(ref, dict)
                    or any(not isinstance(s.get(k), str) or s.get(k) != ref.get(k) for k in keys)
                    or not (isinstance(s.get("text"), str) or (s.get("raw_state") == "compacted"
                        and s.get("text") is None and isinstance(s.get("content_sha256"), str)
                        and _SHA256.fullmatch(s["content_sha256"])))
                    for s, ref in zip(sources, refs)):
                continue
            try:
                for source in sources:
                    if _timestamp(source.get("occurred_at")) > memory.recall.requested_valid_at:
                        raise ValueError("future observation source")
            except ValueError:
                continue
            key = ("observation", fact.fact_id)
            entry = {
                "fact_id": fact.fact_id, "kind": "native_observation",
                "text": value["text"], "recorded_at": value.get("source_observed_at"),
                "epistemic_status": "model_inference_unconfirmed",
                "source_refs": [{**{k: s[k] for k in keys},
                    "source_text_sha256": (s["content_sha256"] if s.get("raw_state") == "compacted"
                        else hashlib.sha256(s["text"].encode()).hexdigest()),
                    "occurred_at": s["occurred_at"]} for s in sources],
            }
        if entry is None or key in seen:
            continue
        seen.add(key)
        if len(result["entries"]) >= MAX_LEARNING_RECORDS:
            result["omitted_by_limit"] += 1
            continue
        trial = {**result, "entries": [*result["entries"], entry]}
        if len(canonical_json_bytes(trial)) > maximum_bytes - 32:
            result["omitted_by_limit"] += 1
            continue
        result["entries"].append(entry)
    return result


def person_context_fact_ids(memory, context: dict[str, Any]) -> set[str]:
    """Keep projected heads and their superseded versions out of fallback recall."""
    ids = {entry["fact_id"] for entry in context["entries"]}
    heads, replaced = _learning_heads(memory)
    projected = {key for i, key in heads.items() if memory.confirmed_facts[i].fact_id in ids}
    return ids | {memory.confirmed_facts[i].fact_id for i, key in heads.items()
                  if key in replaced or key in projected}


def current_learning_chain(reference, source):
    """Match the selected source to a current revision before projecting its head."""
    from eva.application.preference_feedback import unavailable_preference
    if source is None:
        raise ValueError("learning source missing")
    context = validate_human_understanding_context(
        source.get("learning_context"),
        source_ref=reference[1], evidence_ref=reference[2])
    selected = next(item["record"] for item in context["records"]
                    if (item["source_ref"], item["evidence_ref"]) == reference[1:])
    if selected["recorded_at"] != source["occurred_at"]:
        raise ValueError("learning source time differs")
    if (source.get("raw_state") == "compacted"
            and selected["source_text_sha256"] != source["content_sha256"]):
        raise ValueError("learning compacted source hash differs")
    # Old entries can predate the storage guard. A refutation can itself
    # contain an important revised interpretation, so inspect the head only.
    text = source.get("text")
    head = context["records"][0]
    if head["source_ref"] == reference[1] and unavailable_preference(text, selected):
        raise ValueError("local adjustment cannot become a persistent preference")
    return context


def owner_card_evidence(memory, installation_id: str) -> dict[str, Any]:
    """Keep provenance on disk. Private content requires fresh authority on each turn."""
    context = current_person_context(memory)
    entries = [{
        "source_sha256": canonical_sha256(item["source_refs"]),
        "recorded_at": item["recorded_at"], "epistemic_status": item["epistemic_status"],
        "outcome": item.get("outcome"), "review_at": item.get("review_at"),
        "kind": item["kind"],
    } for item in context["entries"]]
    return {
        "contract": "EvaOwnerPersonCard/v2", "updated_at": context["as_of"],
        "owner_principal_sha256": hashlib.sha256(memory.recall.principal_id.encode()).hexdigest(),
        "scope_sha256": canonical_sha256([memory.recall.tenant_id, installation_id, memory.recall.principal_id]),
        "fact_count": len(entries), "entries": entries, "is_execution_permission": False,
    }

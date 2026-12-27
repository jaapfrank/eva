"""Private host inspection of local builder submissions. Never execute the candidate."""

import sqlalchemy as sa

from eva.adapters.postgres.delegated_work import DelegatedWorkNotFound
from eva.adapters.postgres.operational_timeline import operational_checkpoints, operational_events
from eva.adapters.postgres.self_repair import current_repair_binding
from eva.application.component_improvements import _INSTALLED_ROOT
from eva.application.conversation import ConversationConflict, ConversationStopped
from eva.bootstrap import runtime_repair_host as host
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.delegated_digital_work import DelegatedInitiativeDigitalWorkSpec
from eva.operations.runtime_repair_evaluation import validate_repair_candidate
from eva.operations.runtime_repair_target import local_repair_target, submitted_local_proposal


def call(action: str, *, incident_id: str, scope_sha256: str, **kwargs) -> dict:
    return host.handle_host_repair_request(dict(action=action, incident_id=incident_id,
                                               scope_sha256=scope_sha256, **kwargs))


def _threads(authority, spec_sha: str | None = None) -> list[str]:
    owner = authority.owner
    c, e = operational_checkpoints.c, operational_events.c
    query = sa.select(e.thread_id).join(operational_checkpoints, sa.and_(
        c.tenant_id == e.tenant_id, c.installation_id == e.installation_id, c.thread_id == e.thread_id)
    ).where(e.tenant_id == owner._scope.tenant_id, e.installation_id == owner._scope.installation_id)
    if spec_sha is None:
        query = query.where(e.event_type == "SELF_REPAIR_OBSERVED", c.phase == "repair_investigating",
                            c.status == "waiting_for_proof").order_by(c.updated_at.desc(), e.thread_id).limit(8)
    else:
        query = query.where(e.event_type == "COMPONENT_ACTION_RECORDED", c.phase == "recorded",
                            c.status == "completed", e.payload["data"]["repair_spec_sha256"].astext == spec_sha).limit(2)
    with owner._engine.begin() as conn:
        authority.timeline._scope(conn)
        return list(conn.scalars(query))


def _proposal(authority, spec, binding: dict) -> dict | None:
    threads = _threads(authority, spec.sha256)
    if len(threads) != 1:
        return None
    events = authority.timeline.events(threads[0])
    if (len(events) != 2 or events[0].event_type != "RUNTIME_REPAIR_REQUEST_ADMITTED"
            or events[1].event_type != "COMPONENT_ACTION_RECORDED"
            or any(canonical_sha256(e.payload) != e.payload_sha256 for e in events)):
        return None
    admission, record = (event.payload["data"] for event in events)
    if not isinstance(admission, dict) or not isinstance(record, dict):
        return None
    receipt = submitted_local_proposal(record)
    if receipt is None or record.get("repair_spec_sha256") != spec.sha256:
        return None
    step = record["output"]["component_step"]
    key = {"execution": spec.execution_id, "source": spec.source.model_dump(mode="json"), "step": step}
    request = {"action": "submit", "incident_id": binding["incident_id"], "scope_sha256": binding["scope_sha256"],
               "task_id": spec.work_id, "request_id": canonical_sha256({**key, "action": "submit"})}
    if (type(step) is not int or not 0 <= step < (spec.generation + 1) * spec.grant.maximum_tool_calls
            or threads[0] != "component-draft:" + canonical_sha256(key)
            or admission != {"call_id": record["call_id"], "name": record["name"], "arguments": record["arguments"],
                             "execution_id": spec.execution_id, "source_ingress_sha256": spec.source_ingress_sha256,
                             "spec_sha256": spec.sha256, "request": request, "request_sha256": canonical_sha256(request)}):
        return None
    target, _ = local_repair_target(binding, _INSTALLED_ROOT)
    if not target["sources"] or receipt["target_id"] != target["target_id"]:
        return None
    return {"sources": target["sources"], "candidate": validate_repair_candidate(target, record["repair_candidate"])}


def collect() -> list[dict]:
    """Collect at most eight current, source-bound proposals for offline assessment."""
    ready = []
    with host._context(None, None, None) as (authority, service, store, _):
        for incident in _threads(authority):
            try:
                binding = current_repair_binding(authority, incident, now=service.now())
                root = "work:eva-initiative:" + binding["intent_id"].removeprefix("personal-interest:")
                meta = host._stage_metadata(authority, service, store, binding, root, require_running=False)
                if meta["role"] is not None or not meta["work_succeeded"] or not meta["usage_measured"]:
                    continue
                spec = store.load(meta["task_id"], owner_principal_id=authority.owner._owner,
                                  principal_binding_id=authority.owner._binding).spec
                if (type(spec) is not DelegatedInitiativeDigitalWorkSpec or spec.sha256 != meta["spec_sha256"]
                        or spec.origin.intent_id != binding["intent_id"]
                        or "manage_own_runtime_repair" not in spec.grant.capability_ids):
                    continue
                proposal = _proposal(authority, spec, binding)
                if proposal and current_repair_binding(authority, incident, now=service.now()) == binding:
                    ready.append({"binding": binding, "meta": meta, **proposal})
            except (ConversationConflict, ConversationStopped, DelegatedWorkNotFound, ValueError, OSError, SyntaxError):
                continue  # An expired, stopped or stale item cannot authorize assessment.
    return ready

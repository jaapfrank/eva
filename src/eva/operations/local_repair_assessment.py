"""Private, read-only host inputs for independent local repair work."""
from datetime import UTC, datetime
import os
from pathlib import Path
import re
import stat

from eva.operations.runtime_repair_target import local_repair_target
from eva.contracts.canonical_json import canonical_json_bytes, canonical_sha256, decode_json_bytes
from eva.operations.runtime_repair_development import validate_repair_review
from eva.operations.runtime_repair_evaluation import validate_repair_candidate, validate_repair_oracle

_ORACLE = "original_behavior_oracle"
_REVIEW = "independent_review"
_OUTPUT = {_ORACLE: ("oracle.json", 524288), _REVIEW: ("review.json", 160000)}
_ROOT_UID = 0


def _host_input(target_id, role):
    if role not in _OUTPUT or not isinstance(target_id, str) or not re.fullmatch("[0-9a-f]{64}", target_id):
        raise ValueError("invalid assessment identity")
    base = Path(os.environ["EVA_REPAIR_STAGE_INPUT"])
    directory = base / target_id
    if not base.is_absolute() or directory.resolve(strict=True) != directory:
        raise ValueError("assessment directory must be canonical")
    for entry in (base, directory):
        info = entry.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != _ROOT_UID or info.st_mode & 0o022:
            raise ValueError("protected host assessment directory required")
    fd = os.open(directory / (role + ".json"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != _ROOT_UID or info.st_mode & 0o022):
            raise ValueError("protected host assessment file required")
        maximum = 4 * 1024 * 1024
        return decode_json_bytes(stream.read(maximum + 1), maximum_bytes=maximum)


def _inputs(actions, turn):
    from eva.adapters.postgres.self_repair import current_repair_binding

    guard, spec, workspace = actions.repair_guard, actions.spec, actions.repair_workspace
    guard.check(turn)
    role, incident = guard.repair_role, guard._repair_incident_id
    if (guard.work_spec != spec or workspace.spec != spec or workspace.source != turn
            or not guard.authority._read().get("self_repair", {}).get("digital_work")):
        raise ValueError("isolated assessment required")
    binding = current_repair_binding(guard.authority, incident, now=actions.clock())
    events = guard.authority.timeline.events(spec.origin.thread_id)
    event = events[0]
    adopted = event.payload["data"]
    target_id = adopted.get("repair_target_id")
    if (event.event_type != "PERSONAL_INTENT_ADOPTED" or canonical_sha256(event.payload) != event.payload_sha256
            or adopted.get("adoption_source") != "automatic_runtime_repair_assessment"
            or adopted.get("intent_id") != spec.origin.intent_id or spec.origin.intent_id == binding["intent_id"]
            or adopted.get("repair_role") != role or adopted.get("repair_incident_id") != incident
            or adopted.get("repair_mandate_sha256") != binding["mandate_sha256"]
            or binding["scope_sha256"] != canonical_sha256({key: getattr(turn, key)
                for key in ("tenant_id", "installation_id", "principal_id")})):
        raise ValueError("assessment adoption differs")
    data = _host_input(target_id, role)
    target, content = local_repair_target(binding, actions.root)
    if (set(data) != {"target_id", "incident_id", "role", "sources", "candidate", "comparison", "oracle"}
            or data["role"] != role or data["target_id"] != target_id or data["incident_id"] != incident
            or not content or data["sources"] != target["sources"] or target_id != target["target_id"]):
        raise ValueError("assessment target differs")
    target["failure"] = binding
    candidate, comparison, oracle = data["candidate"], data["comparison"], data["oracle"]
    if role == _ORACLE:
        if any(value is not None for value in (candidate, comparison, oracle,
                adopted.get("repair_candidate_sha256"), adopted.get("repair_comparison_sha256"))):
            raise ValueError("original behavior assessment must be blind")
    else:
        if (not isinstance(comparison, dict) or comparison.get("target_id") != target_id
                or comparison.get("candidate_sha256") != canonical_sha256(candidate)
                or comparison.get("oracle_sha256") != canonical_sha256(oracle)
                or adopted.get("repair_candidate_sha256") != canonical_sha256(candidate)
                or adopted.get("repair_comparison_sha256") != canonical_sha256(comparison)):
            raise ValueError("assessment comparison differs")
        validate_repair_candidate(target, candidate)
        validate_repair_oracle(target, oracle)
    files = {"source/eva/" + name: text for name, text in content.items()}
    if role == _REVIEW:
        # Project only the permitted target. Do not copy the private failure binding.
        for key in ("target", "candidate", "comparison", "oracle"):
            value = ({"target_id": target_id, "sources": data["sources"],
                      "observation": binding["observation"]} if key == "target" else data[key])
            files["review-input/" + key + ".json"] = canonical_json_bytes(value).decode()
    guard.check(turn)
    return data, target, files


def _transfer(actions, turn, request, tool, chunk_index, **arguments):
    actions.authorize(turn)
    workspace = actions.repair_workspace
    workspace.started = True
    result = workspace.client.request(workspace.session_key, workspace.workspace_key, "call",
        name=tool, arguments=arguments, request_id=canonical_sha256({
            "request": request, "tool": tool, "offset": chunk_index, "arguments": arguments}))
    actions.authorize(turn)
    if (result.get("isError") is not False or len(result.get("content", ())) != 1
            or not isinstance(result["content"][0].get("text"), str)):
        raise ValueError("assessment workspace transfer failed")
    return result["content"][0]["text"]


def describe(actions, turn, request_id):
    data, target, files = _inputs(actions, turn)
    for name, content in files.items():
        for offset in range(0, len(content), 12000):
            _transfer(actions, turn, request_id, "write_file", offset, path="/workspace/repair/" + name,
                      content=content[offset:offset+12000], mode="append" if offset else "rewrite")
    if not actions.repair_workspace.verify_idle() or _inputs(actions, turn) != (data, target, files):
        raise ValueError("assessment changed during preparation")
    return {"role": data["role"], "target_id": data["target_id"], "installed": False,
            "installed_source_snapshot": "/workspace/repair/source/eva",
            "output_file": "/workspace/repair/" + _OUTPUT[data["role"]][0]}


def has_stage_evidence(receipts, role, target_id=None):
    """Require a host handoff followed by actual programming, not a catalog or a submit."""
    from eva.adapters.postgres.programming_actions import programming_tool_name
    described = False
    for receipt in receipts:
        if receipt.output.get("status") != "verified":
            continue
        if receipt.call.name == "manage_own_runtime_repair":
            value = receipt.output.get("operation_result")
            if (receipt.call.arguments != {"action": "describe"} or not isinstance(value, dict)
                    or value.get("role") != role or value.get("installed") is not False
                    or target_id is not None and value.get("target_id") != target_id):
                return False
            described = True
        elif (described and receipt.call.name in {"use_programming_tool", "write_programming_file",
                                                  "start_programming_process"}
              and programming_tool_name(receipt.call) in {"write_file", "edit_block", "start_process"}
              and receipt.output.get("programming_result", {}).get("isError") is False):
            return True
    return False


def verify_output(actions, turn, receipts):
    data, target, files = _inputs(actions, turn)
    if not has_stage_evidence(receipts, data["role"], data["target_id"]):
        raise ValueError("independent assessment evidence missing")
    name, maximum = _OUTPUT[data["role"]]
    text = ""
    while len(text) <= maximum:
        chunk = _transfer(actions, turn, actions.spec.sha256, "read_file", len(text),
                          path="/workspace/repair/" + name, offset=len(text), length=16000)
        if len(chunk) > 16000:
            raise ValueError("oversized assessment chunk")
        text += chunk
        if len(chunk) < 16000:
            break
    value = decode_json_bytes(text.encode(), maximum_bytes=maximum)
    if data["role"] == _ORACLE:
        validate_repair_oracle(target, value)
    else:
        validate_repair_review(target, data["candidate"], data["comparison"], value)
    if _inputs(actions, turn) != (data, target, files):
        raise ValueError("assessment changed during readback")
    from eva.adapters.postgres.operational_timeline import insert_initial_timeline_thread
    guard, spec = actions.repair_guard, actions.spec
    key = {"spec_sha256": spec.sha256, "task_id": spec.work_id, "execution_id": spec.execution_id,
           "source_ingress_sha256": spec.source_ingress_sha256, "role": data["role"],
           "target_id": data["target_id"], "incident_id": data["incident_id"],
           "candidate_sha256": canonical_sha256(data["candidate"]) if data["candidate"] else None,
           "comparison_sha256": canonical_sha256(data["comparison"]) if data["comparison"] else None}
    thread = "local-repair-assessment:" + spec.sha256
    digest = canonical_sha256(value)
    actions.authorize(turn)
    owner = guard.authority.owner
    with owner._engine.begin() as conn:
        guard.authority.timeline.apply_scope(conn)
        guard.check_locked(conn)
        insert_initial_timeline_thread(conn, owner._scope, thread_id=thread, checkpoint_id=thread + ":1",
            occurred_at=actions.clock(), phase="assessment_recorded", status="completed",
            event_type="LOCAL_REPAIR_ASSESSMENT_RECORDED",
            data={"identity": key, "binding_sha256": canonical_sha256(target["failure"]),
                  "document": value, "document_sha256": digest})
    return digest


def read_output(authority, meta):
    """Read only the private document for the measured, completed host-selected attempt."""
    import sqlalchemy as sa
    from eva.adapters.postgres.current_catalog import delegated_work_runs
    from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline
    from eva.adapters.postgres.self_repair import current_repair_binding

    if (meta.get("contract") != "EvaRuntimeRepairWorkMetadata/v1" or meta.get("role") not in _OUTPUT
            or meta.get("work_succeeded") is not True or meta.get("usage_measured") is not True
            or meta.get("state") not in ("verified", "succeeded")):
        raise ValueError("retained successful assessment required")
    thread = "local-repair-assessment:" + meta["spec_sha256"]
    events = authority.timeline.events(thread)
    if len(events) != 1 or events[0].event_type != "LOCAL_REPAIR_ASSESSMENT_RECORDED":
        raise ValueError("assessment document missing")
    record = events[0].payload["data"]
    if (any(meta.get(k) != v for k, v in record["identity"].items())
            or canonical_sha256(record["document"]) != record["document_sha256"]):
        raise ValueError("assessment metadata differs")
    owner, work = authority.owner, delegated_work_runs.c
    now = datetime.now(UTC).replace(microsecond=0)
    with owner._engine.begin() as conn:
        authority.timeline.apply_scope(conn)
        binding = current_repair_binding(authority, meta["incident_id"], now=now, _connection=conn)
        if canonical_sha256(binding) != record["binding_sha256"]:
            raise ValueError("assessment binding changed")
        PostgresOperationalTimeline(owner._engine, owner._authority).apply_scope(conn)
        row = conn.execute(sa.select(work.work_id).where(
            work.tenant_id == owner._authority.tenant_id, work.installation_id == owner._authority.installation_id,
            work.owner_principal_id == owner._owner, work.principal_binding_id == owner._binding,
            work.work_id == meta["task_id"], work.spec_sha256 == bytes.fromhex(meta["spec_sha256"]),
            work.result_sha256 == bytes.fromhex(meta["result_sha256"]), work.stop_requested_at.is_(None),
            work.state == meta["state"], work.retention_until > now).with_for_update(read=True)).one_or_none()
        if row is None:
            raise ValueError("assessment work stopped or changed")
    return record["document"]

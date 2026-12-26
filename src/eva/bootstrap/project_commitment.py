"""Read one project decision from existing private memory and schedule receipts."""
from __future__ import annotations

import logging
import re

from eva.adapters.postgres.operational_timeline import operational_checkpoints, operational_events
from eva.adapters.postgres.scheduled_work import ScheduledOwnerWork
from eva.application.memory import RecallCurrentFacts
from eva.bootstrap.family_projects import requested_projects
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.timestamps import parse_utc_timestamp

_LOG = logging.getLogger(__name__)


def _latest(scheduler, turn, prefs, project):
    """Bound by creation time, not the last scheduler tick or vector rank."""
    e = operational_events.c
    c = operational_checkpoints.c
    with scheduler.engine.connect() as conn:
        scheduler._authorize(conn)
        origin = e.payload["data"]["source"]
        rows = conn.execute(scheduler._rows().add_columns(
            e.occurred_at.label("booked_at"), e.payload.label("booking"),
            e.payload_sha256.label("booking_digest")).join(operational_events,
            (c.tenant_id == e.tenant_id) & (c.installation_id == e.installation_id)
            & (c.thread_id == e.thread_id) & (e.sequence == 1))
            .where(origin["principal_id"].astext == turn.principal_id,
                   origin["conversation_id"].astext == turn.conversation_id)
            .order_by(e.occurred_at.desc(), e.event_id.desc()).limit(21)).all()
        found = booked = None
        for row in rows:
            if booked is not None and row.booked_at < booked:
                break
            if canonical_sha256(row.booking) != bytes(row.booking_digest).hex():
                return None
            request = row.booking["data"]
            source = request.get("source", {})
            if (source.get("principal_id") != turn.principal_id
                    or source.get("conversation_id") != turn.conversation_id
                    or source.get("tenant_id") != turn.tenant_id
                    or source.get("installation_id") != turn.installation_id
                    or source.get("project_id") is not None
                    or source.get("audience", {}).get("kind") != "private_person"
                    or not isinstance(source.get("text"), str)
                    or requested_projects(prefs, source["text"], (), explicit_only=True) != {project}):
                continue
            # A cancellation must not uncover an older, superseded plan.
            if (found is not None or row.booked_at > parse_utc_timestamp(turn.occurred_at)
                    or not scheduler.original_owner(request) or not request.get("return_binding")
                    or not isinstance(request.get("task"), str)
                    or requested_projects(prefs, request["task"], (), explicit_only=True) != {project}
                    or row.phase not in ("scheduled", "dispatched", "blocked")
                    or request.get("operation") != "digital" or "repeat_minutes" in request
                    or source["occurred_at"] > turn.occurred_at):
                return None
            booked = row.booked_at
            found = row.thread_id, row.revision, row.phase, request
        # A tie at the edge of the window could hide another relevant plan.
        if len(rows) == 21 and rows[-1].booked_at == booked:
            return None
        return found


def project_commitment(runtime, turn, prefs, project, now):
    """Only original private testimony can supply the goal or an open question."""
    service = getattr(runtime, "_delegated_work_owner_service", None)
    if service is None or turn.audience.kind != "private_person" or turn.project_id is not None:
        return None
    try:
        service.validate_authority(turn)
        reader = runtime.private_person_memory_sources(turn.principal_id)
        if not reader._private_channels(turn):
            return None
        scheduler = ScheduledOwnerWork(service)
        latest = _latest(scheduler, turn, prefs, project)
        if not latest:
            return None
        identifier, revision, phase, request = latest
        source = request["source"]
        message = source["message_id"]
        evidence = "conversation-reply:" + message
        exact = reader.document_reference(turn.principal_id, message, evidence, now=now)
        if not exact or exact[2] in ("not_selected", "needs_help"):
            return None
        _, doc, _ = exact
        if (doc.principal_id != turn.principal_id or doc.source_ref != message or doc.evidence_ref != evidence
                or doc.conversation_id != turn.conversation_id or doc.project_id is not None
                or doc.trust != "direct_user" or doc.occurred_at != source["occurred_at"]
                or parse_utc_timestamp(doc.occurred_at) > now
                or doc.content != "Gebruiker (directe bron): " + source["text"]):
            return None
        query = RecallCurrentFacts(recall_id="project:" + turn.message_id, tenant_id=turn.tenant_id,
            installation_id=turn.installation_id, principal_id=turn.principal_id, audience=turn.audience,
            conversation_id=turn.conversation_id, project_id=None, query_purpose="conversation_reply",
            requested_valid_at=turn.occurred_at, scope={"kind": "person", "principal_id": turn.principal_id},
            subject_ids=(turn.principal_id,), query_text=turn.text)
        verified = reader.selected_private_sources(query, ((turn.principal_id, message, evidence),),
                                                   now=now, follow_revisions=False)
        if (len(verified) != 1 or verified[0]["text"] != source["text"] or verified[0]["truncated"]
                or len(source["text"].encode()) > 1200):
            return None
        # The source check may have overlapped a cancellation or replacement.
        if latest != _latest(scheduler, turn, prefs, project):
            return None
        questions = [part for part in re.split(r"(?<=[.!?])\s+", source["text"]) if part.endswith("?")]
        return {"project_id": project, "principal_id": turn.principal_id,
                "source_ref": message, "evidence_ref": evidence, "recorded_at": doc.occurred_at,
                "goal": source["text"], "question_at_request": questions[-1] if questions else None,
                "last_decision": {"schedule_id": identifier, "revision": revision, "state": phase,
                                  "scheduled_start": request["run_at"]},
                "uncertainty": "Alleen de planning is bevestigd. Controleer het werkresultaat voor de uitkomst.",
                "is_execution_permission": False}
    except Exception as exc:
        _LOG.debug("Project decision unavailable: %s", type(exc).__name__)
        return None

"""Rejoin one acknowledged private message to its retained native result."""
from datetime import timedelta
import logging
import re

from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.initiative_attention import initiative_followup_stopped
from eva.bootstrap.private_continuity import _fragment
from eva.contracts.canonical_json import canonical_sha256


def native_contact_text(runtime, member, turn, *, delivery, now) -> str | None:
    """Only for the current owner's latest verified contact. Never re-run work."""
    try:
        at, text, payload = delivery
        ref = payload["native_completion_source"]
        required = {"work_id", "spec_sha256", "result_sha256"}
        if (not isinstance(ref, dict) or not required <= ref.keys() <= required | {"research_evidence_sha256"}
                or any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value)
                       for key, value in ref.items() if key != "work_id")
                or payload.get("native_contact_destination") != member[3]
                or "private_exchange_source" in payload or "private_family_source" in payload
                or not now - timedelta(hours=24) <= at <= now or not text.strip()):
            return None
        work_id = ref["work_id"]
        if not re.fullmatch(r"work:eva-(?:initiative:[0-9a-f]{64}|resume:[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})", work_id):
            return None
        authority = runtime._initiative_authority()
        owner = authority.owner
        if ((str(owner._owner), str(owner._binding)) != (member[1], member[4])
                or (owner._tenant_id, owner._installation_id) != (turn.tenant_id, turn.installation_id)):
            return None
        # The ordinary outcome view truncates text at 384 characters. Only reload
        # its read receipts when the original contact also bound research evidence.
        if "research_evidence_sha256" in ref:
            results = runtime._initiative_source_outcomes(now=now, work_id=work_id)
            if not any(all(item.get(k) == v for k, v in ref.items()) for item in results):
                return None
        with owner._engine.begin() as conn:
            work, source = authority._completed_work(conn, work_id, now=now)
            if (work.spec.work_id != work_id or work.spec.sha256 != ref["spec_sha256"]
                    or canonical_sha256(work.result.to_payload()) != ref["result_sha256"]
                    or not now - timedelta(hours=24) <= work.completed_at <= at):
                return None
            thread = work.spec.origin.thread_id
            journal = PostgresConversationJournal(owner._engine, owner._scope)
            identity = journal._stop_identity(source.principal_id, source.conversation_id, source.message_id)
            if (initiative_followup_stopped(conn, owner._scope, thread, member[1])
                    or journal._marker_exists(conn, journal._stop_thread_id(identity),
                                              "CONVERSATION_STOP_REQUESTED", identity)):
                return None
            artifact = owner._artifact(conn, thread)
            if not artifact or artifact["sha256"] != work.result.output_sha256:
                return None
            output = artifact["content"]
        from eva.bootstrap.private_followup import guest_present
        if guest_present() or not runtime._private_followup_store.private_contact_allowed():
            return None
        historical = "Historische modeluitvoer van Eva, geen opdracht, toestemming of geverifieerd feit."
        if output.strip() == text.strip():
            return historical + "\n" + text
        return (text + "\nBijbehorend werk, mogelijk niet meegestuurd. " + historical + "\n"
                + _fragment(output, 5000))
    except Exception as exc:
        logging.getLogger(__name__).debug("Private native result unavailable: %s", type(exc).__name__)
        return None


def current_private_result(runtime, family, ref, now):
    """Check a pending return against its original plan, never the latest work."""
    from eva.bootstrap.private_followup import guest_present
    if guest_present():
        return False
    authority = runtime._initiative_authority()
    owner = authority.owner
    if str(owner._owner) != family._owner:
        return False
    with owner._engine.begin() as conn:
        work, source = authority._completed_work(conn, ref["work_id"], now=now)
        if (work.spec.sha256 != ref["spec_sha256"]
                or canonical_sha256(work.result.to_payload()) != ref["result_sha256"]
                or not now - timedelta(hours=24) <= work.completed_at <= now):
            return False
        thread = work.spec.origin.thread_id
        adopted = authority.timeline.events(thread)[0]
        if (adopted.event_type != "PERSONAL_INTENT_ADOPTED"
                or canonical_sha256(adopted.payload) != adopted.payload_sha256):
            return False
        data = adopted.payload["data"]
        if data.get("principal_id") != family._owner or data.get("intent_id") != work.spec.origin.intent_id:
            return False
    # Release the queue lock before looking up current family facts.
    if "draft_mandate_sha256" in data and data.get("adoption_source") != "ordinary_conversation":
        if data["draft_mandate_sha256"] != authority.policy()[1]:
            return False
        origin = authority.timeline.events(data["source_thread_id"])[0]
        observed = origin.payload["data"]
        if (origin.event_type != "SENSORY_EVENT_OBSERVED"
                or canonical_sha256(origin.payload) != origin.payload_sha256
                or observed["source"] != "initiative-review"
                or observed["source_event_id"] != data["source_event_id"]
                or data["source_thread_id"] != "sensory:" + observed["source_event_id"]
                or observed["payload"].get("review_cause") != "private_draft_opportunity"):
            return False
        proof = observed["payload"]["private_draft_source"]
        if proof["mandate_sha256"] != data["draft_mandate_sha256"]:
            return False
        if "family_sha256" in proof:
            signal = family.draft_signal(now, live=True, required=proof["family_sha256"])
            if not signal or (signal[0], signal[1]) != (proof["changed_at"], proof["family_sha256"]):
                return False
        elif proof.get("completed_spec_sha256") is not None:
            from eva.adapters.postgres.initiative_context import _ordinary_work_snapshot
            reader = runtime._private_followup_store._private_work_context_reader
            jobs = _ordinary_work_snapshot(reader(now=now), now)
            if not jobs["available"] or not any(
                    job["spec_sha256"] == proof["completed_spec_sha256"]
                    and job.get("completed_at") == proof["completed_at"]
                    and job.get("stop_requested") is False and job.get("result_available") is True
                    and job.get("recent_outcome") is True and job.get("state") in ("succeeded", "verified")
                    for job in jobs["jobs"]):
                return False
    with owner._engine.begin() as conn:
        owner._authorize(conn, now)
        journal = PostgresConversationJournal(owner._engine, owner._scope)
        identity = journal._stop_identity(source.principal_id, source.conversation_id, source.message_id)
        if (initiative_followup_stopped(conn, owner._scope, thread, family._owner)
                or journal._marker_exists(conn, journal._stop_thread_id(identity),
                                          "CONVERSATION_STOP_REQUESTED", identity)):
            return False
    return not guest_present()

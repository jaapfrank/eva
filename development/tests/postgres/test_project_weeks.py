"""Three simulated weeks, a fresh scheduler process and no outbound effects."""
from dataclasses import replace
from datetime import timedelta
import hashlib
from types import SimpleNamespace

from eva.adapters.postgres.memory_outbox import PostgresMemoryOutbox
from eva.adapters.postgres.people_memory_overview import PostgresOwnerMemorySources
from eva.bootstrap.project_commitment import project_commitment

from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.scheduled_work import ScheduledOwnerWork
from eva.adapters.projection.hindsight import HindsightMemoryEngine, HindsightProjectionConfig
from eva.application.memory import ConversationMemoryDocument, RecallCurrentFacts
from eva.bootstrap.family_projects import requested_projects
from eva.contracts.delegated_digital_work import DelegatedDigitalWorkResult
from tests.postgres.test_delegated_work_store import _usage
from tests.postgres.test_scheduled_tool_nullability import configured
from tests.postgres.test_scheduled_failure_return import database as database
from tests.postgres.test_scheduled_work_corrections import _run_scheduler_process
from tests.projection.test_hindsight import hindsight_server as hindsight_server


def test_move_review_and_withdraw_other_project_before_restart(database, tmp_path, hindsight_server):
    service, turn, clock = configured(database, "private-weeks", authority_days=28)
    url, backend = hindsight_server
    memory = HindsightMemoryEngine(HindsightProjectionConfig(url))
    outbox = PostgresMemoryOutbox(database, tenant_id=turn.tenant_id, installation_id=turn.installation_id)
    reader = PostgresOwnerMemorySources(database, tenant_id=turn.tenant_id, installation_id=turn.installation_id,
        owner=service.owner_principal_id, binding=service.principal_binding_id, authority_scope=service.store.scope)
    runtime = SimpleNamespace(_delegated_work_owner_service=service, private_person_memory_sources=lambda _: reader)
    start = clock[0]
    scheduler = ScheduledOwnerWork(service)
    prefs = {"projects": [
        {"name": name, "project_id": key, "path": str(tmp_path / key), "branch": "main"}
        for name, key in (("Brug", "base"), ("Brug Noord", "north"))]}

    def stamp(day):
        return (start + timedelta(days=day)).isoformat().replace("+00:00", "Z")

    def book(key, task, day):
        message = replace(turn, message_id=key, text=task, occurred_at=stamp((clock[0] - start).days))
        PostgresConversationJournal(database, service.conversation_scope).admit(message)
        outbox.enqueue(ConversationMemoryDocument(
            tenant_id=message.tenant_id, installation_id=message.installation_id,
            principal_id=message.principal_id, audience=message.audience,
            conversation_id=message.conversation_id, content="Gebruiker (directe bron): " + task,
            occurred_at=message.occurred_at, document_id=message.conversation_id + ":exchange:" + key,
            source_ref=key, evidence_ref="conversation-reply:" + key, privacy_class="internal",
            trust="direct_user", retention_mode="dream"))
        selection = requested_projects(prefs, task, ())
        assert selection
        project, = selection
        memory.retain_conversation(ConversationMemoryDocument(
            tenant_id=message.tenant_id, installation_id=message.installation_id,
            principal_id=message.principal_id, audience=message.audience,
            conversation_id=message.conversation_id, project_id=project, content=task,
            occurred_at=message.occurred_at, document_id="document:" + key, source_ref=key,
            evidence_ref="ingress:" + key, privacy_class="internal", trust="direct_user"))
        return scheduler.schedule(message, request_key=key,
                                  request={"task": task, "run_at": stamp(day)})["schedule_id"]

    first = book("early", "Controleer tekening A voor Brug Noord.", 14)
    other = book("other", "Controleer de kosten van Brug.", 15)
    clock[0] = start + timedelta(days=7)
    assert scheduler.cancel(first)["status"] == "cancelled"
    revision = "Vergelijk voor Brug Noord tekening B met het meetrapport. Is de breedte bevestigd?"
    moved = book("revised", revision, 21)
    clock[0] = start + timedelta(days=12)
    assert scheduler.cancel(other)["status"] == "cancelled"

    def recall(day, project, **changes):
        followup = replace(turn, message_id="next", text="Ga door", occurred_at=stamp(day), **changes)
        return project_commitment(runtime, followup, prefs, project, clock[0])

    assert recall(12, "base") is None
    decision = recall(12, "north")
    assert decision is not None
    assert decision["principal_id"] == turn.principal_id
    assert decision["goal"] == revision and decision["source_ref"] == "revised"
    assert decision["question_at_request"] == "Is de breedte bevestigd?"
    assert decision["last_decision"]["schedule_id"] == moved
    assert decision["last_decision"]["scheduled_start"] == stamp(21)
    assert decision["last_decision"]["state"] == "scheduled"
    assert decision["uncertainty"] and not decision["is_execution_permission"]
    assert recall(12, "north", conversation_id="telegram:101") is None
    assert recall(12, "north", principal_id="other", audience=turn.audience.private_person(principal_id="other")) is None
    for day in (14, 15):
        assert _run_scheduler_process(service, start + timedelta(days=day)) == "idle"
    clock[0] = start + timedelta(days=21)
    assert _run_scheduler_process(service, clock[0]) == "dispatched", [r["block_reason"] for r in scheduler.list()["schedules"]]
    assert _run_scheduler_process(service, clock[0]) == "idle"
    rows = {r["schedule_id"]: r for r in ScheduledOwnerWork(service).list()["schedules"]}
    assert set(rows) == {first, other, moved}
    for key in (first, other):
        assert rows[key]["state"] == "cancelled" and rows[key]["work_id"] is None
    current = rows[moved]
    assert current["state"] == "dispatched" and current["run_at"] == stamp(21)
    work = service.store.load(current["work_id"], **service._owner)
    assert work.spec.task == revision
    journal = PostgresConversationJournal(database, service.conversation_scope)
    recent = journal.recent(replace(turn, message_id="return", text="Ga door", occurred_at=stamp(21)))
    assert recent[-1].text == work.spec.task and recent[-1].occurred_at == stamp(7)
    selection = requested_projects(prefs, "Ga door", recent)
    assert selection
    chosen, = selection
    assert chosen == "north"
    assert requested_projects(prefs, "Hallo!", recent) == set()

    # Feed the real adapter its own retained metadata, including a higher-ranked
    # hit from the other project. Only the journal can authorize the next step.
    items = [body["items"][0] for method, path, body in backend.requests
             if method == "POST" and path.endswith("/memories")]
    assert len(items) == 3
    backend.group_recall_response = {"results": [
        {"id": item["metadata"]["source_ref"], "type": "world", "text": item["content"],
         "scores": {"final": 1.0 - i * .1}, "metadata": item["metadata"]}
        for i, item in enumerate(items)]}
    fresh = HindsightMemoryEngine(HindsightProjectionConfig(url))
    recalled = fresh.recall_for_presence(RecallCurrentFacts(
        recall_id="return:week-three", tenant_id=turn.tenant_id, installation_id=turn.installation_id,
        principal_id=turn.principal_id, audience=turn.audience, conversation_id="telegram:101",
        project_id=chosen, query_purpose="reply", query_text="Wat was de volgende stap?",
        requested_valid_at=stamp(21), subject_ids=(turn.principal_id,),
        scope={"kind": "person_project", "principal_id": turn.principal_id, "project_id": chosen}))
    by_source = {}
    for fact in recalled.confirmed_facts:
        assert isinstance(fact.value, dict)
        by_source[fact.source_ref] = fact.value["text"]
    assert set(by_source) == {"early", "revised"}
    assert by_source["revised"] == work.spec.task
    assert len(service.store.list_owned(**service._owner, limit=10)) == 1

    # A controlled executor compares two fictional sources. The older drawing
    # would have matched the report and caused a false confirmation.
    assert service.digital_profile is not None
    release = service.digital_profile.release

    def claim_next():
        return service.store.claim_next(worker_id="worker:project-weeks",
                                        release=release, now=clock[0])

    claim = claim_next()
    assert claim is not None
    assert claim.spec.work_id == work.spec.work_id and claim.spec.task == by_source["revised"]
    call = service.store.start_call(claim, now=clock[0])
    assert call is not None
    widths = {"tekening A": 1200, "tekening B": 1220, "meetrapport": 1200}
    drawing, report = [width for name, width in widths.items() if name in claim.spec.task]
    difference = abs(drawing - report)
    output = (f"Breedte onbevestigd. Controleer het verschil van {difference} mm tussen "
              f"tekening B ({drawing} mm) en het meetrapport ({report} mm)."
              if difference else "Breedte bevestigd.")
    result = DelegatedDigitalWorkResult.model_validate(dict(
        contract="DelegatedDigitalWorkResult/v4", schema_version=4, work_id=claim.spec.work_id,
        call_id=call.call_id, spec_sha256=claim.spec.sha256, output=output,
        output_sha256=hashlib.sha256(output.encode()).hexdigest(),
        usage=_usage().to_payload(), completed_at=stamp(21)))
    service.store.record_success(call, result, now=clock[0])
    saved = service.execute("result", turn, work_id=claim.spec.work_id, request_key="read")["work"]["result"]
    assert saved["output"] == ("Breedte onbevestigd. Controleer het verschil van 20 mm tussen "
                               "tekening B (1220 mm) en het meetrapport (1200 mm).")
    assert claim_next() is None

    after = recall(21, chosen)
    assert after is not None and after["last_decision"]["state"] == "dispatched"
    assert output not in repr(after)
    outbox.erase_content(principal_sha256=hashlib.sha256(turn.principal_id.encode()).hexdigest(),
        document_id=turn.conversation_id + ":exchange:revised", operation_sha256="ab"*32, erased_at=clock[0])
    assert recall(21, chosen) is None


def test_due_project_cannot_start_when_the_owner_binding_has_expired(database):
    service, turn, clock = configured(database, "expired-project")
    due = clock[0] + timedelta(days=7)
    scheduler = ScheduledOwnerWork(service)
    scheduler.schedule(turn, request_key="later", request={"task": "Controleer Brug Noord",
        "run_at": due.strftime("%Y-%m-%dT%H:%M:%SZ")})
    clock[0] = due
    assert scheduler.original_owner({"source": {"conversation_id": turn.conversation_id}})
    for channel in ("voice:previous", "telegram:101", "dashboard:old"):
        assert not scheduler.original_owner({"source": {"conversation_id": channel}})
    assert scheduler.run_once() == "blocked"
    assert scheduler.run_once() == "idle"
    assert not service.store.list_owned(**service._owner, limit=10)


def test_conflicting_task_and_simultaneous_bookings_are_not_project_evidence(database):
    from eva.bootstrap.project_commitment import _latest

    service, turn, clock = configured(database, "parallel-project")
    scheduler = ScheduledOwnerWork(service)
    prefs = {"projects": [
        {"name": name, "project_id": key, "path": "/unused", "branch": "main"}
        for name, key in (("Brug", "base"), ("Brug Noord", "north"))]}
    due = (clock[0] + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for key, task in (("conflict", "Controleer Brug"), ("one", "Lees Brug Noord"), ("two", "Meet Brug Noord")):
        if key == "one":
            clock[0] += timedelta(seconds=1)
        message = replace(turn, message_id=key, text="Controleer Brug Noord",
                          occurred_at=clock[0].strftime("%Y-%m-%dT%H:%M:%SZ"))
        PostgresConversationJournal(database, service.conversation_scope).admit(message)
        scheduler.schedule(message, request_key=key, request={"task": task, "run_at": due})
        assert (_latest(scheduler, message, prefs, "north") is not None) == (key == "one")
        assert _latest(scheduler, message, prefs, "base") is None

    previous = None
    for key in ("third", "replacement"):
        clock[0] += timedelta(seconds=1)
        later = replace(turn, message_id=key, text="Lees Brug Noord",
                        occurred_at=clock[0].strftime("%Y-%m-%dT%H:%M:%SZ"))
        PostgresConversationJournal(database, service.conversation_scope).admit(later)
        scheduler.schedule(later, request_key=key, request={"task": later.text, "run_at": due})
        assert _latest(scheduler, later, prefs, "north") is not None
        if previous is not None:
            assert _latest(scheduler, previous, prefs, "north") is None
        previous = later


def test_new_verified_binding_does_not_inherit_the_previous_schedule(database):
    from uuid import uuid4

    import sqlalchemy as sa
    from tests.postgres.test_delegated_work_store import principal_bindings

    service, turn, clock = configured(database, "rebound-project")
    scheduler = ScheduledOwnerWork(service)
    due = clock[0] + timedelta(minutes=5)
    scheduler.schedule(turn, request_key="later", request={"task": "Controleer Brug Noord",
        "run_at": due.strftime("%Y-%m-%dT%H:%M:%SZ")})
    replacement = uuid4()
    with database.begin() as conn:
        old = principal_bindings.c.principal_binding_id == service.principal_binding_id
        conn.execute(sa.update(principal_bindings).where(old).values(principal_binding_id=replacement))
    service.principal_binding_id = replacement
    clock[0] = due
    service.validate_authority(replace(turn, conversation_id="dashboard:" + str(replacement)))
    assert ScheduledOwnerWork(service).run_once() == "blocked"
    assert not service.store.list_owned(**service._owner, limit=10)

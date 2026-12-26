"""Three simulated weeks, a fresh scheduler process and no outbound effects."""
from dataclasses import replace
from datetime import timedelta
import hashlib
from pathlib import Path

from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.scheduled_work import ScheduledOwnerWork
from eva.adapters.projection.hindsight import HindsightMemoryEngine, HindsightProjectionConfig
from eva.application.memory import ConversationMemoryDocument, RecallCurrentFacts
from eva.bootstrap.delegated_digital_profile import DelegatedDigitalProfile
from eva.bootstrap.family_projects import requested_projects
from eva.contracts.delegated_digital_work import DelegatedDigitalWorkResult
from tests.postgres.test_delegated_work_store import _usage
from tests.postgres.test_private_work_return import setup
from tests.postgres.test_scheduled_failure_return import database as database
from tests.postgres.test_scheduled_work_corrections import _run_scheduler_process
from tests.projection.test_hindsight import hindsight_server as hindsight_server


def test_move_review_and_withdraw_other_project_before_restart(database, tmp_path, hindsight_server):
    service, turn, clock = setup(database, "private-weeks", voice=False)
    root = Path(__file__).resolve().parents[3] / "src/eva"
    source = "bootstrap/delegated_digital_runner.py"
    service.digital_profile = DelegatedDigitalProfile(
        "model:controlled", "a" * 64, "b" * 64, ("discover_connector_tools", "use_connector_tool"),
        ((source, hashlib.sha256((root / source).read_bytes()).hexdigest()),))
    url, backend = hindsight_server
    memory = HindsightMemoryEngine(HindsightProjectionConfig(url))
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

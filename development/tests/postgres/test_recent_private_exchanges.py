"""Real PG day-source boundary, without semantic retention or model requests."""
from datetime import timedelta
from dataclasses import replace
from uuid import NAMESPACE_URL, uuid5
import hashlib

import pytest
import sqlalchemy as sa

from tests.postgres.test_people_memory_overview import (
    people_memory_engine, selected_private_case, NOW,
)


def seed(case, name, *, seconds=10, conversation=None, **changes):
    from tests.postgres.test_people_memory_overview import _document
    from eva.application.memory_audience import MemoryAudience
    timestamp = NOW - timedelta(seconds=seconds)
    principal = changes.pop("principal", str(case.owner))
    conversation = conversation or f"dashboard:{case.binding}"
    message = "day-source:" + uuid5(NAMESPACE_URL, case.query.recall_id + name).hex
    project = changes.pop("project", None)
    ingress = {"kind":"conversation_ingress", "principal_id":principal,
        "conversation_id":conversation, "message_id":message, "text":"Actual ordinary source " + name}
    if project is not None:
        ingress["project_id"] = project
    ingress.update(changes.pop("ingress_changes", {}))
    case.timeline.create_thread(thread_id="conversation:"+message,
        checkpoint_id="conversation:"+message+":ingress",
        occurred_at=changes.pop("ingress_at", timestamp), data=ingress)
    options = dict(tenant_id=case.query.tenant_id, installation_id=case.query.installation_id,
        principal_id=principal, audience=MemoryAudience.private_person(principal_id=principal),
        project_id=project, conversation_id=conversation, source_ref=message,
        evidence_ref="conversation-reply:"+message,
        occurred_at=timestamp.strftime("%Y-%m-%dT%H:%M:%SZ"), retention_mode="dream")
    options.update(changes)
    # The shared memory contract itself forbids model/legacy/project dream
    # sources. Seed their valid immediate representation to test exclusion.
    if project is not None or options.get("trust", "direct_user") != "direct_user":
        options["retention_mode"] = "immediate"
    options["document_id"] = f"{conversation}:exchange:{options['source_ref']}"
    document = replace(_document(name), **options)
    case.outbox.enqueue(document)
    return document


def test_latest_three_private_day_exchanges_are_available_before_dream(selected_private_case):
    case = selected_private_case
    seed(case, "older", seconds=40)
    telegram = seed(case, "telegram", seconds=30, principal="telegram:101", conversation="telegram:101")
    voice = seed(case, "voice", seconds=20, conversation="voice:verified-private")
    dashboard = seed(case, "dashboard", seconds=10)
    result = case.reader.recent_private_exchanges(now=NOW)
    assert [doc.document_id for doc, state in result] == [dashboard.document_id, voice.document_id, telegram.document_id]
    assert [state for doc, state in result] == ["day_context"] * 3
    assert all(doc.trust == "direct_user" and doc.retention_mode == "dream" for doc, state in result)
    assert len(case.reader.recent_private_exchanges(now=NOW, limit=1)) == 1
    # Reading does not retain, consume or rewrite the pending day sources.
    assert case.outbox._timeline.load(case.outbox._thread_id(dashboard.document_id)).phase == "memory_queued"


@pytest.mark.parametrize("reason", ["old", "future", "future_ingress", "old_ingress", "project", "model",
    "legacy", "immediate", "other_person", "wrong_alias_chat", "nonordinary_channel", "work_outcome",
    "erased", "expired", "ingress_erased", "missing_ingress"])
def test_day_projection_filters_unavailable_and_nonordinary_sources_before_limit(selected_private_case, reason):
    case = selected_private_case
    expected = seed(case, "admitted", seconds=20)
    options = {}
    if reason == "old": options["seconds"] = 24 * 3600 + 1
    if reason == "future": options["seconds"] = -1
    if reason == "future_ingress": options["ingress_at"] = NOW + timedelta(seconds=1)
    if reason == "old_ingress": options["ingress_at"] = NOW - timedelta(hours=25)
    if reason == "project": options["project"] = "project:private"
    if reason == "model": options["trust"] = "model_inference_unconfirmed"
    if reason == "legacy": options["trust"] = "legacy_unverified"
    if reason == "immediate": options["retention_mode"] = "immediate"
    if reason == "other_person": options["principal"] = "person:other"
    if reason == "wrong_alias_chat": options.update(principal="telegram:101", conversation="telegram:202")
    if reason == "nonordinary_channel": options["conversation"] = "initiative-task:private"
    if reason == "work_outcome": options["evidence_ref"] = "delegated-work-result:synthetic"
    if reason == "expired": options["retention_until"] = (NOW-timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if reason == "ingress_erased": options["ingress_changes"] = {"content_erasure": {"status":"erased"}, "text":None}
    if reason == "missing_ingress": options["source_ref"] = "absent:ordinary-source"
    rejected = seed(case, "excluded", **options)
    if reason == "erased":
        case.outbox.erase_content(principal_sha256=hashlib.sha256(str(case.owner).encode()).hexdigest(),
            document_id=rejected.document_id, operation_sha256="ad"*32, erased_at=NOW)
    assert [doc.document_id for doc,state in case.reader.recent_private_exchanges(now=NOW,limit=1)] == [expected.document_id]


def test_day_projection_rechecks_authority_and_source_hashes(selected_private_case, monkeypatch):
    import eva.adapters.postgres.people_memory_overview as module
    from eva.adapters.postgres.current_catalog import metadata
    case = selected_private_case
    seed(case, "current")
    canonical = module.canonical_sha256
    for kind in ("conversation_ingress", "hindsight_memory_document"):
        with monkeypatch.context() as patch:
            patch.setattr(module, "canonical_sha256", lambda value: "00"*32
                if value.get("data",{}).get("kind") == kind else canonical(value))
            with pytest.raises(RuntimeError, match="hash differs"):
                case.reader.recent_private_exchanges(now=NOW)
    bindings=metadata.tables["eva_core.principal_bindings"]
    with case.engine.begin() as connection:
        connection.execute(sa.update(bindings).where(bindings.c.tenant_id==case.authority.tenant_id,
            bindings.c.principal_binding_id==case.binding).values(status="revoked"))
    with pytest.raises(RuntimeError, match="binding is not current"):
        case.reader.recent_private_exchanges(now=NOW)


@pytest.mark.parametrize("limit", [0, 4, True])
def test_day_projection_has_fixed_three_source_limit(selected_private_case, limit):
    with pytest.raises(ValueError, match="limit"):
        selected_private_case.reader.recent_private_exchanges(now=NOW, limit=limit)


def test_exact_day_reference_rechecks_ingress_after_source_selection(selected_private_case, monkeypatch):
    import eva.adapters.postgres.people_memory_overview as module
    case = selected_private_case
    original = seed(case, "selected", seconds=20)
    reference = (original.principal_id, original.source_ref, original.evidence_ref)
    # New arrivals do not hide the exact selected source from revalidation.
    for i in range(4):
        seed(case, "newer-" + str(i), seconds=i+1)
    exact = case.reader.document_reference(*reference, now=NOW, recent_private_exchange=True)
    assert exact is not None and exact[1].document_id == original.document_id
    canonical = module.canonical_sha256
    with monkeypatch.context() as patch:
        patch.setattr(module, "canonical_sha256", lambda value: "00"*32
            if value.get("data",{}).get("message_id") == original.source_ref else canonical(value))
        with pytest.raises(RuntimeError, match="ingress hash differs"):
            case.reader.document_reference(*reference, now=NOW, recent_private_exchange=True)
    erased = seed(case, "ingress-erased-after-selection", ingress_changes={
        "content_erasure":{"status":"erased"},"text":None})
    reference = (erased.principal_id, erased.source_ref, erased.evidence_ref)
    # The generic history source still exists; the day-specific check must not
    # accept it once its original ingress was erased independently.
    assert case.reader.document_reference(*reference, now=NOW) is not None
    assert case.reader.document_reference(*reference, now=NOW, recent_private_exchange=True) is None


def test_zero_durable_facts_still_preserves_recent_conversation(selected_private_case):
    from types import SimpleNamespace
    from eva.bootstrap.private_continuity import private_initiative_day_context, private_initiative_day_context_current
    case = selected_private_case
    doc = seed(case, "ordinary_reply_without_durable_facts")
    timeline = case.outbox._timeline
    state = timeline.load(case.outbox._thread_id(doc.document_id))
    timeline.transition(thread_id=state.thread_id, expected_revision=state.revision,
        checkpoint_id=state.thread_id+":not-selected", operation_id=state.operation_id,
        occurred_at=NOW, data={"reason":"no durable facts"},
        event_type="MEMORY_RETAIN_NOT_SELECTED", phase="memory_not_selected", status="completed")
    assert [(d.document_id, s) for d,s in case.reader.recent_private_exchanges(now=NOW)] == [(doc.document_id, "not_selected")]
    runtime = SimpleNamespace(_owner_memory_sources=lambda: case.reader)
    context = private_initiative_day_context(runtime, now=NOW)
    assert context["sources"][0]["retention_state"] == "not_selected"
    assert private_initiative_day_context_current(runtime, context, now=NOW)
    assert case.outbox._timeline.load(state.thread_id).phase == "memory_not_selected"


@pytest.mark.parametrize("selected", [0, 1])
def test_evening_reply_reaches_morning_initiative_after_dream(selected_private_case, selected):
    from types import SimpleNamespace
    from tests.postgres.test_people_memory_overview import _document
    from tests.postgres.test_memory_source_lifecycle import complete_dream_exchange
    from eva.application.memory_audience import MemoryAudience
    from eva.bootstrap.private_continuity import private_initiative_day_context, private_initiative_day_context_current
    case = selected_private_case
    at = NOW - timedelta(hours=12)
    principal = str(case.owner)
    conversation = f"dashboard:{case.binding}"
    message = "evening-reply:" + principal
    doc = replace(_document(message), tenant_id=case.query.tenant_id,
        installation_id=case.query.installation_id, principal_id=principal,
        audience=MemoryAudience.private_person(principal_id=principal), project_id=None,
        conversation_id=conversation, source_ref=message, evidence_ref="conversation-reply:"+message,
        document_id=conversation+":exchange:"+message, retention_mode="dream",
        content="User: The neighbour will handle it tomorrow; no reminder needed.",
        occurred_at=at.strftime("%Y-%m-%dT%H:%M:%SZ"))
    f = complete_dream_exchange(case.engine, doc, now=at, selected=selected)
    assert f.outbox.compact_day_sources(now=NOW) == ()
    runtime = SimpleNamespace(_owner_memory_sources=lambda: case.reader)
    view = private_initiative_day_context(runtime, now=NOW)
    assert [item["text"] for item in view["sources"]] == [doc.content]
    assert view["sources"][0]["retention_state"] == ("retained" if selected else "not_selected")
    assert private_initiative_day_context_current(runtime, view, now=NOW)
    f.outbox.erase_content(principal_sha256=hashlib.sha256(principal.encode()).hexdigest(),
        document_id=doc.document_id, operation_sha256="cd"*32, erased_at=NOW)
    assert not private_initiative_day_context_current(runtime, view, now=NOW)


def test_topic_terms_match_only_verified_private_user_text_before_limit(selected_private_case):
    case = selected_private_case
    seed(case, "oude groep", seconds=90, conversation="telegram:-101",
         ingress_changes={"text": "Ik eet mee"})
    correct = seed(case, "correctie", seconds=80, content="Gebruiker (directe bron): Ik eet toch thuis.",
                   ingress_changes={"text": "Ik eet toch thuis."})
    seed(case, "uitgesloten", seconds=70, project="geen", ingress_changes={"text": "samen eten"})
    for n in range(5):
        seed(case, "ander" + str(n), seconds=10 + n)
    result = case.reader.recent_private_exchanges(now=NOW, limit=1, terms=("eten", "eet"))
    assert [doc.document_id for doc, state in result] == [correct.document_id]
    assert not case.reader.recent_private_exchanges(now=NOW, terms=("mee",))
    with pytest.raises(ValueError):
        case.reader.recent_private_exchanges(now=NOW, terms=("eet | project",))
    from types import SimpleNamespace
    from eva.bootstrap.family_life import _related
    runtime = SimpleNamespace(private_person_memory_sources=lambda p: case.reader)
    meal = {"terms": ["eet", "eten", "in"]}
    match = _related(runtime, NOW, meal, str(case.owner))
    assert match and match["text"] == "Gebruiker (directe bron): Ik eet toch thuis."
    long = "Ik eet vanavond mee. " + "En verder. " * 56 + "Ik eet toch niet mee."
    seed(case, "lang", seconds=3, content="Gebruiker (directe bron): " + long, ingress_changes={"text": long})
    assert _related(runtime, NOW, meal, str(case.owner)) is None
    assert _related(runtime, NOW, meal, str(case.owner), through=NOW - timedelta(seconds=5)) == match
    seed(case, "verschil", seconds=2, ingress_changes={"text": "Wij eten thuis."})
    assert _related(runtime, NOW, meal, str(case.owner)) is None


def test_delivery_cutoff_precedes_limit_but_keeps_current_erasure_and_expiry(selected_private_case):
    case = selected_private_case
    delivered = NOW - timedelta(seconds=40)
    source = seed(case, "original", seconds=40)
    seed(case, "expired", seconds=60,
         retention_until=(NOW - timedelta(seconds=2)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    seed(case, "overday", seconds=86401)
    for n in range(3):
        seed(case, f"later{n}", seconds=20 + n)
    assert source.document_id not in {doc.document_id for doc, _ in case.reader.recent_private_exchanges(now=NOW)}
    before = case.reader.recent_private_exchanges(now=NOW, through=delivered)
    assert [doc.document_id for doc, _ in before] == [source.document_id]
    case.outbox.erase_content(principal_sha256=hashlib.sha256(str(case.owner).encode()).hexdigest(),
        document_id=source.document_id, operation_sha256="ab"*32, erased_at=NOW)
    assert not case.reader.recent_private_exchanges(now=NOW, through=delivered)
    for invalid in (NOW + timedelta(seconds=1), NOW.replace(tzinfo=None)):
        with pytest.raises(ValueError, match="cutoff"):
            case.reader.recent_private_exchanges(now=NOW, through=invalid)


def test_day_revalidation_uses_one_exact_snapshot_and_rejects_erasure(selected_private_case):
    from types import SimpleNamespace

    from sqlalchemy import event

    from eva.bootstrap.private_continuity import private_initiative_day_context, private_initiative_day_context_current

    case = selected_private_case
    seed(case, "batch-dashboard", seconds=40)
    voice = seed(case, "batch-voice", seconds=30, conversation="voice:private")
    seed(case, "batch-telegram", seconds=20, principal="telegram:101", conversation="telegram:101")
    runtime = SimpleNamespace(_owner_memory_sources=lambda: case.reader)
    view = private_initiative_day_context(runtime, now=NOW)
    assert len(view["sources"]) == 3
    for i in range(4):
        seed(case, "newer-batch-" + str(i), seconds=i+1)
    statements = []

    def collect(_conn, _cursor, statement, *_):
        if "recent_private_ingress" in statement:
            statements.append(statement)

    event.listen(case.engine, "before_cursor_execute", collect)
    try:
        assert private_initiative_day_context_current(runtime, view, now=NOW)
    finally:
        event.remove(case.engine, "before_cursor_execute", collect)
    assert len(statements) == 1 and "DISTINCT ON" in statements[0]
    case.outbox.erase_content(principal_sha256=hashlib.sha256(str(case.owner).encode()).hexdigest(),
        document_id=voice.document_id, operation_sha256="ab"*32, erased_at=NOW)
    assert not private_initiative_day_context_current(runtime, view, now=NOW)

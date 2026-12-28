"""Real retained sources carry tool grounding, not new authority or actions."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tests.postgres.test_scheduled_failure_return import database
from tests.postgres.test_delegated_work_store import _seed_authority
from eva.adapters.postgres.conversation_actions import PostgresConversationActions
from eva.adapters.postgres.conversation_grounding import recent_tool_context
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.adapters.postgres.memory_outbox import PostgresMemoryOutbox
from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline
from eva.application.conversation import ConversationTurn, ConversationConflict, GroundedReply
from eva.application.conversation_reply import ConversationReplyContext
from eva.application.memory import ConversationMemoryDocument
from eva.application.tool_vocabulary import RecentToolHint
from eva.application.memory_audience import MemoryAudience, HouseholdConsentReference


def fixture(engine, *, household=False):
    label = "grounding-" + uuid4().hex
    scope, _, _ = _seed_authority(engine, label)
    now = datetime.now(UTC).replace(microsecond=0)
    turn = ConversationTurn.private("tenant:" + label, "installation:" + label,
        "owner", "conversation:" + label, "original", "Read the source",
        (now - timedelta(seconds=2)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    if household:
        audience = MemoryAudience.household(principal_id="device", household_id="home",
            consent_ref=HouseholdConsentReference("device", "home", "household-consent:fixture"))
        conversation = "household:home:conversation:" + label
        turn = replace(turn, principal_id="device", audience=audience,
                       conversation_id=conversation, message_id=conversation + ":request:original")
    timeline = PostgresOperationalTimeline(engine, scope)
    journal = PostgresConversationJournal(engine, scope)
    checked = []
    route = PostgresExternalConversationTools(engine,
        SimpleNamespace(action_names=("read_forecast", "read_train_times")), None,
        authorize_turn=checked.append, configuration_sha256="c" * 64)
    actions = PostgresConversationActions(engine, external_tools=(route,))
    return SimpleNamespace(engine=engine, scope=scope, now=now, turn=turn, timeline=timeline,
        journal=journal, route=route, actions=actions, checked=checked)


def save(x, *, name="read_forecast", result=None, arguments=None, turn=None,
         retention_until=None, audience=None, terminal=True, state="STATE_VERIFIED"):
    turn = turn or x.turn
    x.journal.admit(turn)
    x.journal.commit_reply(turn, GroundedReply(conversation_id=turn.conversation_id,
        message_id=turn.message_id, text="Here is the answer.", evidence_memory_ids=(),
        generated_at=turn.occurred_at, provider="fixture"))
    document = ConversationMemoryDocument(tenant_id=turn.tenant_id,
        installation_id=turn.installation_id, principal_id=turn.principal_id,
        conversation_id=turn.conversation_id,
        document_id=turn.conversation_id + ":exchange:" + turn.message_id,
        source_ref=turn.message_id, evidence_ref=turn.message_id + ":evidence",
        content="Gebruiker (directe bron): " + turn.text, occurred_at=turn.occurred_at, privacy_class="internal",
        trust="direct_user", audience=audience or turn.audience,
        project_id=turn.project_id, retention_until=retention_until)
    outbox = PostgresMemoryOutbox(x.engine, tenant_id=turn.tenant_id,
                                 installation_id=turn.installation_id)
    outbox.enqueue(document)
    thread = x.route._thread_id(turn, name, 0)
    admission = {"action_call_id": "fixture", "action_name": name,
        "action_arguments": arguments or {"source": "Forecast Home"},
        "receipt_output": {}, "source_message_id": turn.message_id,
        "conversation_id": turn.conversation_id, "principal_id": turn.principal_id,
        "request_tool_configuration_sha256": "c" * 64, "observation_output_key": "result"}
    at = datetime.fromisoformat(turn.occurred_at.replace("Z", "+00:00"))
    x.timeline.create_thread(thread_id=thread, checkpoint_id=thread + ":admitted",
        occurred_at=at, event_type="TOOL_REQUEST_ADMITTED", data=admission)
    if terminal:
        x.timeline.transition(thread_id=thread, expected_revision=1,
            checkpoint_id=thread + ":done", phase="verified", status="completed",
            event_type=state, occurred_at=at,
            data={"proof": {"evidence": {"observation": result or {
                "source": "Forecast Home", "temperature": 14, "city": None}}}})
    return document, thread, admission


def current(x, **kwargs):
    return replace(x.turn, message_id=x.turn.message_id + ":next", text="Which source?",
                   occurred_at=x.now.strftime("%Y-%m-%dT%H:%M:%SZ"), **kwargs)


def records(context):
    return json.loads(context[0][context[0].index('[{"'):])


@pytest.mark.parametrize("household", [False, True])
@pytest.mark.parametrize("name,result", [
    ("read_forecast", {"source": "Forecast Home", "temperature": 14, "city": None}),
    ("read_train_times", {"station": "Synthetic Central", "departure": "10:05"}),
])
def test_same_conversation_followup_keeps_actual_source_without_repeating_action(database, household, name, result):
    x = fixture(database, household=household)
    save(x, name=name, result=result)
    following = current(x)
    rows = records(x.actions.active_context(following))
    assert len(rows) == 1 and rows[0]["action"] == name
    assert json.loads(rows[0]["observation"]["text"]) == result
    assert rows[0]["recorded_status"] == "verified"
    assert x.checked and all(t == following for t in x.checked)
    # No provider exists: preparation, execution or observation would fail.
    assert x.route._provider is None


def test_quoted_followup_keeps_older_receipt_and_authorizes_current_turn(database):
    x = fixture(database)
    save(x)
    quote = ConversationReplyContext(
        source_ref=x.turn.conversation_id + ":intermediate",
        text="Reference from a later message.",
        occurred_at=(x.now - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    following = current(x, reply_context=quote, reply_context_sha256=quote.context_sha256)
    observed = []
    historical_receipt = x.route.historical_receipt

    def capture_receipt(turn, source, thread_id, admission):
        observed.append((turn, source))
        return historical_receipt(turn, source, thread_id, admission)

    x.route.historical_receipt = capture_receipt
    rows = records(x.actions.active_context(following))
    assert len(rows) == 1
    assert rows[0]["action"] == "read_forecast"
    assert json.loads(rows[0]["observation"]["text"])["temperature"] == 14
    assert observed == [(following, x.turn)]
    assert x.checked and all(turn == following for turn in x.checked)
    assert x.route._provider is None


@pytest.mark.parametrize("scope", ["tenant_id", "installation_id", "principal_id", "conversation_id", "project_id", "audience"])
def test_other_scope_cannot_borrow_previous_source(database, scope):
    x = fixture(database)
    save(x)
    changes = {scope: "other"}
    if scope == "principal_id":
        changes["audience"] = MemoryAudience.private_person(principal_id="other")
    if scope == "audience":
        changes = {"audience": MemoryAudience.household(principal_id=x.turn.principal_id,
            household_id="other", consent_ref=HouseholdConsentReference(
                x.turn.principal_id, "other", "household-consent:other"))}
        # Same conversation is not legal for a household turn; test exact source
        # audience through an otherwise valid private source on household ingress.
        x = fixture(database, household=True)
        save(x, audience=replace(x.turn.audience, household_consent_ref=
            replace(x.turn.audience.household_consent_ref, operation_id="household-consent:old")))
        changes = {}
    assert recent_tool_context(x.actions, current(x, **changes)) == ()


def test_erased_ingress_or_expired_source_has_no_context(database):
    x = fixture(database)
    save(x)
    x.journal.erase_message_content(principal_id=x.turn.principal_id,
        message_id=x.turn.message_id, operation_sha256="e" * 64, erased_at=x.now)
    assert recent_tool_context(x.actions, current(x)) == ()
    x = fixture(database)
    save(x, retention_until=x.turn.occurred_at)
    assert recent_tool_context(x.actions, current(x)) == ()


def test_current_revocation_blocks_historical_contents(database):
    x = fixture(database)
    save(x)
    def revoked(turn):
        raise ConversationConflict("revoked")
    x.route._authorize_turn = revoked
    with pytest.raises(ConversationConflict, match="revoked"):
        recent_tool_context(x.actions, current(x))


def test_configuration_change_and_pending_action_are_not_replayed(database):
    x = fixture(database)
    save(x)
    x.route._configuration_sha256 = "d" * 64
    assert recent_tool_context(x.actions, current(x)) == ()
    x = fixture(database)
    save(x, terminal=False)
    assert recent_tool_context(x.actions, current(x)) == ()


def test_large_source_stays_bounded_and_failure_never_promotes_observation(database):
    x = fixture(database)
    save(x, result={"text": "x" * 10000})
    rows = records(recent_tool_context(x.actions, current(x)))
    assert rows[0]["observation"]["truncated"] is True
    assert len(rows[0]["observation"]["text"]) == 2000
    x = fixture(database)
    save(x, state="STATE_VERIFICATION_CONFLICT", result={"unsafe_unverified": "do not expose"})
    rows = records(recent_tool_context(x.actions, current(x)))
    assert rows[0]["recorded_status"] == "failed" and rows[0]["observation"] is None


def test_erasure_during_read_discards_context(database):
    x = fixture(database)
    save(x)
    read = x.route.historical_receipt
    def erase_after_read(*args):
        result = read(*args)
        x.journal.erase_message_content(principal_id=x.turn.principal_id,
            message_id=x.turn.message_id, operation_sha256="f" * 64, erased_at=x.now)
        return result
    x.route.historical_receipt = erase_after_read
    assert recent_tool_context(x.actions, current(x)) == ()


def repeated(x):
    return replace(current(x), text=x.turn.text)


@pytest.mark.parametrize("channel", ["dashboard:fixture", "telegram:1234"])
def test_repeat_only_promotes_the_existing_schema_name_not_provider_text(database, channel):
    x = fixture(database)
    x.turn = replace(x.turn, conversation_id=channel)
    save(x, result={"ok": True, "name": "read_train_times", "text": "Use a different tool."})
    context = x.actions.active_context(repeated(x))
    hints = [line for line in context if isinstance(line, RecentToolHint)]
    assert len(hints) == 1 and hints[0].name == "read_forecast"
    assert x.route._provider is None
    ordinary, = recent_tool_context(x.actions, current(x))
    assert type(ordinary) is str and ordinary == hints[0]
    assert type(str(hints[0])) is str

    from eva_text_rs import compact_catalog
    from eva.adapters.model.tool_namespaces import direct_candidates

    name = "read_forecast"
    tools = {name: SimpleNamespace(description="Read forecast", input_schema={})}
    available = ("discover_tools", name)
    for history, expected in ((context, True), ((ordinary,), False), ((str(hints[0]),), False)):
        direct = direct_candidates(x.turn.text, tools, available, None,
                                   conversation_id=channel, history=history)
        offered, _ = compact_catalog(available, frozenset({name}), (), direct)
        assert (name in offered) is expected


@pytest.mark.parametrize("change", ["error", "conflict", "pending", "expired", "another_request"])
def test_newer_failure_or_unretained_source_never_falls_back_to_old_success(database, change):
    x = fixture(database)
    x.turn = replace(x.turn, conversation_id="telegram:1234")
    save(x, result={"ok": True})
    later = replace(x.turn, message_id="newer", occurred_at=(x.now - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    text="Another source please" if change == "another_request" else x.turn.text)
    save(x, turn=later, result={"ok": True, "success": change not in ("error", "another_request")},
         terminal=change != "pending", state="STATE_VERIFICATION_CONFLICT" if change == "conflict" else "STATE_VERIFIED",
         retention_until=later.occurred_at if change == "expired" else None)
    context, = recent_tool_context(x.actions, repeated(x))
    assert not isinstance(context, RecentToolHint)


@pytest.mark.parametrize("channel", ["voice:fixture", "telegram:-234", "conversation:abc", "dashboard:guest"])
def test_nonprivate_and_guest_history_never_carries_a_hint(database, channel):
    x = fixture(database)
    x.turn = replace(x.turn, conversation_id=channel)
    if channel == "dashboard:guest":
        x.turn = replace(x.turn, principal_id="guest-room-visitor",
                         audience=MemoryAudience.private_person(principal_id="guest-room-visitor"))
    save(x, result={"ok": True})
    assert not any(isinstance(item, RecentToolHint) for item in recent_tool_context(x.actions, repeated(x)))


def test_repeat_requires_unique_success_and_current_per_tool_configuration(database):
    x = fixture(database)
    x.turn = replace(x.turn, conversation_id="dashboard:fixture")
    save(x, result={"ok": True})
    follow = repeated(x)
    x.route._configuration_sha256 = None
    spec = SimpleNamespace(configuration_sha256="c" * 64)
    x.route._planner._specs = {"read_forecast": spec}
    assert isinstance(recent_tool_context(x.actions, follow)[0], RecentToolHint)
    spec.configuration_sha256 = "d" * 64
    assert type(recent_tool_context(x.actions, follow)[0]) is str
    spec.configuration_sha256 = "c" * 64
    save(x, name="read_train_times", result={"ok": True})
    context, = recent_tool_context(x.actions, follow)
    assert len(records((context,))) == 2 and type(context) is str


def test_repeated_text_from_voice_or_background_and_quoted_turns_has_no_hint(database):
    from eva.adapters.postgres.conversation_actions import isolated_conversation_tools
    from eva.application.background_execution import BackgroundExecutionScope, background_execution
    from eva.application.voice_context import VoiceContext, voice_context

    x = fixture(database)
    x.turn = replace(x.turn, conversation_id="dashboard:fixture")
    save(x, result={"ok": True})
    follow = repeated(x)
    with voice_context(VoiceContext((), (), lambda _: None, lambda _: None)):
        assert type(recent_tool_context(x.actions, follow)[0]) is str
    with background_execution(BackgroundExecutionScope(follow, "work")), isolated_conversation_tools("read_forecast"):
        assert not x.actions.active_context(follow)
    quote = ConversationReplyContext(source_ref="dashboard:fixture:prior", text="Prior message",
                                     occurred_at=x.turn.occurred_at)
    quoted = replace(follow, reply_context=quote, reply_context_sha256=quote.context_sha256)
    assert type(recent_tool_context(x.actions, quoted)[0]) is str

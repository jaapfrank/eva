"""A short lookup uses real indexed receipts, usage and no-replay recovery."""
from types import SimpleNamespace
import pytest
from eva.application.conversation import ConversationActionCall, ConversationModelUsage, ConversationConflict
from eva.bootstrap.public_lookup import PublicLookupActions
from tests.postgres.test_owner_research_continuation import Research, setup
from tests.postgres.test_operational_timeline import timeline_engine


class LookupResearch(Research):
    def native_research_timeout_seconds(self): return 20


@pytest.mark.parametrize("fail", [False, True])
def test_lookup_receipt_replays_without_new_provider_call_and_accounts_usage(timeline_engine, fail):
    turn, journal, _, _, _, _ = setup(timeline_engine, "short-lookup-" + str(fail))
    model = LookupResearch(fail)
    authority = SimpleNamespace(available_action_names=lambda _: ("start_background_research",))
    actions = PublicLookupActions(timeline_engine, model, authority)
    call = ConversationActionCall("lookup", "search_public_info", {
        "question": "What does the public specification say?", "public_review": "public_unlinked"})
    receipt = actions.execute(turn, call)
    assert receipt.output["status"] == ("failed" if fail else "verified")
    if not fail:
        assert receipt.output["result"]["sources"]
        assert receipt.output["result"]["content"] == "PRIMARY_SOURCE_FINDING"
    restarted = PublicLookupActions(timeline_engine, model, authority)
    assert restarted.pending(turn) == receipt
    assert restarted.execute(turn, call) == receipt
    assert model.calls == 1
    usage = journal.model_usage(turn)
    assert usage.measurement == "measured" and usage.model_attempts == 1
    assert usage.input_tokens == (39122 if fail else 500)


def test_revoked_lookup_never_dispatches(timeline_engine):
    turn, journal, _, _, _, _ = setup(timeline_engine, "short-lookup-revoked")
    model = LookupResearch()
    actions = PublicLookupActions(timeline_engine, model,
        SimpleNamespace(available_action_names=lambda _: ()))
    with pytest.raises(ConversationConflict):
        actions.execute(turn, ConversationActionCall("lookup", "search_public_info", {
            "question": "Public specification", "public_review": "public_unlinked"}))
    assert model.calls == 0


def test_public_answer_uses_one_conversation_choice_and_one_lookup(timeline_engine):
    from eva.adapters.postgres.conversation_actions import PostgresConversationActions, isolated_conversation_tools
    from eva.application.conversation import LivingConversation
    from tests.application.test_contact_model import IDENTITY, Model
    from tests.application.test_conversation import _Memory
    from tests.postgres.test_owner_research_continuation import URL

    turn, _, _, _, _, _ = setup(timeline_engine, "standalone-lookup")
    lookup = LookupResearch()
    provider = PublicLookupActions(timeline_engine, lookup,
        SimpleNamespace(available_action_names=lambda _: ("start_background_research",)))
    actions = PostgresConversationActions(timeline_engine, external_tools=(provider,))
    def choose(_, context):
        assert context["completed_action"] is None, "A complete answer was sent for rewriting"
        return ConversationActionCall("lookup", "search_public_info", {
            "question": "Public specification", "public_review": "public_unlinked", "answer_directly": True})
    model = Model(choose)
    with isolated_conversation_tools("search_public_info"):
        answer = LivingConversation(_Memory(), model, IDENTITY, actions).respond(turn)
    assert len(model.calls) == lookup.calls == 1
    assert "PRIMARY_SOURCE_FINDING" in answer.text and URL in answer.text


@pytest.mark.parametrize(("kind", "mode"), [
    (kind, mode) for kind in ("lookup", "calendar")
    for mode in ("direct", "missing", "delayed", "unavailable")
] + [("calendar", "empty")])
def test_one_answer_from_the_requested_source_in_the_original_turn(
        timeline_engine, monkeypatch, kind, mode):
    from concurrent.futures import ThreadPoolExecutor
    import hashlib
    import json
    from threading import Event
    from unittest.mock import Mock

    from eva.adapters.postgres.conversation_actions import PostgresConversationActions
    from eva.application.conversation import ConversationTurn, LivingConversation
    from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime
    from eva.providers import smart_home_fast_actions as smart
    from eva.providers.home_assistant import HomeAssistantProviderSettings
    from tests.application.test_contact_model import IDENTITY, Model
    from tests.application.test_conversation import _Memory
    from tests.postgres.test_owner_research_continuation import URL

    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    monkeypatch.delenv("EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE", raising=False)
    monkeypatch.setenv("EVA_HOME_ASSISTANT_FAMILY_CALENDAR_ENTITY", "calendar.shared")
    monkeypatch.setenv("EVA_CONVERSATION_TIMEZONE", "Europe/Amsterdam")
    waiting, release = Event(), Event()
    question = ("Wat zegt de openbare specificatie?" if kind == "lookup"
                else "Wat is het volgende op de gezinsagenda?")
    turn = ConversationTurn.private("tenant-" + mode, "fixture", "owner", "dashboard:fixture",
        "message:" + kind, question, "2026-12-04T16:00:00Z")

    def delay():
        if mode == "delayed":
            waiting.set()
            assert release.wait(10)

    queries = []

    class Source(LookupResearch):
        def research_current_options(self, **kwargs):
            queries.append(kwargs["question"])
            delay()
            from eva.adapters.model.contracts import ConversationModelUnavailable, ResearchSourceCoverageError
            if mode in {"missing", "unavailable"}:
                self.calls += 1
                if mode == "missing":
                    raise ResearchSourceCoverageError(URL)
                raise ConversationModelUnavailable("offline")
            return super().research_current_options(**kwargs)

    lookup = Source()
    public = PublicLookupActions(timeline_engine, lookup, SimpleNamespace(
        available_action_names=lambda current: ("start_background_research",) if current == turn else ()))
    paths = []

    def fixture_http(url, token, method, path, **kwargs):
        paths.append((method, path.split("?")[0]))
        delay()
        if mode in {"missing", "unavailable"}:
            return (404 if mode == "missing" else 503), {}, b"[]"
        rows = [] if mode == "empty" else [{"summary": "Samen eten",
            "start": {"dateTime": "2026-12-04T17:00:00Z"}, "end": {"dateTime": "2026-12-04T18:00:00Z"},
            "description": "private-note", "location": "private-address"}]
        return 200, {}, json.dumps(rows).encode()

    monkeypatch.setattr(smart, "ha_http_request", fixture_http)
    calendar = smart.SmartHomeFastActions(HomeAssistantProviderSettings(
        endpoint_url="http://127.0.0.1:1", credential="fixture", effects_enabled=False,
        effect_allowlist=(), effect_principal_sha256_allowlist=(hashlib.sha256(b"owner").hexdigest(),),
        event_domains=("light",), api_enabled=True))
    for principal, channel in (("other", "dashboard:other"), ("guest-room-visitor", "household:guest:screen")):
        denied = ConversationTurn.private(turn.tenant_id, turn.installation_id,
            principal, channel, "denied", question, turn.occurred_at)
        with pytest.raises(ConversationConflict):
            calendar.execute(denied, ConversationActionCall("unauthorized", smart.SMART_HOME_LIVE.name,
                {"operation": "read_family_calendar"}))
        with pytest.raises(ConversationConflict):
            public.execute(denied, ConversationActionCall("unauthorized", "search_public_info",
                {"question": question, "public_review": "public_unlinked"}))
    assert not paths and lookup.calls == 0
    actions = PostgresConversationActions(timeline_engine, external_tools=(public, calendar))

    def choose(current, context):
        assert current == turn
        last = context["completed_action"]
        if last is None:
            if kind == "lookup":
                return ConversationActionCall("lookup", "search_public_info", {
                    "question": question, "public_review": "public_unlinked", "answer_directly": True})
            return ConversationActionCall("calendar", smart.SMART_HOME_LIVE.name,
                {"operation": "read_family_calendar"})
        if kind == "lookup":
            assert last.output["status"] != "verified"
            return "Ik kon de openbare bron niet controleren."
        assert "private-note" not in repr(last) and "private-address" not in repr(last)
        if not last.output["ok"]:
            return "Ik kan de gezinsagenda niet bereiken."
        events = last.output["events"]
        return events[0]["summary"] if events else "De gezinsagenda is leeg."

    memory, model = _Memory(), Model(choose)
    runtime = PostgresHindsightMemoryRuntime(timeline_engine, memory,
        LivingConversation(memory, model, IDENTITY, actions), Mock(), actions, background_work_enabled=False)
    journal = runtime._journal(turn)
    if mode == "delayed":
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(runtime._respond_admitted, turn)
            try:
                assert waiting.wait(10)
                assert journal.committed_reply(turn) is None
            finally:
                release.set()
            answer = pending.result(timeout=10)
    else:
        answer = runtime._respond_admitted(turn)
    assert journal.committed_reply(turn) == answer
    count = len(model.calls)
    assert runtime._respond_admitted(turn) == answer and len(model.calls) == count
    assert (answer.conversation_id, answer.message_id) == (turn.conversation_id, turn.message_id)
    if kind == "calendar":
        assert lookup.calls == 0 and paths == [("GET", "/api/calendars/calendar.shared")]
        assert answer.text == {"empty": "De gezinsagenda is leeg.",
            "missing": "Ik kan de gezinsagenda niet bereiken.",
            "unavailable": "Ik kan de gezinsagenda niet bereiken."}.get(mode, "Samen eten")
    else:
        assert lookup.calls == 1 and queries == [question] and not paths
        if mode in {"direct", "delayed"}:
            assert count == 1 and answer.text.count("PRIMARY_SOURCE_FINDING") == answer.text.count(URL) == 1
        else:
            assert answer.text == "Ik kon de openbare bron niet controleren."

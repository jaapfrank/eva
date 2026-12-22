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

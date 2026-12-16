"""Revisit only an exact, private journal exchange. Never infer consent."""
from dataclasses import replace
from datetime import datetime, timedelta
import os

import pytest

from eva.application.conversation import RecentConversationMessage as Message
from eva.application.conversation_reply import ConversationReplyContext
from eva.application.outcome_learning import REVISIT, previous_exchange, revisit
from eva.contracts.canonical_json import canonical_sha256
from tests.application.test_contact_model import turn


def pair(turn):
    """Match the two events emitted by PostgresConversationJournal.recent."""
    source = canonical_sha256({"conversation_id": turn.conversation_id,
                               "message_id": turn.conversation_id + ":earlier"})
    return (Message("Gebruiker", "Kun je de uitleg geven?", turn.occurred_at, source_turn_sha256=source),
            Message("Eva", "Dat gaat zo.", turn.occurred_at, source_turn_sha256=source))


_SIGNALS = [
    ("Dat is me te lang.", "adjustment"),
    ("Nee, dit is mij toch te uitgebreid!", "adjustment"),
    ("Vanavond liever wat zachter.", "adjustment"),
    ("Deze keer toch liever iets anders", "adjustment"),
    ("Het mag wel wat korter", "adjustment"),
    ("  Dat mag een beetje minder, graag.", "adjustment"),
    ("Ik zei de andere.", "rephrase"),
    ("Dat klopt niet", "dispute"),
    ("Nee dat is niet zo.", "dispute"),
    ("Nee, er is geen pakket.", "dispute"),
    (", en daarbij was er geen bezoek en was ik het", "dispute"),
    ("Vertel iemand dat er geen bezoek is.", None),
    ("Er ligt helemaal geen pakketje.", "dispute"),
    ("Er staat hier echt niemand!", "dispute"),
    ("Je verstaat me niet.", "misunderstanding"),
    ("Je hebt mij niet goed verstaan!", "misunderstanding"),
    ("Nee, je hebt me weer verkeerd gehoord.", "misunderstanding"),
    ("Je hebt me misverstaan.", "misunderstanding"),
    ("Dat zei ik niet.", "misunderstanding"),
    ("[Stemherkenning: geverifieerde spreker is Alex (97% stemmatch)] Dat klopt niet.", "dispute"),
    ("[Stemherkenning: geverifieerde spreker is Bo (91% stemmatch)]\nIk bedoelde de andere.", "rephrase"),
    ("[Stemherkenning: geverifieerde spreker is Jo (85% stemmatch)] Je verstaat me niet.",
     "misunderstanding"),
    ("[Stemherkenning: geverifieerde spreker is Lee (95% stemmatch)] Het mag wat korter.", "adjustment"),
    ("[Stemherkenning: geverifieerde spreker is Naam] Dat klopt niet.", None),
    ("Prima.\n[Eerder in dit lopende spraakgesprek: Nee, er is geen pakket.]", None),
    ("De klant zei 'je hebt me verkeerd begrepen'.", None),
    ("Is er geen pakket?", None),
    ("Er staat een auto.", None),
    ("Je begrijpt me niet!", "misunderstanding"),
    ("Ik wil liever wat zachter licht.", None),
    ("Vanavond liever wat muziek.", None),
    ("Mag het vanavond wat zachter?", None),
    ("Het mag wel wat kosten.", None),
    ("Dat is me te.", None),
    ("Liever niet", None),
    ("Prima!", None),
]


@pytest.mark.parametrize(("text", "signal"), _SIGNALS)
def test_indirect_adjustment_is_a_context_hint(text, signal):
    user = turn(text=text)
    assert revisit(user, pair(user)) == signal


@pytest.mark.skipif(not os.environ.get("EVA2_TEST_POSTGRES_DSN"), reason="requires the PostgreSQL fixture")
def test_postgres_replay_and_python_match_on_the_same_examples():
    import sqlalchemy as sa

    engine = sa.create_engine(os.environ["EVA2_TEST_POSTGRES_DSN"])
    label = sa.case(*[(sa.func.btrim(sa.bindparam("sample")).op("~*")(pattern), name)
                      for name, pattern in REVISIT.items()], else_=None)
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            for text, expected in _SIGNALS:
                user = turn(text=text)
                assert conn.scalar(sa.select(label), {"sample": text}) == expected == revisit(user, pair(user))
    finally:
        engine.dispose()


def test_immediate_recheck_is_bound_to_the_actual_last_exchange():
    from eva.application.preference_feedback import current_cue

    user = turn(text="[Stemherkenning: geverifieerde spreker is Alex (90% stemmatch)] Nee dat is niet zo.")
    question, answer = pair(user)
    cue, = current_cue(user, (question, answer))
    assert "betwiste aanname" in cue and "geen toestemming" in cue
    assert "Herhaal geen uitgevoerde of onzekere handeling" in cue
    assert "Alex" not in cue
    assert not current_cue(user, ())
    assert not current_cue(user, (question, replace(answer, playback_status="interrupted")))
    assert not current_cue(user, (question, replace(answer, source_turn_sha256="b" * 64)))
    assert not current_cue(replace(user, project_id="other"), (question, answer))
    assert not current_cue(replace(user, text="Prima.\n[Eerder in dit lopende spraakgesprek: Dat klopt niet]"),
                           (question, answer))


def test_real_journal_shape_ignores_only_interleaved_host_context():
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from uuid import uuid4

    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
    from eva.adapters.postgres.operational_timeline import TimelineScope

    user = replace(turn(text="Ik bedoelde de andere."), conversation_id="dashboard:one")
    engine = MagicMock()
    engine.url.get_backend_name.return_value = "postgresql"
    scope = TimelineScope(uuid4(), uuid4())
    journal = PostgresConversationJournal(engine, scope)

    def event(kind, value):
        return SimpleNamespace(event_type=kind, occurred_at=datetime.fromisoformat(user.occurred_at),
                               payload={"data": {"text": value, "message_id": "dashboard:one:earlier"}})

    conn = engine.connect.return_value.__enter__.return_value
    conn.in_transaction.return_value = True
    conn.in_nested_transaction.return_value = False
    conn.execute.return_value.one.return_value = (str(scope.tenant_id), str(scope.installation_id))
    conn.execute.return_value.all.return_value = [
        event("REPLY_COMMITTED", "Dat gaat zo."), event("INGRESS_COMMITTED", "Kun je de uitleg geven?")]
    recent = journal.recent(user)
    assert recent == pair(user)
    question, answer = recent
    family = Message("Gezinscontext", "{}", user.occurred_at)
    for role in ("Eerder privégesprek", "Eva via privé-Telegram", "Eva via persoonlijke herinnering"):
        injected = Message(role, "Ander gesprek.", user.occurred_at)
        assert previous_exchange(user, (family, question, injected, answer)) == recent
        assert revisit(user, (question, injected, answer)) == "rephrase"
        # A newer message makes it ambiguous which reply was corrected.
        assert previous_exchange(user, (*recent, injected)) is None


def test_unbound_partial_erased_mixed_newer_or_unknown_messages_block_revisit():
    user = turn(text="Dat klopt niet.")
    question, answer = pair(user)
    other = replace(answer, source_turn_sha256="b" * 64)
    unbound = Message("Eva", "Afgeleverd resultaat", user.occurred_at)
    for recent in (
        (), (answer,), (question,), (question, other), (question, unbound),
        (replace(question, role="Onbekende spreker"), answer),
        (replace(question, source_turn_sha256=None), unbound),
        (replace(answer, role="assistant", source_turn_sha256=None),),
        (question, unbound, answer), (question, answer, question),
        (question, answer, unbound), (question, replace(answer, playback_status="unconfirmed")),
        (question, replace(answer, playback_status="interrupted")),
        (question, Message("system", "Ander bericht", user.occurred_at), answer),
    ):
        assert previous_exchange(user, recent) is None
        assert revisit(user, recent) is None


def test_stale_future_or_same_turn_is_not_a_new_correction():
    user = turn(text="Ik bedoelde de andere.")
    question, answer = pair(user)
    for seconds, allowed in ((-1, False), (0, True), (900, True), (901, False)):
        stamp = datetime.fromisoformat(user.occurred_at) + timedelta(seconds=seconds)
        now = replace(user, occurred_at=stamp.strftime("%Y-%m-%dT%H:%M:%SZ"))
        assert bool(previous_exchange(now, (question, answer))) is allowed
    assert previous_exchange(replace(user, message_id="conversation:earlier"), (question, answer)) is None
    newer = datetime.fromisoformat(user.occurred_at) + timedelta(seconds=1)
    assert previous_exchange(user, (replace(question, occurred_at=newer.strftime("%Y-%m-%dT%H:%M:%SZ")), answer)) is None


def test_private_scope_must_still_match():
    from eva.application.memory_audience import HouseholdConsentReference, MemoryAudience

    user = turn(text="Ik bedoelde de andere.")
    quote = ConversationReplyContext("conversation:quoted", "Eerdere bron", user.occurred_at)
    audience = MemoryAudience.household(principal_id=user.principal_id, household_id="home",
        consent_ref=HouseholdConsentReference(user.principal_id, "home", "household-consent:test"))
    for source in (
        replace(user, conversation_id="household:guest:example"),
        replace(user, conversation_id="household:home:conversation:speaker",
                message_id="household:home:conversation:speaker:one", audience=audience),
        replace(user, conversation_id="initiative-task:example"),
        replace(user, conversation_id="telegram:-10"),
        replace(turn(principal="telegram:1", text=user.text), conversation_id="telegram:2"),
        turn(principal="guest-room-visitor", text=user.text),
        replace(user, project_id="other"), replace(user, reply_context=quote),
        replace(user, reply_context_sha256="1" * 64), replace(user, media_context_sha256="2" * 64),
    ):
        assert revisit(source, pair(source)) is None

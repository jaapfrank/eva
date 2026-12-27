"""Opt-in logical recovery between two freshly created, disposable PostgreSQL servers."""
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import timedelta
import os
import re
import secrets
import subprocess
import time
from unittest.mock import Mock

from alembic.config import Config
import pytest
import sqlalchemy as sa

from eva.adapters.postgres.telegram_ingress import PostgresTelegramIngressStore
from eva.adapters.postgres.telegram_pairing import PostgresTelegramPairingStore
from eva.application.conversation import ConversationConflict, ConversationTurn, LivingConversation
from eva.application.telegram_ingress import TelegramInboundMessage, TelegramIngressWorker
from eva.application.telegram_pairing import TelegramPairingResponder
from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime
from eva.bootstrap.telegram_ingress import InProcessLivingCoreTurnAdapter
from tests.application.test_contact_model import IDENTITY, Model
from tests.application.test_conversation import _Memory
from tests.postgres.test_operational_timeline import EVA2_ROOT, NOW, _pairing_bindings, _upgrade


IMAGE = "postgres@sha256:472efd9a66f2b2f1a5aeb18b28de74332e6ef88c2b93a1a5d812fb6db67a5f60"
SCOPE = {"tenant_id": "test-restore", "installation_id": "test-home"}
DB = "eva2_living_disposable_restore"


def _docker(*args, data=None, env=None):
    return subprocess.run(["docker", *args], input=data, env=env, stdout=subprocess.PIPE,
                          check=True, timeout=60).stdout


@contextmanager
def _server(*, restore=None):
    # No host paths, inherited DSN or caller-supplied container name. Preserve
    # ownership and grants in the archive by provisioning roles via migrations.
    password = secrets.token_hex(24)
    cid = _docker("run", "--pull=never", "--rm", "-d", "--tmpfs", "/var/lib/postgresql/data",
                  "-p", "127.0.0.1::5432", "-e", "POSTGRES_PASSWORD", "-e", "POSTGRES_DB=" + DB,
                  IMAGE, env=dict(os.environ, POSTGRES_PASSWORD=password)).decode().strip()
    assert re.fullmatch("[a-f0-9]{64}", cid)
    try:
        for _ in range(60):
            try:
                _docker("exec", cid, "pg_isready", "-h", "127.0.0.1", "-U", "postgres")
                break
            except subprocess.CalledProcessError:
                time.sleep(0.25)
        else:
            pytest.fail("disposable PostgreSQL failed to start")
        port = int(_docker("port", cid, "5432/tcp").decode().split(":")[-1])
        url = sa.URL.create("postgresql+psycopg", host="127.0.0.1", port=port,
                            username="postgres", password=password, database=DB)
        # On the second server migrate a separate catalogue so the actual
        # destination database is empty before pg_restore.
        setup = sa.create_engine(url if restore is None else url.set(database="postgres"))
        try:
            config = Config(str(EVA2_ROOT / "deploy/alembic.ini"))
            config.set_main_option("sqlalchemy.url", setup.url.render_as_string(hide_password=False))
            _upgrade(setup, config)
        finally:
            setup.dispose()
        if restore is not None:
            _docker("exec", "-i", cid, "pg_restore", "-U", "postgres", "-d", DB,
                    "--exit-on-error", "--single-transaction", data=restore)
        engine = sa.create_engine(url)
        try:
            yield engine, cid
        finally:
            engine.dispose()
    finally:
        _docker("stop", "-t", "1", cid)


def _runtime(engine, model, monkeypatch):
    cold_path = Mock()
    cold_path.foreground.side_effect = nullcontext
    core = PostgresHindsightMemoryRuntime(
        engine, Mock(), LivingConversation(_Memory(), model, IDENTITY), cold_path, Mock(),
        runtime_tenant_id=SCOPE["tenant_id"], runtime_installation_id=SCOPE["installation_id"],
        background_work_enabled=False)
    monkeypatch.setattr(core, "after_response", lambda *_: None)
    pairs = PostgresTelegramPairingStore(
        engine, tenant_id=SCOPE["tenant_id"], installation_id=SCOPE["installation_id"],
        trusted_bindings=_pairing_bindings(),
    )
    return core, pairs


def _receive(engine, core, pairs, provider):
    store = PostgresTelegramIngressStore(engine, tenant_id=SCOPE["tenant_id"], installation_id=SCOPE["installation_id"])
    adapter = InProcessLivingCoreTurnAdapter(core, **SCOPE)
    worker = TelegramIngressWorker(provider, adapter, store, _pairing_bindings(), dynamic_bindings=pairs)
    assert worker.run_once() == "processed"
    return store.next_offset()


def _verify(core, turn, answer):
    journal = core._journal(turn)
    assert journal.committed_reply(turn).text == answer
    events = journal._timeline.events(journal.load(turn).thread_id)
    pair = [(row.event_type, row.payload["data"]["text"]) for row in events
            if row.event_type in ("INGRESS_COMMITTED", "REPLY_COMMITTED")]
    assert pair == [("INGRESS_COMMITTED", turn.text), ("REPLY_COMMITTED", answer)]
    assert [row.text for row in journal.recent(turn)] == [turn.text, answer]
    stranger = ConversationTurn.private(turn.tenant_id, turn.installation_id, "person:other",
        turn.conversation_id, turn.message_id, turn.text, turn.occurred_at)
    assert not journal.recent(stranger)
    with pytest.raises(ConversationConflict):
        journal.committed_reply(stranger)


@pytest.mark.skipif(os.environ.get("EVA_TEST_JOURNAL_RESTORE") != "1", reason="explicit local Docker proof only")
def test_restore_pairing_shared_journal_and_processed_offset(monkeypatch, tmp_path):
    monkeypatch.setenv("EVA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path / "test" / "models"))
    (tmp_path / "test" / "models").mkdir(parents=True)
    provider = Mock(spec=["poll", "send_reply"])
    inbound = TelegramInboundMessage(81008, "404", 904, 404, NOW + timedelta(seconds=2), "Wat is het proefwoord?")
    provider.poll.return_value = (inbound,)  # Force redelivery even after a durable acknowledgement.
    provider.send_reply.return_value = "telegram:404:9904"
    dashboard = ConversationTurn.private(SCOPE["tenant_id"], SCOPE["installation_id"], "person:jaap",
        "dashboard:test", "dashboard:one", "Wat is de proefkleur?", NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
    model = Model(lambda turn, _: "Blauw." if turn == dashboard else "Papier.")
    with _server() as (engine, cid):
        core, pairs = _runtime(engine, model, monkeypatch)
        responder = TelegramPairingResponder(pairs, derivation_secret=b"p" * 32)
        challenge = responder.begin(update_id=81007, sender_id=404, chat_id="404", now=NOW)
        assert challenge
        assert responder.confirm(code=challenge.split()[-1], sender_id=101, chat_id="101",
                                 now=NOW + timedelta(seconds=1)) == "Gekoppeld."
        assert core.respond(dashboard).text == "Blauw."
        assert _receive(engine, core, pairs, provider) == 81009
        assert len(model.calls) == 2
        telegram = model.calls[1][0][0]
        assert telegram.principal_id == dashboard.principal_id and telegram.message_id == "telegram:404:904"
        _verify(core, dashboard, "Blauw.")
        _verify(core, telegram, "Papier.")
        dump = _docker("exec", cid, "pg_dump", "-Fc", "-U", "postgres", DB)

    after = Model(lambda *_: pytest.fail("model called for already completed message"))
    with _server(restore=dump) as (engine, restored):
        assert restored != cid
        core, pairs = _runtime(engine, after, monkeypatch)
        assert pairs.resolve(telegram_user_id=404, chat_id="404") == dashboard.principal_id
        assert pairs.resolve(telegram_user_id=404, chat_id="202") is None
        assert _receive(engine, core, pairs, provider) == 81009
        provider.poll.assert_called_with(offset=81009)
        assert core.respond(dashboard).text == "Blauw."
        assert core.respond(telegram).text == "Papier."
        _verify(core, dashboard, "Blauw.")
        _verify(core, telegram, "Papier.")
        with pytest.raises(ConversationConflict):
            core._respond_admitted(replace(telegram, text="Andere vraag onder hetzelfde nummer"))
        assert not after.calls
        provider.send_reply.assert_called_once_with(inbound, "Papier.")

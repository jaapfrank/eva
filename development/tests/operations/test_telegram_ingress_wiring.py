from __future__ import annotations

import pytest

from eva.application.telegram_ingress import (
    TelegramPrincipalBinding,
    TelegramPrincipalBindings,
)
from eva.bootstrap import telegram_ingress
from eva.adapters.credentials import telegram_bindings


def test_v2_binding_file_carries_exact_database_binding(
    monkeypatch,
) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(
        telegram_bindings,
        "read_runtime_secret_file",
        lambda path, *, setting_name: (
            '{"bindings":[{"allowed_chat_ids":["101"],'
            '"principal_binding_id":"44444444-4444-4444-4444-444444444444",'
            '"principal_id":"33333333-3333-3333-3333-333333333333",'
            '"telegram_user_id":101}],'
            '"contract":"EvaTelegramPrincipalBindings/v2"}'
        ),
    )

    bindings = telegram_ingress.load_principal_bindings("/run/eva/bindings")

    assert bindings.resolve(101, "101") == (
        "33333333-3333-3333-3333-333333333333"
    )
    assert bindings.resolve_binding_id(101, "101").hex == (
        "44444444444444444444444444444444"
    )


def test_main_wires_one_pairing_store_as_responder_and_dynamic_resolver(
    monkeypatch,
) -> None:  # type: ignore[no-untyped-def]
    bindings = TelegramPrincipalBindings(
        (TelegramPrincipalBinding(101, "person:jaap", ("101",)),)
    )
    pairing_store = object()
    pairing_responder = object()
    provider = object()
    core = object()
    captured: dict[str, object] = {}

    class Engine:
        def dispose(self) -> None:
            captured["disposed"] = True

    class StoppedEvent:
        def is_set(self) -> bool:
            return True

    monkeypatch.setattr(
        telegram_ingress,
        "_required_environment",
        lambda name: name,
    )
    monkeypatch.setattr(
        telegram_ingress,
        "read_runtime_secret_file",
        lambda path, *, setting_name: (
            "p" * 32
            if setting_name == "EVA_TELEGRAM_PAIRING_SECRET_FILE"
            else "postgresql://eva:test@postgres/eva"
            if setting_name == "EVA_DATABASE_DSN_FILE"
            else "test-value"
        ),
    )
    monkeypatch.setattr(
        telegram_ingress, "load_principal_bindings", lambda path: bindings
    )
    monkeypatch.setattr(
        telegram_ingress.sa, "create_engine", lambda dsn, **kwargs: Engine()
    )
    monkeypatch.setattr(
        telegram_ingress, "TelegramBotApiAdapter", lambda **kwargs: provider
    )
    monkeypatch.setattr(
        telegram_ingress, "LivingCoreTurnHttpAdapter", lambda **kwargs: core
    )
    monkeypatch.setattr(
        telegram_ingress,
        "PostgresTelegramIngressStore",
        lambda *args, **kwargs: object(),
    )

    def create_pairing_store(*args, **kwargs):  # type: ignore[no-untyped-def]
        captured["pairing_store_created"] = True
        return pairing_store

    def create_pairing_responder(store, **kwargs):  # type: ignore[no-untyped-def]
        assert store is pairing_store
        captured["pairing_secret"] = kwargs["derivation_secret"]
        return pairing_responder

    def create_worker(*args, **kwargs):  # type: ignore[no-untyped-def]
        assert args[3] is bindings
        captured["bindings_reader"] = kwargs["bindings_reader"]
        captured["pairing_responder"] = args[4]
        captured["dynamic_bindings"] = kwargs["dynamic_bindings"]
        captured["reply_drafts"] = kwargs["reply_drafts"]
        captured["streaming_core"] = kwargs["streaming_core"]
        return object()

    monkeypatch.setattr(
        telegram_ingress, "PostgresTelegramPairingStore", create_pairing_store
    )
    monkeypatch.setattr(
        telegram_ingress, "TelegramPairingResponder", create_pairing_responder
    )
    monkeypatch.setattr(
        telegram_ingress,
        "PostgresTelegramGroupConsentStore",
        lambda *args, **kwargs: object(),
    )
    monkeypatch.setattr(
        telegram_ingress, "TelegramGroupConsentResponder", lambda store: object()
    )
    # No household data or binding files in this wiring test.
    from types import SimpleNamespace
    monkeypatch.setattr(telegram_ingress, "PersonDirectoryTelegramBridge",
        lambda **kw: SimpleNamespace(bootstrap=lambda: None, hh_state_mtime_ns=lambda: 0))
    monkeypatch.setattr(telegram_ingress, "TelegramIngressWorker", create_worker)
    monkeypatch.setattr(telegram_ingress, "Event", StoppedEvent)
    monkeypatch.setattr(telegram_ingress.signal, "signal", lambda *args: None)

    assert telegram_ingress.main() == 0
    reader = captured.pop("bindings_reader")
    assert callable(reader)
    bindings = TelegramPrincipalBindings((TelegramPrincipalBinding(202, "replacement", ("202",)),))
    assert reader() is bindings
    assert captured == {
        "disposed": True,
        "dynamic_bindings": pairing_store,
        "pairing_responder": pairing_responder,
        "pairing_secret": b"p" * 32,
        "pairing_store_created": True,
        "reply_drafts": provider,
        "streaming_core": core,
    }


@pytest.mark.parametrize("embedded", [True, False])
def test_reload_and_recheck_in_flight_without_mtime_change(monkeypatch, tmp_path, embedded):
    import asyncio
    import json
    import os
    from threading import Event
    from types import SimpleNamespace
    from unittest.mock import Mock

    path = tmp_path / "bindings.json"

    def publish(principal, mtime):
        path.write_text(json.dumps({
            "contract": "EvaTelegramPrincipalBindings/v1",
            "bindings": [{"principal_id": principal, "telegram_user_id": 101, "allowed_chat_ids": ["101"]}],
        }))
        path.chmod(0o600)
        os.utime(path, ns=(mtime, mtime))

    publish("first", 1_000_000_000)
    readers = []
    observed = []

    def compose(*, bindings_reader, **_):
        readers.append(bindings_reader)

        def poll(stop):
            observed.append(bindings_reader().resolve(101, "101"))
            if len(observed) == 1:
                publish("second", 2_000_000_000)
            else:
                stop.set()
                publish("third", 2_000_000_000)
                observed.append(bindings_reader().resolve(101, "101"))
        return SimpleNamespace(run_once_interruptible=poll)

    monkeypatch.setattr(telegram_ingress, "_compose_worker", compose)
    monkeypatch.setattr(telegram_ingress, "read_runtime_secret_file", lambda *a, **k: "s" * 32)
    monkeypatch.setattr(telegram_ingress, "TelegramBotApiAdapter", lambda **kw: object())
    monkeypatch.setattr(telegram_ingress, "PersonDirectoryTelegramBridge",
        lambda **kw: SimpleNamespace(bootstrap=lambda: None, hh_state_mtime_ns=lambda: 0))
    monkeypatch.setattr(telegram_ingress, "_log_redacted_retry", lambda error: pytest.fail(str(error)))
    if embedded:
        asyncio.run(telegram_ingress.run_embedded_telegram_ingress(
            engine=Mock(spec=telegram_ingress.sa.Engine), runtime=object(), bot_token="fixture", bindings_file=str(path),
            pairing_secret_file="unused", tenant_id="test", installation_id="test", stop_event=Event(),
        ))
    else:
        monkeypatch.setattr(telegram_ingress, "_required_environment",
                            lambda name: str(path) if name == "EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE" else "test")
        monkeypatch.setattr(telegram_ingress, "sqlalchemy_postgres_dsn", lambda _: "unused")
        monkeypatch.setattr(telegram_ingress.sa, "create_engine",
                            lambda *a, **k: SimpleNamespace(dispose=lambda: None))
        monkeypatch.setattr(telegram_ingress, "LivingCoreTurnHttpAdapter", lambda **kw: object())
        monkeypatch.setattr(telegram_ingress.signal, "signal", lambda *args: None)
        assert telegram_ingress.main() == 0
    assert len(readers) == 2
    assert observed == ["first", "second", "third"]
    path.unlink()
    for reader in readers:
        with pytest.raises(RuntimeError):
            reader()


def test_embedded_worker_does_not_wait_for_a_long_stop_poll_after_delivery(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    import hashlib
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import json
    from types import SimpleNamespace
    from threading import Event, Thread

    import sqlalchemy as sa

    from eva.adapters.connectors.telegram import TelegramBotApiAdapter
    from eva.application.telegram_ingress import TelegramIngressJob, TelegramCoreReply

    initial_update = {"update_id": 7001, "message": {
        "chat": {"id": 101}, "from": {"id": 101}, "date": 1787558400,
        "message_id": 501, "text": "Lees de proefstatus",
    }}
    poll_calls, sent, receipts = [], [], []
    control_entered, release_tail, delivered = Event(), Event(), Event()

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, _format, *_args):
            pass

        def do_POST(self):  # noqa: N802
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = self.path.rsplit("/", 1)[-1]
            if method == "getUpdates":
                poll_calls.append((data["offset"], data["timeout"]))
                if len(poll_calls) == 1:
                    # An ordinary lost response: close this fixture socket before the headers.
                    self.close_connection = True
                    return
                if len(poll_calls) == 2:
                    result = [initial_update]
                else:
                    control_entered.set()
                    if data["offset"] == 7001:
                        release_tail.wait(min(4, data["timeout"]))
                    result = []
            elif method == "sendMessageDraft":
                result = True
            elif method == "sendMessage":
                sent.append(data)
                result = {
                    "message_id": 9001, "chat": {"id": 101, "type": "private"},
                    "text": data["text"], "reply_to_message": {"message_id": 501},
                }
            else:
                raise AssertionError(f"Unexpected test provider request: {method}")
            body = json.dumps({"ok": True, "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class Store:
        def next_offset(self):
            return 7002 if delivered.is_set() else 7001

        def admit(self, message, *, principal_id, private_grant: str | None = None):
            return TelegramIngressJob(message, principal_id, "admitted", 1)

        def prepare_reply(self, job, reply, *, now):
            return replace(job, reply=reply)

        def claim_delivery(self, job, *, now):
            return job

        def acknowledge_delivery(self, job, receipt, *, now):
            receipts.append((job.message.update_id, receipt))
            delivered.set()

        def fail_processing(self, _job, error, *, now):
            raise error

        def mark_delivery_ambiguous(self, _job, error, *, now):
            raise error

    class Core:
        def respond_stream(self, message, *, principal_id, audience, on_delta):
            assert principal_id == "owner" and audience.kind == "private_person"
            assert control_entered.wait(3), "control check must start while the answer is pending"
            return TelegramCoreReply("telegram:101", "501", "Klaar", hashlib.sha256(b"Klaar").hexdigest())

    monkeypatch.setattr(telegram_ingress, "_pending_vault_callbacks", lambda: (lambda: "", lambda *_: None))
    monkeypatch.setattr(telegram_ingress, "_delegated_commands", lambda *_a, **_k: None)
    monkeypatch.setattr(telegram_ingress, "PostgresTelegramPairingStore", lambda *_a, **_k:
                        SimpleNamespace(resolve=lambda **_: None))
    monkeypatch.setattr(telegram_ingress, "PostgresTelegramIngressStore", lambda *_a, **_k: Store())
    monkeypatch.setattr(telegram_ingress, "PostgresTelegramGroupConsentStore", lambda *_a, **_k: object())
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        engine = sa.create_engine("sqlite://")
        try:
            api = TelegramBotApiAdapter(
                bot_token="123456:fixture", timeout_seconds=10,
                api_base_url=f"http://127.0.0.1:{server.server_port}",
            )
            worker = telegram_ingress._compose_worker(
                engine=engine, provider=api, core=Core(),
                bindings_reader=lambda: TelegramPrincipalBindings((TelegramPrincipalBinding(101, "owner", ("101",)),)),
                pairing_secret=b"x" * 32, tenant_id="test", installation_id="test",
            )
            with ThreadPoolExecutor(max_workers=1) as executor:
                turn = executor.submit(worker.run_once_interruptible, Event())
                try:
                    assert delivered.wait(3)
                    assert turn.result(timeout=2.0) == "processed"
                    assert poll_calls[:3] == [(7001, 10), (7001, 10), (7001, 1)]
                finally:
                    release_tail.set()
            assert len(sent) == 1 and sent[0]["text"] == "Klaar"
            assert receipts == [(7001, "telegram:101:9001")]
            assert worker.run_once() == "idle"
            assert poll_calls[-1] == (7002, 10)
            assert len(sent) == 1
        finally:
            release_tail.set()
            server.shutdown()
            thread.join(5)
            engine.dispose()

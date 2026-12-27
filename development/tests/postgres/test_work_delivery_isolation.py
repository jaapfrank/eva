"""Exercise the existing return paths together, without a real message or audio."""
from dataclasses import replace
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Event, Thread
from unittest.mock import Mock

from eva.adapters.connectors.telegram import TelegramProactiveDelivery
from eva.adapters.postgres.delegated_work_delivery import PostgresDelegatedWorkDeliveryStore
from eva.application.conversation import ConversationTurn
from eva.application.delegated_work_delivery import PrivateWorkDestination
from eva.application.telegram_ingress import TelegramPrincipalBindings, TelegramPrincipalBinding
from eva.operations.delegated_work_delivery import DelegatedWorkDeliveryWorker
from tests.bootstrap.test_native_work_delivery_fairness import speaker_scenario
from eva.application.memory_background import SemanticMemoryColdPathWorker
from tests.postgres.test_delegated_delivery_store import NOW, setup, admit, succeed
from tests.postgres.test_delegated_work_store import delegated_engine as delegated_engine


def test_lost_telegram_response_does_not_repeat_or_block_other_returns(delegated_engine, monkeypatch):
    received, release = Event(), Event()
    requests = []

    class LocalTelegram(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            assert self.path.endswith("/sendMessage")
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            chat = data["chat_id"]
            source = data["reply_parameters"]["message_id"]
            requests.append((chat, source))
            if (chat, source) == ("42", 1):
                received.set()
                release.wait(12)
                self.close_connection = True  # message received, connection lost before receipt
                return
            body = json.dumps({"ok": True, "result": {
                "message_id": 91, "chat": {"type": "private", "id": int(chat)}, "text": data["text"],
                "reply_to_message": {"message_id": source},
            }}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    now = NOW + timedelta(seconds=5)
    store, first, dest, one, _, auth = setup(delegated_engine, "lost-reply")
    admit(store, first, dest)
    succeed(store, first)
    other, second, _, two, bindings, owner = setup(delegated_engine, "other-reply")
    bindings[0] = TelegramPrincipalBindings((TelegramPrincipalBinding(
        53, str(owner["owner_principal_id"]), ("53",), str(owner["principal_binding_id"])),))
    turn = ConversationTurn.private("tenant:other-reply", "installation:other-reply", "telegram:53",
        "telegram:53", "telegram:53:1", "Other question", "2026-08-26T12:00:00Z")
    destination = PrivateWorkDestination.from_telegram_turn(turn, **owner, telegram_user_id=53,
        chat_id="53", bindings=bindings[0])
    admit(other, second, destination)
    succeed(other, second)
    speaker, spoken, actions, _, stopped_rooms = speaker_scenario(monkeypatch, "busy", False)

    with ThreadingHTTPServer(("127.0.0.1", 0), LocalTelegram) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        thread.start()

        def run(delivery, recipient):
            transport = TelegramProactiveDelivery(bot_token="123456:fixture", chat_id=recipient,
                api_base_url=f"http://127.0.0.1:{server.server_port}")
            return DelegatedWorkDeliveryWorker(delivery, transport, clock=lambda: now).run_once()

        progressed, done = Event(), Event()
        outcomes = []

        def send_result():
            outcome = run(one, "42")
            outcomes.append(outcome)
            done.set()
            return outcome

        def serve_rooms():
            if received.is_set() and not progressed.is_set():
                speaker.run_once()
                progressed.set()

        worker = SemanticMemoryColdPathWorker(Mock(), service_tasks=(serve_rooms,), result_delivery_task=send_result)
        try:
            worker.start()
            try:
                assert received.wait(5)
                assert progressed.wait(3), "Speaker delayed by an unrelated Telegram send"
                assert [data["entity_id"] for _, data in spoken] == ["assist_satellite.hall"]
                assert ("study", "defer", None) in actions and ("hall", "ack", "offered") in actions
                assert run(two, "53") == "acknowledged"
                assert two.status(second.work_id, **owner) == "delivery_acknowledged"
                assert not done.is_set()
            finally:
                release.set()
                worker.stop()
            assert outcomes == ["ambiguous"]
            restarted = PostgresDelegatedWorkDeliveryStore(store, destination_authority=one._destination_authority,
                                                           clock=lambda: now)
            assert restarted.status(first.work_id, **auth) == "delivery_ambiguous"
            assert run(restarted, "42") == "idle"
            stopped = first.model_copy(update={"work_id": first.work_id + ":stopped"})
            admit(store, stopped, replace(dest, origin_message_id="telegram:42:2"))
            assert store.request_stop(stopped.work_id, owner_principal_id=auth["owner_principal_id"],
                principal_binding_id=auth["principal_binding_id"], now=now).state == "stopped"
            following = first.model_copy(update={"work_id": first.work_id + ":following"})
            admit(store, following, replace(dest, origin_message_id="telegram:42:3"))
            succeed(store, following)
            assert run(restarted, "42") == "acknowledged"
            assert restarted.status(following.work_id, **auth) == "delivery_acknowledged"
            assert run(restarted, "42") == run(two, "53") == "idle"
            # A stop while the room was busy must still win when it becomes idle.
            stopped_rooms.add("study")
            monkeypatch.setattr(speaker, "_sessions", lambda: iter([{
                "satellite_id": "assist_satellite.study", "device_id": "study", "session_id": "study"}]))
            speaker.run_once()
            assert actions[-1] == ("study", "authorize", None)
            assert len(spoken) == 1
            assert requests == [("42", 1), ("53", 1), ("42", 3)]
        finally:
            server.shutdown()
            thread.join(3)

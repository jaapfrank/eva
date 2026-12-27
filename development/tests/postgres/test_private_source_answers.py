"""Loopback HTTP, actual source adapters and one committed answer per original turn."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Event, Thread
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
from eva.contracts.base import JsonValue

from eva.adapters.connectors.agentmail import AgentMailConfig, AgentMailReadAdapter
from eva.adapters.postgres.conversation_actions import PostgresConversationActions
from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.application.conversation import ConversationActionCall, ConversationTurn, LivingConversation
from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime
from eva.providers.agentmail import AgentMailProviderSettings
from eva.providers.home_assistant import HomeAssistantProviderSettings
from eva.providers.smart_home_fast_actions import SmartHomeFastActions, SMART_HOME_LIVE
from tests.application.test_contact_model import IDENTITY, Model
from tests.application.test_conversation import _Memory
from tests.postgres.test_operational_timeline import timeline_engine as timeline_engine


INBOX = "eva@example.test"
PATHS = {"calendar": "/api/calendars/calendar.shared", "weather": "/api/states",
         "mail": f"/v0/inboxes/{INBOX}/messages"}
QUESTIONS = {"calendar": "Wat staat er als eerste op de gezinsagenda?",
             "weather": "Wat meet het weerstation nu?", "mail": "Wat is het onderwerp van de laatste mail?"}
EXPECTED = {"calendar": "Samen eten", "weather": "11 °C", "mail": "Fiets ophalen"}


def source_data(kind, empty):
    if kind == "mail":
        return {"messages": [] if empty else [{"message_id": "test-001", "thread_id": "thread-001",
            "timestamp": "2026-12-04T15:00:00Z", "from": "local@example.test", "to": [INBOX],
            "subject": "Fiets ophalen", "preview": "Alleen voor de ontvanger", "labels": ["inbox"]}]}
    if kind == "weather":
        return [{"entity_id": "light.unrelated", "state": "on", "attributes": {"friendly_name": "irrelevant"}}] + (
            [] if empty else [{"entity_id": "weather.tuin", "state": "cloudy",
                "attributes": {"temperature": 11, "temperature_unit": "°C"}}])
    return [] if empty else [{"summary": "Samen eten", "start": {"dateTime": "2026-12-04T17:00:00Z"},
        "end": {"dateTime": "2026-12-04T18:00:00Z"}, "description": "irrelevant"}]


@pytest.mark.parametrize("kind", ["calendar", "weather", "mail"])
@pytest.mark.parametrize("mode", ["direct", "delayed", "empty", "unavailable", "disconnect", "revoked"])
def test_source_and_one_committed_answer(timeline_engine, monkeypatch, kind, mode):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    monkeypatch.delenv("EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE", raising=False)
    monkeypatch.setenv("EVA_HOME_ASSISTANT_FAMILY_CALENDAR_ENTITY", "calendar.shared")
    monkeypatch.setenv("EVA_CONVERSATION_TIMEZONE", "Europe/Amsterdam")
    entered, release = Event(), Event()
    requests = []

    class Source(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append((urlsplit(self.path).path, self.headers.get("Authorization") == "Bearer fixture"))
            if mode == "delayed":
                entered.set()
                if not release.wait(5):
                    return
            if mode == "disconnect":
                self.close_connection = True
                return
            status = {"revoked": 401, "unavailable": 503}.get(mode, 200)
            # Even a plausible response body must be ignored on denial.
            data = json.dumps(source_data(kind, mode == "empty")).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    turn = ConversationTurn.private("sources-" + mode, "fixture", "owner", "dashboard:sources",
        "message:" + kind, QUESTIONS[kind], "2026-12-04T16:00:00Z")

    def choose(current, context):
        assert current == turn
        last = context["completed_action"]
        if last is None:
            if kind == "mail":
                return ConversationActionCall("inbox", "list_email_messages", {"limit": 1})
            args: dict[str, JsonValue] = {"operation": "read_family_calendar"} if kind == "calendar" else {
                "operation": "read_status", "domain": "weather"}
            return ConversationActionCall("read", SMART_HOME_LIVE.name, args)
        result = last.output
        assert "irrelevant" not in repr(result)
        if kind == "weather" and result.get("status") == "target_not_found":
            return "Geen resultaat."
        if result.get("status") != "verified":
            assert EXPECTED[kind] not in repr(result)
            return "Ik kon de bron niet controleren."
        if kind == "mail":
            rows = result["inbox"]["messages"]
            return rows[0]["subject"] if rows else "Geen resultaat."
        if kind == "calendar":
            rows = result["events"]
            return rows[0]["summary"] if rows else "Geen resultaat."
        row = result["entities"][0]
        return f'{row["temperature"]:g} {row["temperature_unit"]}'

    with ThreadingHTTPServer(("127.0.0.1", 0), Source) as server:
        endpoint = f"http://127.0.0.1:{server.server_port}"
        home = SmartHomeFastActions(HomeAssistantProviderSettings(endpoint, "fixture", False, (),
            (sha256(b"owner").hexdigest(),), ("light",), api_enabled=True))
        adapter = AgentMailReadAdapter(AgentMailConfig(INBOX, "fixture", endpoint + "/v0"))
        settings = AgentMailProviderSettings(INBOX, "fixture", turn.tenant_id, turn.installation_id, turn.principal_id)
        mail = PostgresExternalConversationTools(timeline_engine, adapter.conversation_read_planner(),
                                                adapter, authorize_turn=settings.authorize_turn)
        actions = PostgresConversationActions(timeline_engine, external_tools=(home, mail))
        model = Model(choose)
        runtime = PostgresHindsightMemoryRuntime(timeline_engine, Mock(),
            LivingConversation(_Memory(), model, IDENTITY, actions), Mock(), actions, background_work_enabled=False)
        journal = runtime._journal(turn)
        thread = Thread(target=server.serve_forever, args=(.03,), daemon=True)
        thread.start()
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                work = pool.submit(runtime._respond_admitted, turn)
                if mode == "delayed":
                    try:
                        assert entered.wait(5) and journal.committed_reply(turn) is None
                    finally:
                        release.set()
                answer = work.result(timeout=10)
            assert journal.committed_reply(turn) == answer
            assert (answer.conversation_id, answer.message_id) == (turn.conversation_id, turn.message_id)
            assert runtime._respond_admitted(turn) == answer
            assert requests == [(PATHS[kind], True)]
            assert len(model.calls) == 2
            assert answer.text == {"empty": "Geen resultaat.", "revoked": "Ik kon de bron niet controleren.",
                                   "disconnect": "Ik kon de bron niet controleren.",
                                   "unavailable": "Ik kon de bron niet controleren."}.get(mode, EXPECTED[kind])
        finally:
            release.set()
            server.shutdown()
            thread.join(2)

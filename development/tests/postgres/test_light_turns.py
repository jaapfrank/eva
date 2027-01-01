"""Ten private text turns through real adapters and a local, synthetic HA device."""

from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from statistics import median
from threading import Thread
from time import perf_counter_ns

import pytest
from pydantic_ai.models.function import DeltaThinkingPart

from eva.adapters.postgres.conversation_actions import PostgresConversationActions
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.operational_timeline import external_timeline_scope
from eva.application.conversation import (
    LivingConversation,
    stream_conversation_text,
    publish_committed_conversation_text,
)
from eva.providers.smart_home_fast_actions import SMART_HOME_LIVE, SmartHomeFastActions
from tests.application.test_contact_model import IDENTITY
from tests.application.test_fast_smart_home_and_stage_show import _private_turn
from tests.application.test_home_effect_recovery import home as home
from tests.postgres.test_scheduled_failure_return import database as database
from tests.support.measure_conversation import EmptyMemory, MeasuredModel, elapsed
from tests.support.scripted_pydantic_conversation import (
    ScriptedCall,
    ScriptedPhase,
    ScriptedPydanticConversation,
)

LIGHT = "light.study"


@pytest.fixture
def device(home, tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("EVA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    state = tmp_path / "lamp"
    state.write_text("off")
    calls = []

    class Lamp(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, data):
            payload = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            calls.append(("GET", self.path, state.read_text()))
            row = {
                "entity_id": LIGHT,
                "state": state.read_text(),
                "attributes": {"friendly_name": "Bureaulamp"},
            }
            if self.path == "/api/states":
                self.respond([row])
            elif self.path == "/api/states/" + LIGHT:
                self.respond(row)
            else:
                self.send_error(404)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(("POST", self.path, body))
            if self.path not in (
                "/api/services/light/turn_on",
                "/api/services/light/turn_off",
            ) or body.get("entity_id") not in (LIGHT, [LIGHT]):
                self.send_error(400)
                return
            state.write_text(self.path.rsplit("_", 1)[1])
            self.respond([])

    with HTTPServer(("127.0.0.1", 0), Lamp) as server:
        endpoint = "http://127.0.0.1:" + str(server.server_port)
        provider = SmartHomeFastActions(replace(home._ha, endpoint_url=endpoint))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield provider, state, calls
        finally:
            server.shutdown()
            thread.join()


class EmptyFirst(ScriptedPydanticConversation):
    first = True

    async def _stream(self, messages, info):
        if self.first:
            self.first = False
            yield {0: DeltaThinkingPart(content="Nog geen antwoord.")}
            return
        async for part in super()._stream(messages, info):
            yield part


@pytest.mark.parametrize("empty_first", [False, True])
def test_verified_light_turns(database, device, tmp_path, empty_first, caplog):
    provider, state, calls = device
    actions = PostgresConversationActions(database, external_tools=(provider,))
    times, phases = [], []
    scenario = EmptyFirst if empty_first else ScriptedPydanticConversation
    for index in range(1 if empty_first else 10):
        desired, label = ("on", "aan") if index % 2 == 0 else ("off", "uit")
        before = state.read_text()
        assert desired != before
        expected = f"De bureaulamp staat {label}."
        turn = replace(
            _private_turn(
                f"Lees eerst de bureaulamp en zet hem dan {label}.",
                conv_id=f"telegram:101:{empty_first}:{index}",
            ),
            conversation_id="telegram:101",
        )
        journal = PostgresConversationJournal(
            database,
            external_timeline_scope(
                turn.tenant_id, turn.installation_id, "missing scope"
            ),
        )
        journal.admit(turn)
        script = scenario(
            (
                ScriptedPhase.deferred(
                    ScriptedCall(
                        f"read_{index}",
                        SMART_HOME_LIVE.name,
                        {
                            "operation": "read_status",
                            "target": LIGHT,
                            "domain": "light",
                        },
                    )
                ),
                ScriptedPhase.deferred(
                    ScriptedCall(
                        f"write_{index}",
                        SMART_HOME_LIVE.name,
                        {
                            "operation": "control_lights",
                            "target": LIGHT,
                            "state": desired,
                        },
                    )
                ),
                ScriptedPhase.text(expected),
            )
        )
        model = MeasuredModel(
            auth_file=tmp_path / "unused",
            model="gpt-6.3-astra",
            model_backend=script.model,
            conversation_tools=(SMART_HOME_LIVE,),
        )
        conversation = LivingConversation(EmptyMemory(), model, IDENTITY, actions)
        calls.clear()
        caplog.clear()
        start = perf_counter_ns()
        delivered = []
        with stream_conversation_text(delivered.append):
            reply = conversation.respond(turn, model_journal=journal)
            journal.commit_reply(turn, reply)
            assert journal.committed_reply(turn) == reply and reply.text == expected
            publish_committed_conversation_text(reply.text)
        times.append(elapsed(start))
        assert "".join(delivered) == expected
        assert state.read_text() == desired
        assert not script.remaining_phases and len(script.captures) == 3
        assert [x[0] for x in calls] == ["GET", "GET", "POST", "GET"]
        assert calls[0][2] == before and calls[-1][2] == desired
        read, write = [args["completed_action"] for args, *_ in model.samples[1:]]
        assert read.output["status"] == write.output["status"] == "verified"
        assert read.output["entities"][0]["state"] == before
        assert write.call.arguments["state"] == desired
        report = model.report()
        assert sum(p["attempts"] for p in report) == 3 + int(empty_first)
        sizes = [p["instruction_tokens"] + p["prompt_tokens"] for p in report]
        assert sizes[1] - sizes[0] < 1500
        phases.append(sizes)
        failures = [
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith("conversation_model_failure ")
        ]
        assert len(failures) == int(empty_first)
        if empty_first:
            from pydantic_ai import exceptions
            chain = json.loads(failures[0].split(" ", 1)[1])["exception_chain"]
            # Recent versions report the specific OutputRetriesExceeded subclass.
            assert chain[0] == "ConversationModelError"
            assert issubclass(getattr(exceptions, chain[1]), exceptions.UnexpectedModelBehavior)
    print(
        "verified turns",
        len(times),
        "median ms",
        median(times),
        "max ms",
        max(times),
        "instructions + prompt",
        phases[0],
        "max growth",
        max(b - a for a, b, _ in phases),
    )

"""Isolated synthetic Codex SSE and Hindsight for the actual Compose Core test."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import traceback
from typing import Any

PORT = 18089
TOKEN = "fixture-compose-model-access"
ACCOUNT = "fixture-compose-account"
QUESTION = "Kun je de geïsoleerde modelproef bevestigen?"
FOLLOWUP = "Welke proefcode gaf je mij zojuist?"


def fixture_answer(model_input: object, instructions: str) -> str:
    """The replacement container can only learn the code from the conversation."""
    if FOLLOWUP in json.dumps(model_input, ensure_ascii=False):
        codes = set(re.findall(r"Mijn proefcode is ([a-f0-9]{16})", instructions))
        if QUESTION in instructions and len(codes) == 1:
            return f"De vorige code was {codes.pop()}."
        return "De vorige uitwisseling ontbreekt."
    return f"Mijn proefcode is {secrets.token_hex(8)}."


class ProviderFixture(BaseHTTPRequestHandler):
    def log_message(self, *_args: Any) -> None:
        pass

    def send_json(self, data: dict[str, Any], status: int = 200) -> None:
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self.send_json({"status": "healthy"})
        elif re.fullmatch(r"/v1/default/banks/[^/]+/mental-models/[^/?]+\?detail=full", self.path):
            self.send_json({"detail": "No synthetic style mirror"}, status=404)
        else:
            self.send_error(404)

    def do_PUT(self) -> None:  # noqa: N802
        if re.fullmatch(r"/v1/default/banks/[^/]+", self.path):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_json({"bank_id": self.path.rsplit("/", 1)[-1]})
        else:
            self.send_error(404)

    def do_PATCH(self) -> None:  # noqa: N802
        if not re.fullmatch(r"/v1/default/banks/[^/]+/config", self.path):
            self.send_error(404)
            return
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        if data.get("updates", {}).get("recall_budget_function") != "fixed":
            self.send_error(400)
            return
        self.send_json({})

    def do_POST(self) -> None:  # noqa: N802
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if re.fullmatch(r"/v1/default/banks/[^/]+/memories/recall", self.path):
            self.send_json({"results": []})
            return
        if self.path != "/responses":
            self.send_error(404)
            return
        if self.headers.get("Authorization") != f"Bearer {TOKEN}" or self.headers.get("OpenAI-Account-ID") != ACCOUNT:
            self.send_error(403)
            return
        request = json.loads(raw)
        if request.get("stream") is not True:
            self.send_error(400)
            return
        answer = fixture_answer(request["input"], request.get("instructions", ""))
        response = {
            "id": "resp_compose_fixture", "object": "response", "created_at": 1764800000,
            "status": "in_progress", "model": request["model"], "output": [],
            "parallel_tool_calls": False,
        }
        message = {
            "id": "msg_compose_fixture", "type": "message", "role": "assistant", "phase": "final_answer",
            "status": "in_progress", "content": [],
        }
        events = [
            {"type": "response.created", "response": dict(response)},
            {"type": "response.output_item.added", "output_index": 0, "item": dict(message)},
            {"type": "response.output_text.delta", "item_id": message["id"], "output_index": 0,
             "content_index": 0, "delta": answer, "logprobs": []},
        ]
        message.update(status="completed", content=[
            {"type": "output_text", "text": answer, "annotations": [], "logprobs": []},
        ])
        response.update(status="completed", output=[message], usage={
            "input_tokens": 17, "output_tokens": 7, "total_tokens": 24,
            "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0},
        })
        events.append({"type": "response.completed", "response": response})
        body = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
        encoded = (body + "data: [DONE]\n\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


def main() -> int:
    if os.environ.get("EVA_COMPOSE_PROVIDER_FIXTURE") != "isolated-ci":
        raise RuntimeError("The provider fixture is enabled only in isolated CI.")
    lease = Path("/run/eva/model-lease/auth.json")
    if json.loads(lease.read_text(encoding="utf-8")).get("access_token") != TOKEN:
        raise RuntimeError("The fixture refuses a non-synthetic lease.")

    # Inject a test endpoint into the existing, real SDK/network adapter, never
    # a production endpoint option or an in-process fake model result.
    from eva.adapters.model import pydantic_conversation
    from eva.bootstrap.compose_appliance import main as appliance_main

    class ComposeFixtureModel(pydantic_conversation.PydanticConversationModel):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(endpoint=f"http://127.0.0.1:{PORT}/responses", **kwargs)

    # Report where the synthetic handler failed, without dumping source or
    # credentials. The normal Core API intentionally returns a generic error.
    from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime

    turn = PostgresHindsightMemoryRuntime.dashboard_turn

    def trace_fixture_turn(self: Any, text: str) -> Any:
        try:
            return turn(self, text)
        except Exception as error:
            chain = []
            problem: BaseException | None = error
            for _ in range(6):
                if problem is None:
                    break
                frames = traceback.extract_tb(problem.__traceback__)
                name = type(problem).__name__
                if frames:
                    location = frames[-1]
                    name += f" at {Path(location.filename).name}:{location.lineno} {location.name}"
                chain.append(name)
                problem = problem.__cause__ or problem.__context__
            print("Fixture Core turn failed: " + " <- ".join(chain), flush=True)
            raise

    PostgresHindsightMemoryRuntime.dashboard_turn = trace_fixture_turn
    pydantic_conversation.PydanticConversationModel = ComposeFixtureModel
    sys.argv = [__file__, "core"]
    with ThreadingHTTPServer(("127.0.0.1", PORT), ProviderFixture) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return appliance_main()


if __name__ == "__main__":
    raise SystemExit(main())

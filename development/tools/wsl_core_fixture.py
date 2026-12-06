"""Loopback-only test services and DB receipt for a disposable GitHub WSL guest."""

from __future__ import annotations

from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sys

from compose_provider_fixture import ProviderFixture, PORT

MODEL = "eva-wsl-fixture"
QUESTION = "Kun je de lokale WSL-modelproef bevestigen?"
ANSWER = "Dit antwoord komt uit de lokale WSL-modelproef."


class WslProviderFixture(ProviderFixture):
    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/v1/models":
            self.send_json({"object": "list", "data": [{"id": MODEL, "object": "model"}]})
        else:
            super().do_GET()

    def do_POST(self) -> None:  # noqa: N802
        if self.path.startswith("/v1/default/banks/"):
            if not self.path.endswith("/memories/recall"):
                self.send_error(404)
                return
            super().do_POST()
            return
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size < 1_000_000:
            self.send_error(400)
            return
        request = json.loads(self.rfile.read(size))
        if request.get("model") != MODEL:
            self.send_error(400)
            return
        base = {"id": "chatcmpl_wsl_fixture", "created": 1764800000, "model": MODEL}
        usage = {"prompt_tokens": 17, "completion_tokens": 7, "total_tokens": 24}
        if request.get("stream") is not True:
            self.send_json({
                **base, "object": "chat.completion", "usage": usage,
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": ANSWER}}],
            })
            return
        base["object"] = "chat.completion.chunk"
        events = [
            {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ANSWER},
                                  "finish_reason": None}]},
            {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {**base, "choices": [], "usage": usage},
        ]
        data = ("".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def verify_receipt(message_id: str) -> None:
    if re.fullmatch(r"[a-zA-Z0-9._:-]{1,160}", message_id) is None:
        raise ValueError("Invalid fixture receipt.")
    import psycopg
    from eva.adapters.postgres.operational_timeline import external_timeline_scope

    root = Path("/var/lib/eva2-local")
    state = json.loads(Path("/var/lib/eva2-appliance/appliance-state.json").read_text())
    scope = external_timeline_scope(state["ids"]["tenant_id"], state["ids"]["installation_id"], "Fixture scope missing.")
    with psycopg.connect((root / "secrets" / "database-dsn").read_text().strip(), connect_timeout=5) as connection:
        connection.execute("SET LOCAL ROLE eva_runtime")
        connection.execute("SELECT set_config('eva.tenant_id', %s, true), set_config('eva.installation_id', %s, true)",
                           (str(scope.tenant_id), str(scope.installation_id)))
        rows = connection.execute(
            "SELECT event_type, payload->'data'->>'text' "
            "FROM eva_core.operational_events "
            "WHERE payload->'data'->>'message_id'=%s AND event_type IN ('INGRESS_COMMITTED','REPLY_COMMITTED') "
            "ORDER BY sequence", (message_id,),
        ).fetchall()
    if rows != [("INGRESS_COMMITTED", QUESTION), ("REPLY_COMMITTED", ANSWER)]:
        raise AssertionError("Native PostgreSQL did not contain the exact scoped ingress and reply.")
    print("Native Core ingress and reply were committed in PostgreSQL under the installed owner scope.")


def main() -> None:
    if os.environ.get("EVA_WSL_CORE_FIXTURE") != "isolated-github-ci" or "microsoft" not in os.uname().release.lower():
        raise RuntimeError("Only a disposable WSL CI guest may run this fixture.")
    if sys.argv[1:] == ["serve"]:
        with ThreadingHTTPServer(("127.0.0.1", PORT), WslProviderFixture) as server:
            server.serve_forever()
    elif len(sys.argv) == 3 and sys.argv[1] == "receipt":
        try:
            verify_receipt(sys.argv[2])
        except Exception as error:
            # Even a driver exception should not expose the synthetic DSN or an identifier.
            raise RuntimeError(f"Native PostgreSQL receipt check failed: {type(error).__name__}.") from None
    else:
        raise ValueError("Expected fixture serve or receipt mode.")


if __name__ == "__main__":
    main()

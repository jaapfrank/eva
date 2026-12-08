"""Measure pagination work through the actual HA connector and durable read tool."""

import asyncio
from copy import deepcopy
import json
from threading import Thread
from types import SimpleNamespace
from typing import Any

from websockets.sync.server import serve

from eva.adapters.connectors import home_assistant_admin as ha


def test_pagination_reuses_verified_projection(monkeypatch):
    state = "off"
    reads = []
    digests = full_copies = 0

    def fake_ha(socket):
        socket.send('{"type":"auth_required"}')
        assert json.loads(socket.recv()) == {"type": "auth", "access_token": "fixture"}
        socket.send('{"type":"auth_ok"}')
        for command_type in ("config/area_registry/list", "config/device_registry/list",
                             "config/entity_registry/list", "get_states"):
            req = json.loads(socket.recv())
            assert req["type"] == command_type
            reads.append(command_type)
            rows = []
            if command_type == "get_states":
                rows = [{"entity_id": f"light.fixture_{i:04d}", "state": state,
                         "attributes": {"friendly_name": f"Fixture {i}", "secret_vendor_blob": "ignored"}}
                        for i in range(600)]
            socket.send(json.dumps({"id": req["id"], "type": "result", "success": True, "result": rows}))

    digest = ha.HomeAssistantAdminAdapter._snapshot_digest

    def counted_digest(inventory):
        nonlocal digests
        digests += 1
        return digest(inventory)

    def counted_copy(value):
        nonlocal full_copies
        if isinstance(value, dict) and isinstance(value.get("entities"), list):
            full_copies += 1
        return deepcopy(value)

    monkeypatch.setattr(ha.HomeAssistantAdminAdapter, "_snapshot_digest", staticmethod(counted_digest))
    monkeypatch.setattr(ha, "deepcopy", counted_copy)

    with serve(fake_ha, "127.0.0.1", 0) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        reader = ha.HomeAssistantAdminAdapter(
            base_url=f"http://127.0.0.1:{server.socket.getsockname()[1]}", token="fixture",
        )
        tool = ha.HomeAssistantHouseholdTool(reader)

        async def page(cursor="", offset=0) -> dict[str, Any]:
            args = dict(section="entities", area_id="", domain="light", offset=offset,
                        snapshot_sha256=cursor, automation_ids=[])
            cmd = SimpleNamespace(tool_name="read_home_assistant_inventory", arguments=args, expected_proof=args)
            run = await tool.execute(cmd)
            assert (await tool.observe(cmd, run)).disposition == "verified"
            projection = run.details["observation"]
            assert isinstance(projection, dict)
            return projection

        try:
            first = asyncio.run(page())
            cursor = first["snapshot_sha256"]
            first["items"][0]["attributes"]["local_change"] = "must not persist"
            first["coverage"]["omitted"].append("local change")
            state = "on"
            second = asyncio.run(page(cursor, 50))
            again = asyncio.run(page(cursor))
            assert "local_change" not in again["items"][0]["attributes"]
            assert "local change" not in second["coverage"]["omitted"]
            assert "secret_vendor_blob" not in str(second)
            assert second["items"][0]["entity_id"] == "light.fixture_0050"
            assert all(row["state"] == "off" for row in second["items"])
            assert len(reads) == 4
            print("Work after initial and two continuation pages:", digests, full_copies)
            assert (digests, full_copies) == (1, 1)
            fresh = asyncio.run(page())
            assert len(reads) == 8 and fresh["snapshot_sha256"] != cursor
            assert fresh["items"][0]["state"] == "on"
        finally:
            server.shutdown()
            worker.join(3)

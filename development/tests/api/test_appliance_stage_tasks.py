"""Shared task views expose status without unbound conversation or tool content."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from eva.adapters.api.dashboard_access import DashboardAccess
from eva.adapters.api.dashboard_work import install_dashboard_work
from tests.api.test_appliance_wizard import _paired_client, _service
from tests.api.test_dashboard_work import FIXTURE_TOKEN, owner_work_headers


def test_stage_and_wall_use_local_tasks_without_worker_backend(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    client = _paired_client(service)
    hub = service._integration_hub()
    visible = hub.start_task_entry(prompt="PrivateFixtureQuestion", channel="PrivateFixtureChannel")
    step_id, _ = hub.begin_task_step(
        tool_name="home_assistant_request", arguments={"path": "PrivateFixtureArgs"}, task_id=visible,
    )
    hub.complete_task_step(step_id, tool_name="home_assistant_request",
                           arguments={"path": "PrivateFixtureArgs"},
                           result={"ok": True, "detail": "PrivateFixtureStep"}, elapsed_ms=1200)
    hub.finish_task_entry(visible, outcome="PrivateFixtureResult")
    active = service._foreground_work.begin()
    hidden = ("work_123456789abc", "tsk_bg_synthetic")
    for item in hidden:
        hub.start_task_entry(prompt="Privé achtergrondtest", channel="synthetic", task_id=item)
        hub.finish_task_entry(item, outcome="Onzichtbare testuitkomst")
    before = hub.task_ledger_file.read_bytes()
    assert b"PrivateFixture" not in before and "Privé achtergrondtest".encode() not in before
    old_polls: list[int] = []

    def legacy_worker_poll():
        old_polls.append(1)
        return [{"task_id": "unscoped-worker-row", "status": "running", "prompt": "Ander publiek"}]

    monkeypatch.setattr(service, "_fetch_delegated_worker_tasks_cached", legacy_worker_poll, raising=False)

    stage = client.get("/internal/v1/appliance/living/state")
    wall = client.get("/internal/v1/appliance/wall-dashboard/snapshot")
    assert stage.status_code == wall.status_code == 200
    assert old_polls == []
    for response, task_key in ((stage, "tasks"), (wall, "live_tasks")):
        tasks = response.json()[task_key]
        assert [x["task_id"] for x in tasks["items"]] == [visible]
        assert tasks["active_count"] == 0
        assert "Onzichtbare testuitkomst" not in response.text
        assert "PrivateFixture" not in response.text
        assert tasks["items"][0]["prompt"] == "Opdracht"
        assert tasks["items"][0]["status"] == "completed"
        assert tasks["items"][0]["steps"] == [{"label": "Stap 1", "state": "done", "ok": True}]

    live = client.post("/internal/v1/appliance/living/proactive/poll", json={"since_ms": 1})
    assert live.status_code == 200 and live.json()["active_work"]["running"]
    assert "PrivateFixture" not in live.text
    service._foreground_work.finish(active)

    answer = service._fastpath._try_fast_system_and_status_turn(
        "laat alle opdrachten zien", "laat alle opdrachten zien", owner_name="Fixture",
    )
    assert answer is not None
    assert "1 afgerond" in answer["reply_text"]
    assert answer["open_spatial_tab"] == "opdrachten"
    assert "PrivateFixture" not in answer["reply_text"]
    assert "Privé achtergrondtest" not in answer["reply_text"]
    assert hub.task_ledger_file.read_bytes() == before

    clear = client.post("/internal/v1/appliance/living/tasks/clear", json={})
    assert clear.status_code == 200
    assert clear.json()["remaining"] == 0
    assert clear.json()["stage"]["tasks"]["items"] == []
    assert {row["task_id"] for row in hub.get_task_ledger()["items"]} == set(hidden)



def test_status_query_excludes_its_own_turn_without_projecting_the_original_text(tmp_path: Path) -> None:
    service = _service(tmp_path)
    hub = service._integration_hub()
    text = "Laat alle opdrachten zien"
    first = hub.start_task_entry(prompt=text, channel="synthetic", task_id="synthetic fixture")
    second = hub.start_task_entry(prompt=text, channel="synthetic")
    items = hub.get_task_ledger(stage_only=True, exclude_task_id=first)["items"]
    assert [row["task_id"] for row in items] == [second]
    projected = next(row for row in hub.get_task_ledger(stage_only=True)["items"] if row["task_id"] != second)
    assert projected["task_id"].startswith("stage_") and "synthetic" not in projected["task_id"]
    assert projected["status"] == "running"
    assert text.encode() not in hub.task_ledger_file.read_bytes()
    out = service._fastpath._try_fast_system_and_status_turn(text, text.lower(), owner_name="Fixture",
                                                             current_task_id=first)
    assert out and "1 opdrachten" in out["reply_text"]


def test_status_write_prunes_private_fields_from_old_records(tmp_path: Path) -> None:
    import json
    import time

    hub = _service(tmp_path)._integration_hub()
    hub.task_ledger_file.parent.mkdir(parents=True, exist_ok=True)
    now = int(time.time() * 1000)
    hub.task_ledger_file.write_text(json.dumps({"tasks": [{
        "task_id": "legacy", "status": "running", "started_epoch_ms": now,
        "prompt": "LegacyPrivatePrompt", "channel": "LegacyPrivateChannel",
        "outcome": "LegacyPrivateOutcome", "current_activity": "LegacyPrivateActivity",
        "steps": [{"state": "running", "step_id": f"stp_{now}_abcdef",
                   "tool": "LegacyPrivateTool", "detail": "LegacyPrivateDetail"}],
    }]}))
    hub.complete_task_step(f"stp_{now}_abcdef", tool_name="NewPrivateTool",
                           arguments={"msg": "NewPrivateArgs"},
                           result={"ok": False, "error": "NewPrivateResult"}, elapsed_ms=18)
    raw = hub.task_ledger_file.read_text()
    assert "LegacyPrivate" not in raw and "NewPrivate" not in raw
    row, = json.loads(raw)["tasks"]
    assert row["task_id"] == "legacy" and row["status"] == "running"
    assert row["steps"] == [{"step_id": f"stp_{now}_abcdef", "state": "failed"}]



def test_scoped_core_owner_work_is_still_available_without_stage_pool() -> None:
    calls: list[tuple[str, str | None]] = []

    class Runtime:
        def dashboard_delegated_work(self, operation: str, work_id: str | None):
            calls.append((operation, work_id))
            return {"status": "ok", "items": [{"title": "Eigen privéopdracht"}]}

    app = FastAPI()
    install_dashboard_work(app, access=DashboardAccess(FIXTURE_TOKEN), runtime=Runtime())
    client = TestClient(app, client=("127.0.0.1", 51000))
    path = "/internal/v1/dashboard/work"
    assert client.get(path).status_code == 401
    auth = owner_work_headers("GET", path)
    assert client.get(path + "?principal_id=ander", headers=auth).status_code == 422
    response = client.get(path, headers=auth)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert response.json()["items"] == [{"title": "Eigen privéopdracht"}]
    assert calls == [("list", None)]


def test_tool_steps_are_not_guessed_from_other_active_tasks(tmp_path: Path, monkeypatch) -> None:
    from eva.operations import appliance_mcp_gateway as gateway

    service = _service(tmp_path)
    hub = service._integration_hub()
    first = hub.start_task_entry(prompt="Synthetic first task")
    second = hub.start_task_entry(prompt="Synthetic second task")
    tool_details = "Synthetic unrelated tool result"
    monkeypatch.setattr(gateway, "_invoke_raw", lambda *_args: {"ok": True, "summary_nl": tool_details})

    assert gateway.dispatch_hub_tool(hub, "discover_tools", {})["summary_nl"] == tool_details
    assert hub.begin_task_step(tool_name="discover_tools", arguments={}, task_id="expired-task") == ("", "")
    scoped_step, accidental = hub.begin_task_step(tool_name="discover_tools", arguments={}, task_id=first)
    assert not accidental
    hub.complete_task_step(scoped_step, tool_name="discover_tools", arguments={}, result={"ok": True}, elapsed_ms=1)

    recent = {row["task_id"]: row for row in hub.get_task_ledger()["items"]}
    assert recent[second]["steps"] == []
    assert [row["step_id"] for row in recent[first]["steps"]] == [scoped_step]
    assert len({key for key in recent if key.startswith("tsk_bg_")}) == 1
    stage = {row["task_id"]: row for row in hub.get_task_ledger(stage_only=True)["items"]}
    assert set(stage) == {first, second}
    assert [row["label"] for row in stage[first]["steps"]] == ["Stap 1"]
    assert stage[second]["steps"] == []


def test_stale_unbound_tool_is_not_reported_as_completed(tmp_path: Path, monkeypatch) -> None:
    from eva.operations.mcp_plugins import task_ledger as ledger

    hub = _service(tmp_path)._integration_hub()
    baseline = ledger.time.time()
    step, standalone = hub.begin_task_step(tool_name="discover_tools", arguments={})
    assert hub.get_task_ledger()["active_count"] == 1
    monkeypatch.setattr(ledger.time, "time", lambda: baseline + 60)
    tasks = hub.get_task_ledger()
    assert tasks["active_count"] == 0
    assert tasks["items"][0]["task_id"] == standalone
    assert tasks["items"][0]["status"] == "failed"
    assert hub.get_task_ledger(stage_only=True)["items"] == []
    hub.complete_task_step(step, auto_task_id=standalone, tool_name="discover_tools", arguments={},
                           result={"ok": True}, elapsed_ms=60_000)
    assert hub.get_task_ledger()["items"][0]["status"] == "completed"
    assert hub.get_task_ledger(stage_only=True)["items"] == []


def test_task_ledger_does_not_lose_concurrent_host_and_worker_writes(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys
    import time

    service = _service(tmp_path)
    hub = service._integration_hub()
    runner = """
from pathlib import Path
import sys
import time
from eva.operations.mcp_plugins import UniversalIntegrationHub

folder = Path(sys.argv[1])
name = sys.argv[2]
hub = UniversalIntegrationHub(folder / "runtime")
load = hub._load_task_ledger_unlocked

def delayed():
    rows = load()
    (folder / f"{name}.read").touch()
    deadline = time.monotonic() + 10
    while not (folder / "release").is_file() and time.monotonic() < deadline:
        time.sleep(0.01)
    return rows

hub._load_task_ledger_unlocked = delayed
(folder / f"{name}.started").touch()
hub.start_task_entry(prompt=f"Synthetic {name}", task_id=name)
"""

    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[3] / "src")

    def ready(name: str) -> None:
        deadline = time.monotonic() + 5
        while not (tmp_path / name).is_file() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert (tmp_path / name).is_file(), name

    with subprocess.Popen([sys.executable, "-c", runner, str(tmp_path), "host"], env=env) as host:
        try:
            ready("host.read")
            with subprocess.Popen([sys.executable, "-c", runner, str(tmp_path), "worker"], env=env) as worker:
                try:
                    ready("worker.started")
                    deadline = time.monotonic() + 0.2
                    while time.monotonic() < deadline and not (tmp_path / "worker.read").is_file():
                        time.sleep(0.01)
                    assert not (tmp_path / "worker.read").is_file()
                finally:
                    (tmp_path / "release").touch()
                assert worker.wait(timeout=10) == 0
            assert host.wait(timeout=10) == 0
        finally:
            (tmp_path / "release").touch()
    assert {row["task_id"] for row in hub.get_task_ledger()["items"]} == {"host", "worker"}


def test_status_turn_and_stream_exclude_only_their_own_task(tmp_path: Path) -> None:
    import json

    text = "Laat alle opdrachten zien"
    for endpoint in ("turn", "turn-stream"):
        service = _service(tmp_path / endpoint)
        client = _paired_client(service)
        hub = service._integration_hub()
        previous = hub.start_task_entry(prompt=text)
        hub.finish_task_entry(previous)
        response = client.post(f"/internal/v1/appliance/living/{endpoint}", json={"text": text})
        assert response.status_code == 200
        if endpoint == "turn":
            result = response.json()
        else:
            result = next(row for line in response.iter_lines()
                          if (row := json.loads(line)).get("type") == "final")
        assert "1 opdrachten: 1 afgerond" in result["reply_text"]
        assert text.encode() not in hub.task_ledger_file.read_bytes()


def test_paired_wall_snapshot_never_reads_owner_only_work(tmp_path: Path, monkeypatch) -> None:
    import io
    import json
    from urllib import request

    service = _service(tmp_path)
    client = _paired_client(service)
    hub = service._integration_hub()
    visible = hub.start_task_entry(prompt="Verified fixture shared progress")
    before = request.urlopen
    private_reads = []

    class PrivateOwnerResponse(io.BytesIO):
        status = 200

    def fake_owner_feed(req, *args, **kwargs):
        if getattr(req, "full_url", None) == "http://127.0.0.1:44711/internal/v1/dashboard/work":
            private_reads.append(req.full_url)
            return PrivateOwnerResponse(json.dumps({
                "contract": "EvaDelegatedWorkOwnerResult/v1",
                "jobs": [{
                    "work_id": "work:synthetic:owner",
                    "state": "call_started",
                    "title": "SyntheticOwnerOnlyTitle",
                }],
            }).encode())
        return before(req, *args, **kwargs)

    monkeypatch.setattr(request, "urlopen", fake_owner_feed)
    for guest in (False, True):
        if guest:
            service.set_guest_mode(enabled=True)
        response = client.get("/internal/v1/appliance/wall-dashboard/snapshot")
        assert response.status_code == 200
        assert "SyntheticOwnerOnlyTitle" not in response.text
        rows = response.json()["live_tasks"]["items"]
        assert [(row["task_id"], row["prompt"]) for row in rows] == [(visible, "Opdracht")]
    assert private_reads == []


def test_stage_and_wall_only_project_displayed_rows_without_losing_active_count(tmp_path: Path) -> None:
    import time
    from unittest.mock import patch

    from eva.operations.mcp_plugins import task_ledger as ledger

    service = _service(tmp_path)
    client = _paired_client(service)
    hub = service._integration_hub()
    now = int(time.time() * 1000)
    ids = [f"tsk_{now}_{i:06x}" for i in range(24)]
    ids[18] = "tsk_bg_hidden"
    ledger.write_private_json(hub.task_ledger_file, {"tasks": [
        {"task_id": task_id, "status": "completed" if i < 18 else "running",
         "started_epoch_ms": now - i, "updated_epoch_ms": now,
         "steps": [{"state": "done"}] * 16, "prompt": "not for the shared screen"}
        for i, task_id in enumerate(ids)
    ]})
    before = hub.task_ledger_file.read_bytes()

    for segment, key, expected_running in (
        ("living/state", "tasks", 0), ("wall-dashboard/snapshot", "live_tasks", 5),
    ):
        with patch.object(ledger, "_stage_status", wraps=ledger._stage_status) as project:
            response = client.get("/internal/v1/appliance/" + segment)
        assert response.status_code == 200 and project.call_count == 18
        tasks = response.json()[key]
        assert tasks["active_count"] == expected_running
        assert [item["task_id"] for item in tasks["items"]] == ids[:18]
        assert all(len(item["steps"]) == 16 for item in tasks["items"])
        assert "not for the shared screen" not in response.text
    assert hub.get_task_ledger()["active_count"] == 6
    assert hub.task_ledger_file.read_bytes() == before


def test_wall_never_caches_private_task_data_across_sessions(tmp_path: Path) -> None:
    import time
    from eva.operations.mcp_plugins.task_ledger import write_private_json

    service = _service(tmp_path)
    client = _paired_client(service)
    hub = service._integration_hub()
    stamp = int(time.time() * 1000)
    # Read a pre-upgrade file without first rewriting its private fields.
    raw = {"prompt": "SyntheticPrivateTitle", "recipient": "SyntheticPrivatePerson",
           "channel": "SyntheticPrivateRoute", "outcome": "SyntheticPrivateResult",
           "current_activity": "SyntheticPrivateAction", "started_epoch_ms": stamp,
           "steps": [{"state": "done", "label": "SyntheticPrivateStep", "detail": "SyntheticPrivateDetail"}]}
    public = f"tsk_{stamp}_111111"
    write_private_json(hub.task_ledger_file, {"tasks": [
        dict(raw, task_id="work_SyntheticPrivateJob", status="running"),
        dict(raw, task_id="tsk_bg_SyntheticPrivateJob", status="running"),
        dict(raw, task_id=public, status="running"),
    ]})
    path = "/internal/v1/appliance/wall-dashboard/snapshot"
    for guest in (False, True, False):
        if guest:
            service.set_guest_mode(enabled=True)
        for route in ("/wand", path):
            response = client.get(route)
            assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
            assert "SyntheticPrivate" not in response.text
        tasks = client.get(path).json()["live_tasks"]
        assert tasks["active_count"] == 1
        row, = tasks["items"]
        assert row["task_id"] == public and row["prompt"] == "Opdracht" and row["outcome"] == ""
        assert row["steps"] == [{"label": "Stap 1", "state": "done", "ok": True}]
        client.cookies.clear()
        for route in ("/wand", path):
            refused = client.get(route)
            assert refused.status_code == 401 and "no-store" in refused.headers["cache-control"]
            assert "SyntheticPrivate" not in refused.text and public not in refused.text
        client.cookies.set("eva_appliance_session", service.exchange_loopback_session(remote_host="127.0.0.1"))
        if guest:
            service.set_guest_mode(enabled=False)
    write_private_json(hub.task_ledger_file, {"tasks": []})
    assert client.get(path).json()["live_tasks"] == {"active_count": 0, "items": []}

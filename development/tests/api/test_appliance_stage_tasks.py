"""The paired Stage and wall never pull private delegated-worker task details."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from eva.adapters.api.dashboard_access import DashboardAccess
from eva.adapters.api.dashboard_work import install_dashboard_work
from tests.api.test_appliance_wizard import _paired_client, _service


def test_stage_and_wall_use_local_tasks_without_worker_backend(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    client = _paired_client(service)
    hub = service._integration_hub()
    visible = hub.start_task_entry(prompt="Zichtbare schermopdracht", channel="Live Gesprek")
    hub.finish_task_entry(visible, outcome="Zichtbaar resultaat")
    hidden = ("work_123456789abc", "tsk_bg_synthetic")
    for item in hidden:
        hub.start_task_entry(prompt="Privé achtergrondtest", channel="synthetic", task_id=item)
        hub.finish_task_entry(item, outcome="Onzichtbare testuitkomst")
    before = hub.task_ledger_file.read_bytes()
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

    answer = service._fastpath._try_fast_system_and_status_turn(
        "laat alle opdrachten zien", "laat alle opdrachten zien", owner_name="Fixture",
    )
    assert answer is not None
    assert "Zichtbare schermopdracht" in answer["reply_text"]
    assert "Privé achtergrondtest" not in answer["reply_text"]
    assert hub.task_ledger_file.read_bytes() == before

    clear = client.post("/internal/v1/appliance/living/tasks/clear", json={})
    assert clear.status_code == 200
    assert clear.json()["remaining"] == 0
    assert clear.json()["stage"]["tasks"]["items"] == []
    assert {row["task_id"] for row in hub.get_task_ledger()["items"]} == set(hidden)


def test_scoped_core_owner_work_is_still_available_without_stage_pool() -> None:
    calls: list[tuple[str, str | None]] = []

    class Runtime:
        def dashboard_delegated_work(self, operation: str, work_id: str | None):
            calls.append((operation, work_id))
            return {"status": "ok", "items": [{"title": "Eigen privéopdracht"}]}

    app = FastAPI()
    token = "x" * 36
    install_dashboard_work(app, access=DashboardAccess(token), runtime=Runtime())
    client = TestClient(app)
    path = "/internal/v1/dashboard/work"
    assert client.get(path).status_code == 401
    auth = {"Authorization": f"Bearer {token}"}
    assert client.get(path + "?principal_id=ander", headers=auth).status_code == 422
    response = client.get(path, headers=auth)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert response.json()["items"] == [{"title": "Eigen privéopdracht"}]
    assert calls == [("list", None)]

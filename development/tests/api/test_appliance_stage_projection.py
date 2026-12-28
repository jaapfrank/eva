"""The installer and paired screen share a bounded public projection."""
from eva.application.task_runtime import engine


def test_provider_allowlist_and_spoken_reply_shortcut() -> None:
    native = engine()
    assert native.STAGE_PROJECTION_VERSION == 1
    settings = {
        "selected_id": "local",
        "connections": {
            "off": {"enabled": False, "check_state": "ready"},
            "invalid": None,
            "local": {"enabled": True, "label": "Fixture", "api_key": "must-stay-private"},
        },
    }
    assert native.stage_providers(settings, False, False) == (False, [{
        "id": "local", "kind": None, "label": "Fixture", "model": None,
        "endpoint": None, "check_state": None, "selected": True,
    }])
    assert native.stage_providers(settings, True, True) == (True, [])
    settings["connections"]["ready"] = {"enabled": True, "check_state": "ready"}
    assert native.stage_providers(settings, False, True) == (True, [])
    ready, connections = native.stage_providers(settings, False, False)
    assert ready and [row["selected"] for row in connections] == [True, False]


def test_welcome_expiry_and_limit_count_only_displayable_rows() -> None:
    rows = [None, {"expires_epoch": "5", "status": "pending", "token": "private"},
            {"status": "completed", "completed_at": "yesterday"}, {}]
    rows.extend({"welcome_id": i, "expires_epoch": 6, "status": "pending"} for i in range(1, 25))
    result = engine().stage_welcomes(rows, 5)
    assert len(result) == 16 and result[-1]["welcome_id"] == "13"
    assert result[0] == {"welcome_id": "", "member_name": "", "role": "gezin",
                         "status": "expired", "created_at": "", "completed_at": None}
    assert result[1]["status"] == "completed" and result[1]["completed_at"] == "yesterday"
    assert result[2]["status"] == result[3]["status"] == "pending"


def test_stage_prioritizes_running_tasks_before_deduplication_and_limit() -> None:
    tasks = [
        {"task_id": "first", "started_epoch_ms": 99, "status": "completed"},
        {"task_id": "first", "started_epoch_ms": "10", "status": "running"},
        {"task_id": "second", "started_epoch_ms": 10, "status": "running"},
        {"task_id": "first", "started_epoch_ms": 9, "status": "running"},
        {"task_id": "", "status": "running"},
    ]
    tasks.extend({"task_id": str(i), "status": "running"} for i in range(18))
    result = engine().stage_tasks(tasks)
    assert result["active_count"] == 20
    assert len(result["items"]) == 18
    assert result["items"][:2] == tasks[1:3]
    assert result["items"][0] is not tasks[1]

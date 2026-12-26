"""Retired unbound transcript paths do not write to the owner journal."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

from fastapi.testclient import TestClient

from eva.adapters.api.app import RuntimeHealth, create_app

TOKEN = "t" * 32
URL = "/internal/v1/dashboard/conversation/remember-voice"


class _VoiceRuntime:
    def health(self) -> RuntimeHealth:
        return RuntimeHealth(ready=True, database="ok", memory_projection="ok", detail="", model_provider="ok")

    def dashboard_retain_voice_utterance(self, *_args: str) -> bool:
        raise AssertionError("A retired route must never call a retention hook")


def test_retired_core_voice_endpoint_cannot_invoke_retention() -> None:
    client = TestClient(create_app(cast(Any, _VoiceRuntime()), dashboard_access_token=TOKEN))
    body = {"text": "Eerste synthetische testzin", "reply": "Tweede synthetische testzin"}
    assert client.post(URL, json=body).status_code == 401
    assert client.post(URL, json=body, headers={"Authorization": "Bearer " + TOKEN}).status_code == 410


def test_new_browsers_send_only_activity_for_legacy_voice_sync() -> None:
    from eva.adapters.api.immersive_stage_html import IMMERSIVE_STAGE_HTML
    from eva.adapters.api.wall_dashboard_html import WALL_DASHBOARD_HTML

    for html, name in ((IMMERSIVE_STAGE_HTML, "noteSpokenTurnActivity"),
                       (WALL_DASHBOARD_HTML, "noteWallSpokenTurnActivity")):
        assert 'src="/internal/v1/appliance/static/eva-voice.js"' in html
        wrapper = html.split(f"function {name}()", 1)[1].split("}", 1)[0]
        assert "window.evaNoteSpokenTurn(" in wrapper
        assert "user_text" not in wrapper and "client_id" not in wrapper and "fetch(" not in wrapper

    shared = Path(__file__).resolve().parents[3] / "src/eva/adapters/api/dashboard_static/eva-voice.js"
    activity = shared.read_text(encoding="utf-8").split("window.evaNoteSpokenTurn = function", 1)[1].split("\n  };", 1)[0]
    assert activity.count("fetch(") == 1
    assert "/internal/v1/appliance/living/memory-sync" in activity
    assert "body: '{}'" in activity
    assert "user_text" not in activity and "client_id" not in activity


def test_sleep_uses_activity_not_legacy_transcripts(tmp_path) -> None:
    from datetime import UTC, datetime

    from eva.operations.sleep_time_consolidation import SleepTimeConsolidator

    coordinator = SleepTimeConsolidator(tmp_path, time_zone="UTC")
    now = datetime(2026, 12, 6, 4, 0, tzinfo=UTC)
    legacy = coordinator.mp_dir / "stage-recent-turns.json"
    content = b'{"turns": [' + b",".join([b'{"occurred_at":"2026-12-06T04:00:00Z"}'] * 41) + b"]}"
    legacy.write_bytes(content)
    assert coordinator._seconds_since_last_turn(now) == 999_999
    (coordinator.mp_dir / "stage-last-active.txt").write_text("2026-12-06T03:59:40Z\n", encoding="utf-8")
    assert coordinator._seconds_since_last_turn(now) == 20
    coordinator._consolidate_tasks(now)
    assert legacy.read_bytes() == content


def test_reality_check_does_not_double_count_postgres_backends(monkeypatch: Any) -> None:
    from tools import check_live_eva_reality as probe

    ps_fake = "\n".join([
        "  PID %CPU    RSS COMMAND",
        " 1001  0.5 1048576 /app/api/.venv/bin/python /app/api/.venv/bin/hindsight-api",
        " 1002  0.1  204800 postgres: postgres eva2 172.18.0.1(47308) idle",
        " 1003  0.1  204800 postgres: postgres eva2 172.18.0.1(47309) idle",
        " 1004  0.1  204800 postgres: postgres eva2 172.18.0.1(47310) idle",
    ])
    docker_fake = "eva2-local-postgres 200MiB / 31.08GiB"

    def _fake_run(cmd: list[str], *, timeout: float = 8.0) -> tuple[int, str, str]:
        if cmd[0] == "ps":
            return 0, ps_fake, ""
        if cmd[0] == "docker":
            return 0, docker_fake, ""
        return 1, "", ""

    monkeypatch.setattr(probe, "_run", _fake_run)
    res = probe.check_resources_idle_budget(max_total_rss_mb=2600)
    assert res["ok"] is True
    # 1024 MB hindsight + 200 MB docker postgres = 1224 MB (NOT +600 MB from 3 idle postgres backends!)
    assert res["metrics"]["total_rss_mb"] == 1224.0
    assert res["metrics"]["process_count"] == 1


def test_sleep_rewrites_old_task_content_without_removing_recent_status(tmp_path) -> None:
    import json
    from datetime import UTC, datetime, timedelta

    from eva.operations.sleep_time_consolidation import SleepTimeConsolidator

    coordinator = SleepTimeConsolidator(tmp_path, time_zone="UTC")
    now = datetime(2026, 12, 6, 4, 0, tzinfo=UTC)
    ledger = coordinator.mp_dir / "task-ledger.json"

    def timestamp(date: datetime) -> int:
        return int(date.timestamp() * 1000)

    ledger.write_text(json.dumps({"tasks": [
        {"task_id": "recent", "status": "completed", "outcome": "PrivateFixture",
         "started_epoch_ms": timestamp(now - timedelta(hours=2)),
         "updated_epoch_ms": timestamp(now - timedelta(hours=1))},
        {"task_id": "old", "status": "failed", "prompt": "OlderPrivateFixture",
         "started_epoch_ms": timestamp(now - timedelta(days=3)),
         "updated_epoch_ms": timestamp(now - timedelta(days=3))},
    ]}))
    assert coordinator._consolidate_tasks(now) == 1
    persisted = ledger.read_text()
    row, = json.loads(persisted)["tasks"]
    assert row["task_id"] == "recent" and row["status"] == "completed"
    assert row["duration_s"] == 3600
    assert "PrivateFixture" not in persisted and "outcome" not in row

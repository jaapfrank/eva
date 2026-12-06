"""Unit tests for owner-only Core work progress projection on `/wand` (#184)."""

from __future__ import annotations

import io
import json
from unittest import mock

from eva.operations.wall_dashboard import merge_owner_core_work_into_live_tasks


class _FakeResponse:
    def __init__(self, payload: dict[str, object], status: int = 200) -> None:
        self.status = status
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        pass


def test_guest_mode_hides_owner_core_work_completely() -> None:
    base = {"items": [{"task_id": "tsk_1", "status": "running", "prompt": "Opdracht"}], "active_count": 1}
    with mock.patch("urllib.request.urlopen") as m_open:
        res = merge_owner_core_work_into_live_tasks(base, guest_mode=True)
    m_open.assert_not_called()
    assert res["items"] == base["items"]


def test_owner_mode_surfaces_live_core_work_titles_and_active_count() -> None:
    base = {"items": [], "active_count": 0}
    fake_payload = {
        "contract": "EvaDelegatedWorkOwnerResult/v1",
        "jobs": [
            {
                "work_id": "work:eva-chat:1",
                "state": "call_started",
                "title": "Vergelijk zonnepanelen-offertes",
                "created_at": "2026-12-06T20:00:00Z",
            },
            {
                "work_id": "work:eva-chat:2",
                "state": "succeeded",
                "title": "Controleer router-firmware",
                "created_at": "2026-12-06T19:30:00Z",
            },
        ],
    }
    with mock.patch("urllib.request.urlopen", return_value=_FakeResponse(fake_payload)):
        res = merge_owner_core_work_into_live_tasks(base, guest_mode=False)
    assert res["active_count"] == 1
    assert len(res["items"]) == 2
    assert res["items"][0]["prompt"] == "Vergelijk zonnepanelen-offertes"
    assert res["items"][0]["status"] == "running"
    assert res["items"][1]["status"] == "completed"

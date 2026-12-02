from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

from tools import check_live_eva_reality as mod


def test_check_live_eva_reality_reports_red_and_exits_nonzero(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    rt = tmp_path / "rt"
    (rt / "work" / "model-providers").mkdir(parents=True)
    (rt / "private").mkdir(parents=True)
    (rt / "private" / "initiative-mandate.json").write_text(
        json.dumps({"capabilities": []}), encoding="utf-8"
    )
    (rt / "runtime.env").write_text("EVA_CONVERSATION_MODEL=gpt-6.2-astra\n", encoding="utf-8")
    out_json = rt / "work" / "model-providers" / "live-reality-check.json"

    with (
        mock.patch.object(mod, "_run", return_value=(1, "", "mock")),
        mock.patch.object(mod, "_tcp_open", return_value=(False, "refused")),
        mock.patch.object(mod, "_http_status", return_value=(0, "down")),
    ):
        rc = mod.main(
            [
                "--repo-root",
                str(repo),
                "--runtime-root",
                str(rt),
                "--json-out",
                str(out_json),
            ]
        )
        assert rc == 1
        assert out_json.is_file()
        data = json.loads(out_json.read_text(encoding="utf-8"))
        assert data["contract"] == mod.CONTRACT
        assert data["all_ok"] is False
        assert data["total_count"] == 6
        assert data["gates"]["proactive_and_tokens"]["ok"] is False

        rc_warn = mod.main(
            [
                "--repo-root",
                str(repo),
                "--runtime-root",
                str(rt),
                "--json-out",
                str(out_json),
                "--warn-only",
            ]
        )
        assert rc_warn == 0

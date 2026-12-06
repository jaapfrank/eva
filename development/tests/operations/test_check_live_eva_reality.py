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


def test_check_rust_edge_active_and_live_consolidation_probe() -> None:
    import io
    from pathlib import Path as _Path

    from eva.operations.sleep_time_consolidation import SleepTimeConsolidator

    def _fake_run(cmd: list[str], *, timeout: float = 8.0) -> tuple[int, str, str]:
        _ = timeout
        if cmd[:3] == ["systemctl", "show", "-p"]:
            return (0, "path=/usr/local/bin/eva-edge-rs", "")
        if cmd[:2] == ["systemctl", "is-active"]:
            return (3, "inactive", "")
        return (0, "", "")

    with (
        mock.patch.object(_Path, "is_file", return_value=True),
        mock.patch("os.access", return_value=True),
        mock.patch.object(mod, "_run", side_effect=_fake_run),
        mock.patch.object(mod, "_http_status", return_value=(200, "ok")),
    ):
        gate = mod.check_rust_edge_active()
        assert gate["ok"] is True
        assert gate["metrics"]["metrics_http"] == 200

    class _FakeResp:
        status = 200

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, _n: int = -1) -> bytes:
            return io.BytesIO(b'{"contract":"EvaEdgeMetrics/v1","rust_edge_active":true}').read()

    with (
        mock.patch("eva.operations.sleep_time_consolidation.Path.is_file", return_value=True),
        mock.patch("os.access", return_value=True),
        mock.patch("eva.operations.native_rust_bridge.get_native_rust_lib", return_value=object()),
        mock.patch("urllib.request.urlopen", side_effect=OSError("down")),
    ):
        assert SleepTimeConsolidator._probe_live_rust_edge_active() is False

    with (
        mock.patch("eva.operations.sleep_time_consolidation.Path.is_file", return_value=True),
        mock.patch("os.access", return_value=True),
        mock.patch("eva.operations.native_rust_bridge.get_native_rust_lib", return_value=object()),
        mock.patch("urllib.request.urlopen", return_value=_FakeResp()),
    ):
        assert SleepTimeConsolidator._probe_live_rust_edge_active() is True


def test_check_proactive_and_tokens_handles_hosts_with_and_without_telegram(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    rt = tmp_path / "rt"
    (rt / "private").mkdir(parents=True)
    (rt / "private" / "initiative-mandate.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "private_contact": {"enabled": True, "channel": "telegram"},
            }
        ),
        encoding="utf-8",
    )

    # Host WITHOUT Telegram configured: setting delivery=true crashes Core at boot
    (rt / "runtime.env").write_text(
        "EVA_DELEGATED_WORK_ENABLED=true\nEVA_DELEGATED_RESULT_DELIVERY_ENABLED=true\n",
        encoding="utf-8",
    )
    with mock.patch.object(mod, "_run", return_value=(0, "0|0|0\n", "")):
        bad_no_tg = mod.check_proactive_and_tokens(repo, rt)
        assert bad_no_tg["ok"] is False
        assert any("Core boot crash" in msg for msg in bad_no_tg["issues"])

        # Host WITHOUT Telegram configured & delivery=false -> healthy
        (rt / "runtime.env").write_text(
            "EVA_DELEGATED_WORK_ENABLED=true\nEVA_DELEGATED_RESULT_DELIVERY_ENABLED=false\n",
            encoding="utf-8",
        )
        ok_no_tg = mod.check_proactive_and_tokens(repo, rt)
        assert ok_no_tg["ok"] is True

        # Host WITH Telegram configured -> delivery=false is flagged, delivery=true passes
        tok_f = rt / "private" / "tg-token"
        bind_f = rt / "private" / "tg-bindings.json"
        tok_f.write_text("123456:ABCDEF\n", encoding="utf-8")
        bind_f.write_text("{}\n", encoding="utf-8")
        (rt / "runtime.env").write_text(
            f"EVA_DELEGATED_WORK_ENABLED=true\n"
            f"EVA_TELEGRAM_BOT_TOKEN_FILE={tok_f}\n"
            f"EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE={bind_f}\n"
            f"EVA_DELEGATED_RESULT_DELIVERY_ENABLED=false\n",
            encoding="utf-8",
        )
        bad_with_tg = mod.check_proactive_and_tokens(repo, rt)
        assert bad_with_tg["ok"] is False

        (rt / "runtime.env").write_text(
            f"EVA_DELEGATED_WORK_ENABLED=true\n"
            f"EVA_TELEGRAM_BOT_TOKEN_FILE={tok_f}\n"
            f"EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE={bind_f}\n"
            f"EVA_DELEGATED_RESULT_DELIVERY_ENABLED=true\n",
            encoding="utf-8",
        )
        ok_with_tg = mod.check_proactive_and_tokens(repo, rt)
        assert ok_with_tg["ok"] is True




def _brain_fixture(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "source"
    runtime = tmp_path / "runtime"
    character = runtime / "work" / "model-providers" / "eva-character-live.json"
    character.parent.mkdir(parents=True)
    character.write_text("{}", encoding="utf-8")
    return repo, runtime


def test_brain_gate_never_reports_zero_from_unavailable_or_unreadable_journal(tmp_path: Path) -> None:
    repo, runtime = _brain_fixture(tmp_path)
    for result in [
        (1, "", "Permission denied; private diagnostic"),
        (0, "", ""),
        (0, json.dumps({"MESSAGE": "ready"}), "insufficient permissions"),
        (0, "not a journal entry", ""),
    ]:
        with mock.patch.object(mod, "_run", return_value=result):
            gate = mod.check_brain_and_persona(repo, runtime)
        assert not gate["ok"]
        assert gate["metrics"]["core_failure_events_15m"] is None
        assert "private diagnostic" not in repr(gate)


def test_brain_gate_counts_structured_core_failures_and_not_mentions(tmp_path: Path) -> None:
    repo, runtime = _brain_fixture(tmp_path)
    harmless = json.dumps({"MESSAGE": "user text contains UnexpectedModelBehavior"})
    failures = [
        json.dumps({"MESSAGE": 'WARNING:eva.adapters.model:conversation_model_failure {"exception_chain":["ToolRetryError"]}'}),
        json.dumps({"MESSAGE": 'ERROR:eva.adapters.api:{"event":"conversation_stream_failure"}'}),
        json.dumps({"MESSAGE": 'ERROR:eva.adapters.api:{"event":"conversation_http_failure"}'}),
    ]
    with mock.patch.object(mod, "_run", return_value=(0, "\n".join([harmless, *failures]), "")) as journal:
        gate = mod.check_brain_and_persona(repo, runtime)
    assert "--output=json" in journal.call_args.args[0]
    assert not gate["ok"]
    assert gate["metrics"]["core_failure_events_15m"] == 3
    assert "ToolRetryError" not in repr(gate)
    with mock.patch.object(mod, "_run", return_value=(0, harmless, "")):
        healthy_gate = mod.check_brain_and_persona(repo, runtime)
    assert healthy_gate["ok"]
    assert healthy_gate["metrics"]["core_failure_events_15m"] == 0


def test_proactive_budget_reports_missing_or_invalid_metering_without_false_green(tmp_path: Path) -> None:
    rt = tmp_path / "rt"
    (rt / "private").mkdir(parents=True)
    (rt / "private" / "initiative-mandate.json").write_text('{"enabled":true}', encoding="utf-8")
    for result in [(1, "", "database down"), (0, "", ""), (0, "-1|0|0", ""), (0, "0|bogus|0", "")]:
        with mock.patch.object(mod, "_run", return_value=result):
            gate = mod.check_proactive_and_tokens(tmp_path, rt)
        assert not gate["ok"]
        assert gate["metrics"]["will_1h_tokens"] is None
        assert "database down" not in repr(gate)


def test_proactive_meter_counts_prepared_expressions_and_accepts_real_zero(tmp_path: Path) -> None:
    rt = tmp_path / "rt"
    (rt / "private").mkdir(parents=True)
    (rt / "private" / "initiative-mandate.json").write_text('{"enabled":true}', encoding="utf-8")
    with mock.patch.object(mod, "_run", return_value=(0, "0|0|0", "")) as run:
        gate = mod.check_proactive_and_tokens(tmp_path, rt)
    assert gate["ok"]
    assert gate["metrics"]["will_1h_tokens"] == 0
    sql = run.call_args.args[0][-1]
    assert "PROACTIVE_EXPRESSION_PREPARED" in sql and "WILL_DECIDED" in sql
    with mock.patch.object(mod, "_run", return_value=(0, "42|30001|0", "")):
        gate = mod.check_proactive_and_tokens(tmp_path, rt)
    assert not gate["ok"]
    assert gate["metrics"]["will_1h_tokens"] == 30001

    assert "IS DISTINCT FROM 'measured'" in sql
    with mock.patch.object(mod, "_run", return_value=(0, "4|20|1", "")):
        gate = mod.check_proactive_and_tokens(tmp_path, rt)
    assert not gate["ok"]
    assert gate["metrics"]["will_1h_tokens"] == 20
    assert gate["metrics"]["will_1h_usage_incomplete"] == 1

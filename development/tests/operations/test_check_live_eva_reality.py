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


@mock.patch.object(mod, "_motion_filter_works", new=lambda _: True)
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


def test_empty_stdout_line_and_binary_encoded_message_do_not_make_the_journal_unknown(tmp_path: Path) -> None:
    repo, runtime = _brain_fixture(tmp_path)
    blank_line = json.dumps({"MESSAGE": None, "_PID": "843"})  # journald encodes an empty line as null
    colored = json.dumps({"MESSAGE": list("INFO: klaar".encode("utf-8"))})  # journald binary-safe encoding
    failure = json.dumps({"MESSAGE": list(b'ERROR:eva.adapters.api:{"event":"conversation_http_failure"}')})
    with mock.patch.object(mod, "_run", return_value=(0, "\n".join([blank_line, colored]), "")):
        gate = mod.check_brain_and_persona(repo, runtime)
    assert gate["ok"] and gate["metrics"]["core_failure_events_15m"] == 0
    with mock.patch.object(mod, "_run", return_value=(0, "\n".join([blank_line, failure]), "")):
        assert mod.check_brain_and_persona(repo, runtime)["metrics"]["core_failure_events_15m"] == 1
    # A missing MESSAGE key or an unsupported type is still unreadable evidence, never a clean zero
    for bad in (json.dumps({"_PID": "1"}), json.dumps({"MESSAGE": 7})):
        with mock.patch.object(mod, "_run", return_value=(0, bad, "")):
            assert mod.check_brain_and_persona(repo, runtime)["metrics"]["core_failure_events_15m"] is None


@mock.patch.object(mod, "_motion_filter_works", new=lambda _: True)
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


@mock.patch.object(mod, "_motion_filter_works", new=lambda _: True)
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


def test_wake_interval_uses_counter_delta_not_process_lifetime() -> None:
    from tools import measure_wake_resources as wake

    def fake_stat() -> str:
        fields = ["S"] + ["0"] * 21
        fields[11:13] = ["17", "9"]
        fields[19], fields[21] = "256", "410"
        return "123 (decoder name) with spaces) " + " ".join(fields)

    assert wake.parse_proc_stat(fake_stat()) == wake.ProcessSample(26, 256, 410)
    instant = [0.0]

    def sleep(seconds: float) -> None:
        instant[0] += seconds

    def sample(pid: int) -> wake.ProcessSample:
        cpu = 10000 + round(instant[0] * (3 if pid == 4 else 6))
        return wake.ProcessSample(cpu, 99, 9000 if instant[0] == 0.5 else 8000)

    with mock.patch.object(wake.os, "sysconf", side_effect=lambda name: {"SC_CLK_TCK": 100, "SC_PAGE_SIZE": 4096}[name]):
        result = wake.measure_interval({"decoder": (4,), "caller": (5,), "browser": ()}, seconds=2,
                                       interval=0.5, sample=sample, now=lambda: instant[0], sleep=sleep)
    assert result["sample_count"] == 5
    assert result["processes"]["decoder"]["cpu_pct_single_core"] == 3
    assert result["processes"]["caller"]["cpu_pct_single_core"] == 6
    assert result["processes"]["decoder"]["peak_sampled_rss_mib"] == 35.2
    assert result["processes"]["browser"] is None
    assert result["decoder_target_met"] is True


def test_wake_interval_does_not_pass_for_restarted_or_missing_decoder() -> None:
    import pytest
    from tools import measure_wake_resources as wake

    instant = [0.0]

    def sleep(seconds: float) -> None:
        instant[0] += seconds

    def restarted(pid: int) -> wake.ProcessSample:
        return wake.ProcessSample(500, pid + (1 if instant[0] else 0), 4000)

    with pytest.raises(ValueError, match="restarted"):
        wake.measure_interval({"decoder": (4,)}, seconds=1, sample=restarted, now=lambda: instant[0], sleep=sleep)
    with pytest.raises(ValueError, match="Supply the decoder"):
        wake.measure_interval({"decoder": (), "caller": (5,)}, seconds=1)
    with pytest.raises(ValueError, match="distinct"):
        wake.measure_interval({"decoder": (5,), "caller": (5,)}, seconds=1)


def test_child_counts_once_even_without_eva_in_its_command(tmp_path, monkeypatch):
    group = tmp_path / "eva2-appliance-wizard.service"
    group.mkdir()
    (group / "cgroup.procs").write_text("10\n11\n")
    monkeypatch.setattr(mod, "Path", lambda _: tmp_path)
    processes = "PID %CPU RSS COMMAND\n10 0.1 204800 python -m eva.wizard\n11 0.0 133120 codex app-server\n12 0.0 900000 codex app-server"
    with mock.patch.object(mod, "_run", side_effect=[(0, processes, ""), (0, "", ""), (0, "", "")]):
        data = mod.check_resources_idle_budget(max_total_rss_mb=300)
    assert data["metrics"]["total_rss_mb"] == 330
    assert data["metrics"]["process_count"] == 2
    assert data["ok"] is False


def test_recovery_probes_are_visible_but_separate_from_the_running_home(monkeypatch, tmp_path):
    from tools import compose_test_resources as resources

    home = "a" * 64
    ci = "b" * 64
    plain = "c" * 64
    project = "eva-compose-ci-1234567-1"
    listing = "\n".join([
        f"{home} eva2-local-hindsight eva2-local hindsight",
        f"{ci} {project}-core-1 {project} core",
        f"{plain} {project}-prepare-run-8686 {project} prepare",
    ])
    monkeypatch.setattr(resources, "Path", lambda _: tmp_path)
    for pid, group in [(1, home), (2, ci), (3, plain), (4, ci)]:
        path = tmp_path / str(pid)
        path.mkdir()
        (path / "cgroup").write_text(
            f"0::/docker/{group}" if pid == 3 else f"0::/system.slice/docker-{group}.scope\n"
        )
    processes = """PID %CPU RSS COMMAND
1 0.1 102400 hindsight-api
2 0.1 307200 python /run/eva/provider-fixture.py
3 0.4 204800 python -m eva.bootstrap.compose_appliance prepare
4 0.0 102400 codex app-server
5 0.1 102400 python -m eva.bootstrap.compose_appliance wizard"""
    stats = "eva2-local-postgres 50MiB / 4GiB\neva2-local-postgres-test 2GiB / 4GiB"
    monkeypatch.setattr(mod, "_local_service_pids", lambda: {"4"})

    def check(code, rows):
        with mock.patch.object(mod, "_run", side_effect=[(0, processes, ""), (code, rows, ""), (0, stats, "")]):
            return mod.check_resources_idle_budget(400)

    outcome = check(0, listing)
    assert outcome["ok"] and "500.0 MB" in outcome["summary"]
    metrics = outcome["metrics"]
    assert metrics["total_rss_mb"] == 350 and metrics["process_count"] == 3
    assert metrics["compose_test_rss_mb"] == 500 and metrics["compose_test_process_count"] == 2
    assert metrics["rss_including_test_processes_mb"] == 850
    for result in (check(1, listing), check(0, ""), check(0, listing.replace(project, "eva-compose-ci-house-1"))):
        assert not result["ok"] and result["metrics"]["total_rss_mb"] == 850


def test_recovery_groups_require_exact_docker_metadata():
    from tools.compose_test_resources import isolated_groups

    project = "eva-compose-ci-123-4"
    row = f"{'d' * 64} {project}-wizard-1 {project} wizard"
    assert len(isolated_groups(row)[0]) == 2
    assert not any(isolated_groups(row[1:]))
    assert not any(isolated_groups(row.replace("wizard-1", "wizard-1-copy")))
    assert not any(isolated_groups(row.replace("wizard", "unknown")))
    assert not any(isolated_groups(row.replace(project, "eva-compose-ci-234-5", 1)))


def test_rehearsal_database_uses_one_usage_value_and_never_its_limit():
    from tools.compose_test_resources import isolated_groups, postgres_usage

    project = "eva-rehearsal-" + "f" * 32
    db = f"{project}-postgres-1"
    groups, databases = isolated_groups(
        f"{'d' * 64} {db} {project} postgres\n"
        f"{'e' * 64} {project}-core-1 {project} core"
    )
    assert len(groups) == 2 and databases == {db}
    rows = f"{db} 1.5GiB / 4GiB\neva2-local-postgres 512KiB / 8GiB\nother 123MiB / 4GiB"
    assert postgres_usage(rows, databases) == (0.5, 1536)


def test_motion_probe_rejects_missing_or_overbroad_filter(tmp_path: Path) -> None:
    assert not mod._motion_filter_works(tmp_path)
    app = tmp_path / "src" / "eva" / "application"
    app.mkdir(parents=True)
    (app.parent / "__init__.py").touch()
    (app / "__init__.py").touch()
    (app / "sensory.py").write_text("def SensoryEvent(*args): return args[-1]\n")
    policy = app / "free_will.py"
    policy.write_text("raise SystemExit(0)\n")
    assert not mod._motion_filter_works(tmp_path)
    for condition, expected in [
        ("True", False),
        ("False", False),
        ("event['device_class'] == 'motion'", False),
        ("event['entity_id'] == 'binary_sensor.motion'", False),
        ("event['entity_id'] == 'binary_sensor.motion' and event['device_class'] == 'motion'", True),
    ]:
        policy.write_text(
            "from types import SimpleNamespace\n"
            "def _bounded_routine_decision(event):\n"
            f"    if {condition}: return SimpleNamespace(disposition='silence', usage=None)\n"
        )
        assert mod._motion_filter_works(tmp_path) is expected

"""Non-sensitive parity checks for the systemd laptop installation."""
import pytest

from tools import check_live_eva_reality as probe


@pytest.mark.parametrize("head,wizard,ok", [("a"*40, "a"*40, True), ("a"*40, "a"*39+"b", False),
                                              ("", "a"*40, False), ("a"*40, "", False)])
def test_running_versions_are_independent_of_sync_stamp(monkeypatch, tmp_path, head, wizard, ok):
    sync = tmp_path / "work/model-providers/last-synced-commit.txt"
    sync.parent.mkdir(parents=True)
    sync.write_text("a"*40)

    def run(cmd):
        if cmd[0] == "git":
            return 0, head, ""
        if cmd[0] == "systemctl":
            return 0, "inactive" if "gateway" in cmd[-1] or "telegram" in cmd[-1] else "active", ""
        return 0, "", ""

    monkeypatch.setattr(probe, "_run", run)
    monkeypatch.setattr(probe, "_source_commit", lambda port: wizard if port == 8765 else "a"*40)
    gate = probe.check_deploy_parity(tmp_path, tmp_path)
    assert gate["ok"] is ok
    assert gate["metrics"]["running_commits"]["wizard"] == wizard


def test_local_stt_counts_towards_total_without_inflating_wake(monkeypatch):
    ps = """PID %CPU RSS ARGS
1 1.0 51200 /usr/local/bin/eva-edge-rs wake-worker --model-dir kws
2 15.0 307200 python -c from faster_whisper import WhisperModel vosk-model-small"""
    monkeypatch.setattr(probe, "_run", lambda cmd: (0, ps if cmd[0] == "ps" else "", ""))
    gate = probe.check_resources_idle_budget(400)
    assert gate["ok"] and gate["metrics"]["wake_rss_mb"] == 50
    assert gate["metrics"]["stt_rss_mb"] == 300 and gate["metrics"]["total_rss_mb"] == 350
    assert not probe.check_resources_idle_budget(325)["ok"]


def test_live_delivery_and_pinned_profiles_are_independent(monkeypatch):
    key = "EVA_DELEGATED_RESULT_DELIVERY_ENABLED"
    disk = {key: "false"}
    active = {key: "true", "EVA_TELEGRAM_BOT_TOKEN_FILE": "/PRIVATE"}
    profile = {"digital_work": {"hash": "PRIVATE"}, "initiative_profile_mismatch": True}
    monkeypatch.setattr(probe, "systemd_profile", lambda role: (profile, active))
    metrics, issues = {}, []
    assert probe._installed_configuration(disk, issues, metrics) is active
    assert metrics["mismatched_profiles"] == ["initiative_worker_profile"]
    assert metrics["initiative_profile_mismatch_roles"] == ["core", "worker"]
    assert metrics["active_route"]["delivery_setting"] == "true"
    assert len(issues) == 2 and "PRIVATE" not in repr((issues, metrics))
    assert probe._route_flags(disk)["delivery_setting"] == "false"
    assert probe._route_flags({})["delivery_setting"] == "unset"


def test_unreadable_profile_is_a_red_gate_without_secret_error(monkeypatch):
    def broken(role):
        raise ValueError("PRIVATE")
    monkeypatch.setattr(probe, "systemd_profile", broken)
    metrics, issues = {}, []
    probe._installed_configuration({}, issues, metrics)
    assert len(issues) == 2 and "PRIVATE" not in repr((issues, metrics))

"""Controlled boot sequences without systemd or a real control plane."""
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest

from eva.operations import appliance_setup as setup


@pytest.mark.parametrize("delay,active,repair,enabled,expected", [
    (36, True, False, True, []),
    (110, True, False, True, ["core", "worker"]),
    (0, True, True, False, ["core"]),
    (0, True, True, True, ["core", "worker"]),
    (4, False, False, False, ["core"]),
])
def test_boot_waits_for_cold_core_and_limits_recovery_to_enabled_services(
    monkeypatch, tmp_path, delay, active, repair, enabled, expected,
):
    now = [0.0]
    commands = []
    def run(args):
        if "restart" in args:
            commands.append(args[-1])
        return SimpleNamespace(stdout="active" if active else "inactive")
    def probe(url):
        assert url == "http://local/readyz"
        return (200, {"ready": True}) if now[0] >= delay else (503, None)

    (tmp_path / "runtime.env").write_text(
        "# EVA_DELEGATED_WORK_ENABLED=true\nEVA_DELEGATED_WORK_ENABLED=" + str(enabled).lower()
    )
    monkeypatch.setattr(setup, "configured_data_dir", lambda: None)
    monkeypatch.setattr(setup, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(setup, "time", SimpleNamespace(monotonic=lambda: now[0],
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds)))
    service = SimpleNamespace(core_base_url="http://local", runtime_root=tmp_path, dry_run_apply=False,
        _run=run, _sync_household_head_settings=Mock(), _http_get_json=Mock(side_effect=probe))
    setup.ApplianceSetupService._boot_self_heal_services(cast(setup.ApplianceSetupService, service), repair)
    assert commands == ["eva2-local-" + name + ".service" for name in expected]
    assert service._http_get_json.call_count == (0 if repair else 1 + (min(delay, 90) // 2 if active else 0))


def test_environment_precedence_keeps_equals_quotes_and_duplicates(tmp_path, monkeypatch):
    from eva.bootstrap.calm_escalation_runtime import _load_runtime_env
    from eva.data_paths import ha_runtime_paths
    env = tmp_path / "runtime.env"
    env.write_text(
        "# Comment\nA='first=value'\nA=second\nB=fromfile\n"
        "EVA_HOME_ASSISTANT_URL=https://local/\nEVA_HOME_ASSISTANT_TOKEN_FILE='path=a'\n"
        "EVA_HOME_ASSISTANT_URL=https://ignored/\n", encoding="utf-8"
    )
    monkeypatch.delenv("A", raising=False)
    monkeypatch.setenv("B", "process")
    assert setup._parse_env_file(env)["A"] == "second"
    service = _load_runtime_env(tmp_path)
    assert (service["A"], service["B"]) == ("first=value", "process")
    assert ha_runtime_paths(tmp_path, "", "") == ("https://local", "path=a")
    assert ha_runtime_paths(tmp_path, "override", "other") == ("override", "other")


def test_camera_respects_symlinks_and_legacy_spacing(tmp_path):
    from eva.data_paths import ha_runtime_paths

    values = tmp_path / "runtime.env"
    values.write_text("EVA_HOME_ASSISTANT_URL = https://local/\n", encoding="utf-8")
    assert ha_runtime_paths(tmp_path, "", "") == ("", "")
    assert ha_runtime_paths(tmp_path, "", "", camera=True) == ("https://local", "")
    saved = values.rename(tmp_path / "settings")
    try:
        values.symlink_to(saved)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert ha_runtime_paths(tmp_path, "", "", camera=True) == ("", "")

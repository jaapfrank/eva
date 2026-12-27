from pathlib import Path

import pytest
import yaml

from eva.operations.appliance_setup import ApplianceSetupService


@pytest.mark.parametrize(("tier", "original"), [("compact", 128), ("standard", 256), ("performance", 512)])
def test_local_cache_only_changes_postgres_and_matches_wizard(tmp_path: Path, tier: str, original: int) -> None:
    service = ApplianceSetupService(
        workspace=tmp_path / "work",
        runtime_root=tmp_path / "runtime",
        repo_root=Path(__file__).resolve().parents[3],
        codex_auth_file=tmp_path / "auth.json",
        dry_run_apply=True,
        http_get_json=lambda _url: (0, None),
    )
    state = {"hardware": {"tier": tier}, "profile": {}}
    flag = service.runtime_root / "postgres-cache-64mb"

    def render(expected: int) -> str:
        tiers = service.status_snapshot()["hardware"]["tiers"]
        assert next(row for row in tiers if row["tier"] == tier)["postgres_shared_buffers_mb"] == expected
        compose = service._compose_yaml(state, "amd64")
        assert yaml.safe_load(compose)["services"]["postgres"]["command"] == [
            "postgres", "-c", f"shared_buffers={expected}MB", "-c", "plan_cache_mode=force_custom_plan",
        ]
        return compose

    baseline = render(original)
    flag.touch(mode=0o600)
    assert render(64) == baseline.replace(f"shared_buffers={original}MB", "shared_buffers=64MB")
    flag.unlink()
    assert render(original) == baseline
    flag.mkdir()
    assert render(original) == baseline
    flag.rmdir()
    target = tmp_path / "other"
    target.touch()
    try:
        flag.symlink_to(target)
    except (NotImplementedError, OSError):
        return  # Some Windows installations do not grant symlink privileges.
    assert render(original) == baseline

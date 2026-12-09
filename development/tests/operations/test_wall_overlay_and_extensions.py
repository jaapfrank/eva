"""Tests for generic `/wand` live-overlay (#324), persistent Eva extensions (#325), and AIDE² PR pipeline (#326)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import pytest

from eva.operations.aide2_pr_proposal import (
    Aide2CorePrProposalEngine,
    normalize_repo_rel_path,
    scan_candidate_for_leaks,
)
from eva.operations.appliance_mcp_gateway import dispatch_hub_tool
from eva.operations.eva_extensions import (
    EvaExtensionManager,
    dispatch_ha_state_change_to_extensions,
)
from eva.operations.mcp_plugins import UniversalIntegrationHub
from eva.operations.wall_overlay import (
    dismiss_wall_overlay,
    get_active_wall_overlay,
    show_wall_overlay,
    validate_camera_entity_id,
)


# ---------------------------------------------------------------------------
# #324 — Generic `/wand` live-overlay & camera-stream slot
# ---------------------------------------------------------------------------


def test_wall_overlay_lifecycle_and_expiry(tmp_path: Path) -> None:
    assert get_active_wall_overlay(tmp_path, now_epoch=1000) is None

    shown = show_wall_overlay(
        tmp_path,
        kind="live_camera",
        title="Voordeur live",
        subtitle="Iemand belt aan",
        camera_entity_id="camera.front_doorbell_high",
        duration_seconds=35,
        source="ext:test",
        now_epoch=1000,
    )
    assert shown["active"] is True
    assert shown["camera_entity_id"] == "camera.front_doorbell_high"
    assert shown["duration_seconds"] == 35

    active = get_active_wall_overlay(tmp_path, now_epoch=1010)
    assert active is not None
    assert active["overlay_id"] == shown["overlay_id"]
    assert active["remaining_seconds"] == 25

    # Expired after duration
    assert get_active_wall_overlay(tmp_path, now_epoch=1035) is None

    # Mismatched overlay_id must NOT dismiss a newer active overlay
    mismatched = dismiss_wall_overlay(tmp_path, overlay_id="ovl_000000000000", now_epoch=1012)
    assert mismatched["dismissed"] is False
    assert get_active_wall_overlay(tmp_path, now_epoch=1012) is not None

    # Exact overlay_id dismisses cleanly
    closed = dismiss_wall_overlay(tmp_path, overlay_id=shown["overlay_id"], now_epoch=1015)
    assert closed["dismissed"] is True
    assert get_active_wall_overlay(tmp_path, now_epoch=1016) is None


@pytest.mark.parametrize(
    "bad_entity",
    [
        "",
        "sensor.temperature",
        "camera.front/../secrets",
        "camera.front?token=abc",
        "camera.FRONT_UPPER",
        "http://127.0.0.1/cam",
    ],
)
def test_wall_overlay_rejects_invalid_camera_entity_id(tmp_path: Path, bad_entity: str) -> None:
    if bad_entity == "camera.FRONT_UPPER":
        # Normalized lowercase is valid
        assert validate_camera_entity_id(bad_entity) == "camera.front_upper"
        return
    with pytest.raises(ValueError):
        validate_camera_entity_id(bad_entity)
    with pytest.raises(ValueError):
        show_wall_overlay(tmp_path, kind="live_camera", camera_entity_id=bad_entity)


def test_wall_overlay_static_js_wired_without_innerhtml() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    wizard_src = (repo_root / "src" / "eva" / "adapters" / "api" / "appliance_wizard.py").read_text(encoding="utf-8")
    wall_src = (repo_root / "src" / "eva" / "adapters" / "api" / "wall_dashboard_html.py").read_text(encoding="utf-8")
    assert '"eva-wall-overlay.js"' in wizard_src
    assert "/internal/v1/appliance/wall-dashboard/overlay/events" in wizard_src
    assert "/internal/v1/appliance/wall-dashboard/camera-stream" in wizard_src
    assert "/internal/v1/appliance/static/eva-wall-overlay.js" in wall_src
    js_path = repo_root / "src" / "eva" / "adapters" / "api" / "dashboard_static" / "eva-wall-overlay.js"
    js_src = js_path.read_text(encoding="utf-8")
    assert "innerHTML" not in js_src
    assert "/internal/v1/appliance/wall-dashboard/camera-stream" in js_src
    assert "/internal/v1/appliance/wall-dashboard/overlay/events" in js_src


def test_beheer_wandscherm_live_camera_overlay_actions(tmp_path: Path) -> None:
    hub = UniversalIntegrationHub(tmp_path)
    bad = dispatch_hub_tool(hub, "beheer_wandscherm", {"actie": "toon_live_camera", "entity_id": "sensor.invalid"})
    assert bad["ok"] is False

    ok = dispatch_hub_tool(
        hub,
        "beheer_wandscherm",
        {"actie": "toon_live_camera", "entity_id": "camera.garden_high", "titel": "Tuin live", "duur_seconden": 25},
    )
    assert ok["ok"] is True
    assert get_active_wall_overlay(tmp_path) is not None

    closed = dispatch_hub_tool(hub, "beheer_wandscherm", {"actie": "sluit_overlay"})
    assert closed["ok"] is True
    assert get_active_wall_overlay(tmp_path) is None


# ---------------------------------------------------------------------------
# #325 — Persistent Eva Extension & Event-Trigger Layer
# ---------------------------------------------------------------------------


def test_persistent_extension_doorbell_live_video_end_to_end(tmp_path: Path) -> None:
    mgr = EvaExtensionManager(tmp_path)

    # Reject overly broad wildcard trigger
    with pytest.raises(ValueError):
        mgr.test_and_activate_extension(
            extension_id="too_broad",
            title="Too broad",
            description="",
            trigger={"kind": "ha_state_changed", "entity_id": "binary_sensor.*", "to_state": "on"},
            actions=[{"type": "dismiss_wall_overlay"}],
        )

    # Create, dry-run verify & activate a doorbell -> live camera overlay extension
    res = mgr.test_and_activate_extension(
        extension_id="doorbell_live_wall",
        title="Deurbel live op wandscherm",
        description="Toon live videobeeld van de deurbel op /wand zodra er wordt aangebeld.",
        trigger={
            "kind": "ha_state_changed",
            "entity_id": "binary_sensor.*doorbell*ding*",
            "to_state": "on",
            "cooldown_seconds": 15,
        },
        actions=[
            {
                "type": "show_wall_overlay",
                "kind": "live_camera",
                "camera_entity_id": "camera.front_doorbell_high",
                "title": "Voordeur (aanbellen)",
                "subtitle": "Live videobeeld — keert automatisch terug",
                "duration_seconds": 40,
                "wake_screensaver": True,
            }
        ],
        sample_entity_id="binary_sensor.g4_doorbell_ding",
    )
    assert res["ok"] is True
    assert res["status"] == "activated"
    assert res["dry_run"]["positive_match"] is True
    assert (tmp_path / "extensions" / "registry.json").is_file()

    # Fresh manager simulates process restart / update-eva.sh survival
    mgr2 = EvaExtensionManager(tmp_path)
    listed = mgr2.list_extensions()
    assert listed["count"] == 1
    assert listed["extensions"][0]["extension_id"] == "doorbell_live_wall"

    # Unrelated entity or non-matching state must NOT fire
    assert mgr2.dispatch_ha_state_change(entity_id="binary_sensor.motion_hall", old_state="off", new_state="on", now_mono=100.0) == []
    assert mgr2.dispatch_ha_state_change(entity_id="binary_sensor.g4_doorbell_ding", old_state="on", new_state="off", now_mono=101.0) == []
    assert get_active_wall_overlay(tmp_path) is None

    # Matching doorbell press fires immediately and activates `/wand` live video overlay!
    fired = mgr2.dispatch_ha_state_change(
        entity_id="binary_sensor.g4_doorbell_ding",
        old_state="off",
        new_state="on",
        attributes={"friendly_name": "Voordeurbel"},
        now_mono=110.0,
    )
    assert len(fired) == 1
    assert fired[0]["results"][0]["ok"] is True
    ov = get_active_wall_overlay(tmp_path)
    assert ov is not None
    assert ov["kind"] == "live_camera"
    assert ov["camera_entity_id"] == "camera.front_doorbell_high"
    assert ov["duration_seconds"] == 40

    # Cooldown suppresses rapid repeat within 15s
    assert mgr2.dispatch_ha_state_change(entity_id="binary_sensor.g4_doorbell_ding", old_state="off", new_state="on", now_mono=115.0) == []

    # Pause suppresses firing even after cooldown
    paused = mgr2.set_enabled("doorbell_live_wall", enabled=False)
    assert paused["ok"] is True
    assert mgr2.dispatch_ha_state_change(entity_id="binary_sensor.g4_doorbell_ding", old_state="off", new_state="on", now_mono=200.0) == []

    # Delete and rollback restores the extension cleanly from backup
    deleted = mgr2.delete_extension("doorbell_live_wall")
    assert deleted["ok"] is True
    assert mgr2.list_extensions()["count"] == 0
    restored = mgr2.rollback_extension("doorbell_live_wall")
    assert restored["ok"] is True
    assert mgr2.list_extensions()["count"] == 1


def test_mcp_beheer_eva_extensies_and_fault_isolation(tmp_path: Path) -> None:
    hub = UniversalIntegrationHub(tmp_path)
    ov = dispatch_hub_tool(hub, "beheer_eva_extensies", {"actie": "overzicht"})
    assert ov["ok"] is True
    assert "available_building_blocks" in ov

    created = dispatch_hub_tool(
        hub,
        "beheer_eva_extensies",
        {
            "actie": "test_en_activeer",
            "extensie_id": "tuin_camera_melding",
            "titel": "Tuincamera live",
            "beschrijving": "Test via MCP",
            "trigger_json": json.dumps({"kind": "ha_state_changed", "entity_id": "event.doorbell_ring", "to_state": ""}),
            "acties_json": json.dumps([{"type": "show_wall_overlay", "kind": "live_camera", "camera_entity_id": "camera.garden_high", "title": "Tuin", "duration_seconds": 20}]),
        },
    )
    assert created["ok"] is True

    live_test = dispatch_hub_tool(hub, "beheer_eva_extensies", {"actie": "test_live_nu", "extensie_id": "tuin_camera_melding"})
    assert live_test["ok"] is True
    assert get_active_wall_overlay(tmp_path) is not None

    # Fault-isolated wrapper never raises even on corrupt registry
    (tmp_path / "extensions" / "registry.json").write_text("{corrupt", encoding="utf-8")
    assert dispatch_ha_state_change_to_extensions(tmp_path, entity_id="event.doorbell_ring", old_state="a", new_state="b") == []


# ---------------------------------------------------------------------------
# #326 — AIDE² Isolated Worktree & Core-PR Pipeline
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "forbidden_path",
    [
        "src/eva/adapters/credentials/runtime_files.py",
        "src/eva/application/conversation.py",
        ".github/workflows/ci.yml",
        "scripts/update-eva.sh",
        "../outside.py",
        "README.md",
    ],
)
def test_aide2_pr_proposal_blocks_protected_paths(forbidden_path: str) -> None:
    with pytest.raises(ValueError):
        normalize_repo_rel_path(forbidden_path)


def test_aide2_pr_proposal_blocks_secrets_and_private_ips() -> None:
    leaks = scan_candidate_for_leaks("src/eva/operations/demo.py", "url = 'https://10.0.20.133/api'\ntok = 'Bearer abcdefghijklmnopqrstuvwxyz1234'")
    assert any("rfc1918_lan_ip" in item for item in leaks)
    assert any("bearer_secret" in item for item in leaks)


def test_aide2_pr_proposal_isolated_worktree_verification(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src" / "eva" / "operations").mkdir(parents=True)
    (repo / "development" / "tests").mkdir(parents=True)
    (repo / "src" / "eva" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "eva" / "operations" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "eva" / "operations" / "sample_mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "development" / "tests" / "test_sample_mod.py").write_text(
        "from eva.operations.sample_mod import VALUE\ndef test_val():\n    assert VALUE == 2\n",
        encoding="utf-8",
    )

    def _git(*args: str) -> None:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
        assert r.returncode == 0, r.stderr

    _git("init")
    _git("config", "user.name", "Test")
    _git("config", "user.email", "test@example.com")
    _git("add", ".")
    _git("commit", "-m", "init")

    runtime_root = tmp_path / "runtime"
    eng = Aide2CorePrProposalEngine(runtime_root=runtime_root, repo_root=repo)

    # Syntax error rejected before worktree
    bad_syn = eng.propose_core_change(
        title="Broken syntax",
        summary_nl="test",
        candidate_files={"src/eva/operations/sample_mod.py": "def broken(:\n"},
        open_pr=False,
    )
    assert bad_syn["ok"] is False
    assert bad_syn["status"] == "syntax_error"

    # Oversized new module (>500 lines) rejected by hygiene check
    big = eng.propose_core_change(
        title="Too big module",
        summary_nl="test",
        candidate_files={"src/eva/operations/giant_mod.py": "\n".join(f"X_{i} = {i}" for i in range(520)) + "\n"},
        open_pr=False,
    )
    assert big["ok"] is False
    assert big["status"] == "module_size_refused"

    # Valid core change passes isolated worktree AST + import + pytest and leaves live repo untouched!
    ok = eng.propose_core_change(
        title="Verhoog sample VALUE naar 2",
        summary_nl="Eerste geïsoleerde worktree-test voor #326.",
        candidate_files={"src/eva/operations/sample_mod.py": "VALUE = 2\n"},
        pytest_target="development/tests/test_sample_mod.py",
        open_pr=False,
    )
    assert ok["ok"] is True
    assert ok["status"] == "verified_local_proposal"
    assert (repo / "src" / "eva" / "operations" / "sample_mod.py").read_text(encoding="utf-8") == "VALUE = 1\n"

    listed = eng.list_proposals()
    assert listed["count"] == 1
    assert listed["proposals"][0]["proposal_id"] == ok["proposal_id"]


def test_review_regressions_extensions_pr_and_doorbell_runtime_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from eva.operations import wall_overlay
    from eva.operations.doorbell_reflex import DoorbellReflexController

    # 1. DoorbellReflexController.runtime_root property works without AttributeError
    mp_dir = tmp_path / "work" / "model-providers"
    mp_dir.mkdir(parents=True)
    ctrl = DoorbellReflexController(ha_url="http://127.0.0.1:8123", ha_token="tok", mp_dir=mp_dir)
    assert ctrl.runtime_root == tmp_path

    # 2. Broad wildcards with ?/* only rejected; to_state="off" & ignore_states=[] work; rapid backups don't collide
    mgr = EvaExtensionManager(tmp_path)
    for bad_pat in ("binary_sensor.*?", "binary_sensor.?*", "binary_sensor.**"):
        with pytest.raises(ValueError):
            mgr.test_and_activate_extension(
                extension_id="bad_glob",
                title="bad",
                description="",
                trigger={"kind": "ha_state_changed", "entity_id": bad_pat, "to_state": "on"},
                actions=[{"type": "dismiss_wall_overlay"}],
            )
    off_ext = mgr.test_and_activate_extension(
        extension_id="close_on_off",
        title="Sluit bij uit",
        description="Test to_state=off",
        trigger={"kind": "ha_state_changed", "entity_id": "binary_sensor.door_sensor", "to_state": "off", "ignore_states": []},
        actions=[{"type": "dismiss_wall_overlay"}],
    )
    assert off_ext["ok"] is True
    assert mgr.has_matching_extension(entity_id="binary_sensor.door_sensor", old_state="on", new_state="off") is True
    assert mgr.set_enabled("close_on_off", enabled=False)["ok"] is True
    assert mgr.delete_extension("close_on_off")["ok"] is True
    backups = sorted((tmp_path / "extensions" / "backups" / "close_on_off").glob("*.json"))
    assert len(backups) >= 2
    assert mgr.rollback_extension("close_on_off")["ok"] is True

    # 3. Non-canonical ./ and // bypasses rejected + MCP search/replace path traversal refused before disk read
    for bypass in (
        "src/eva/./adapters/credentials/runtime_files.py",
        "src/eva//application/conversation.py",
        "src/eva/./operations/appliance_setup.py",
    ):
        with pytest.raises(ValueError):
            normalize_repo_rel_path(bypass)

    hub = UniversalIntegrationHub(tmp_path)
    trav = dispatch_hub_tool(
        hub,
        "aide2_zelfontwikkeling_en_herstel",
        {
            "actie": "stel_kern_pr_voor",
            "doel_pad_of_id": "../../../../etc/passwd",
            "hypothese_of_doel": "traversal test",
            "nieuwe_code_of_json": json.dumps({"pad": "../../../../etc/passwd", "zoek": "root", "vervang": "x"}),
            "test_cases_of_pytest": "",
            "pas_direct_toe": False,
        },
    )
    assert trav["ok"] is False
    assert trav["status"] == "protected_boundary_refused"

    # 4. pytest_target constrained to development/tests/*.py & host env secrets NOT exposed to candidate code
    repo = tmp_path / "repo_sec"
    (repo / "src" / "eva" / "operations").mkdir(parents=True)
    (repo / "development" / "tests").mkdir(parents=True)
    (repo / "src" / "eva" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "eva" / "operations" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "eva" / "operations" / "env_probe.py").write_text("OK = True\n", encoding="utf-8")
    for args in (("init",), ("config", "user.name", "T"), ("config", "user.email", "t@example.com"), ("add", "."), ("commit", "-m", "init")):
        assert subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False).returncode == 0
    monkeypatch.setenv("EVA_SENSITIVE_PROBE_KEY", "super_secret_should_not_leak")
    eng = Aide2CorePrProposalEngine(runtime_root=tmp_path / "rt2", repo_root=repo)
    bad_pt = eng.propose_core_change(
        title="Bad pytest target",
        summary_nl="test",
        candidate_files={"src/eva/operations/env_probe.py": "OK = True\n"},
        pytest_target=".",
        open_pr=False,
    )
    assert bad_pt["ok"] is False
    assert bad_pt["status"] == "invalid_pytest_target"
    env_chk = eng.propose_core_change(
        title="Ensure host env secret hidden",
        summary_nl="test",
        candidate_files={
            "src/eva/operations/env_probe.py": "import os\nassert 'EVA_SENSITIVE_PROBE_KEY' not in os.environ\nOK = True\n"
        },
        open_pr=False,
    )
    assert env_chk["ok"] is True

    # 5. open_ha_camera_mjpeg_stream semaphore restored on HTTP error AND CancelledError (no leak / no double decrement)
    (tmp_path / "secrets").mkdir(parents=True, exist_ok=True)
    tok_f = tmp_path / "secrets" / "home-assistant-token"
    tok_f.write_text("dummy_token", encoding="utf-8")
    monkeypatch.setenv("EVA_HOME_ASSISTANT_URL", "http://127.0.0.1:18123")
    monkeypatch.setenv("EVA_HOME_ASSISTANT_TOKEN_FILE", str(tok_f))

    class _FakeResp:
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code
            self.headers = {"content-type": "multipart/x-mixed-replace; boundary=frame"}

        async def aiter_bytes(self, chunk_size: int = 16384):
            yield b"--frame\r\n"
            raise asyncio.CancelledError()

    class _FakeStreamCM:
        def __init__(self, resp: _FakeResp) -> None:
            self._resp = resp

        async def __aenter__(self) -> _FakeResp:
            return self._resp

        async def __aexit__(self, *args: object) -> None:
            return None

    class _FakeClient:
        def __init__(self, status_code: int) -> None:
            self._code = status_code

        def stream(self, *args: object, **kwargs: object) -> _FakeStreamCM:
            return _FakeStreamCM(_FakeResp(self._code))

        async def aclose(self) -> None:
            return None

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(502))
    assert wall_overlay._ACTIVE_STREAMS == 0
    with pytest.raises(RuntimeError):
        asyncio.run(wall_overlay.open_ha_camera_mjpeg_stream(tmp_path, entity_id="camera.front_doorbell"))
    assert wall_overlay._ACTIVE_STREAMS == 0

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(200))

    async def _run_cancel() -> None:
        _, aiter = await wall_overlay.open_ha_camera_mjpeg_stream(tmp_path, entity_id="camera.front_doorbell")
        assert wall_overlay._ACTIVE_STREAMS == 1
        with pytest.raises(asyncio.CancelledError):
            async for _chunk in aiter:
                pass

    asyncio.run(_run_cancel())
    assert wall_overlay._ACTIVE_STREAMS == 0


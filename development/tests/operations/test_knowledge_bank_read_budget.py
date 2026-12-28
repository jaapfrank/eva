"""Measure the real knowledge-bank read paths on a synthetic local store."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path

from eva.operations.mcp_plugins import UniversalIntegrationHub, household_tools


def test_knowledge_bank_reads_once_with_stable_preview_limits(tmp_path: Path, monkeypatch):
    hub = UniversalIntegrationHub(tmp_path)
    epoch = datetime(2026, 1, 1, tzinfo=UTC)
    rows = {
        f"note_{i:04}": {
            "item_id": f"original_{i:04}", "title": f"Notitie {i}", "category": "huisinfo",
            "content": "gegevens " * 40 + ("unieke formulering" if i == 0 else ""),
            "updated_at": (epoch + timedelta(days=i % 80)).isoformat(),
        }
        for i in range(2500)
    }
    hub.knowledge_bank_file.write_text(json.dumps({"items": rows}), encoding="utf-8")
    calls = []
    actual = household_tools.read_private_json

    def track(path, *args, **kwargs):
        if path == hub.knowledge_bank_file:
            calls.append(path)
        return actual(path, *args, **kwargs)

    monkeypatch.setattr(household_tools, "read_private_json", track)
    expected_ids = sorted(rows, key=lambda key: rows[key]["updated_at"], reverse=True)
    previews = [{
        "item_id": key, "title": rows[key]["title"], "category": "huisinfo",
        "preview": rows[key]["content"][:180], "hindsight_synced": False,
        "updated_at": rows[key]["updated_at"],
    } for key in expected_ids[:64]]

    assert hub.handle_knowledge_bank_tool({"action": "zoeken", "query": " "}) == {
        "ok": True, "resultaten": previews[:8],
    }
    assert calls == [hub.knowledge_bank_file]

    assert hub.handle_knowledge_bank_tool({"action": "overzicht"}) == {
        "ok": True, "aantal": 64, "items": [{
            "item_id": row["item_id"], "titel": row["title"], "categorie": row["category"],
            "voorbeeld": row["preview"], "hindsight_synced": row["hindsight_synced"],
            "updated_at": row["updated_at"],
        } for row in previews],
    }
    assert calls == [hub.knowledge_bank_file] * 2

    found = hub.handle_knowledge_bank_tool({"action": "zoeken", "query": "unieke formulering"})
    assert found["resultaten"] == [{
        "item_id": "original_0000", "titel": "Notitie 0", "categorie": "huisinfo",
        "exacte_inhoud": rows["note_0000"]["content"], "updated_at": rows["note_0000"]["updated_at"],
    }]
    assert calls == [hub.knowledge_bank_file] * 3


def test_hindsight_pooled_http_and_semantic_kb_recall_74(tmp_path: Path, monkeypatch):
    """Verify #74 pooled Hindsight transport, fail-closed URL/redirect checks & semantic KB recall."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    from eva.adapters.projection.hindsight import (
        HindsightMemoryEngine,
        HindsightProjectionConfig,
        HindsightProjectionProtocolError,
        hindsight_http_json_request,
    )

    # 1. Fail-closed URL, port, credentials, control-char, NaN & path validation without network traffic
    for bad_url in (
        "",
        "ftp://127.0.0.1:44672",
        "file:///etc/passwd",
        "http://user:pass@127.0.0.1:44672",
        "http://@127.0.0.1:44672",
        "http://:@127.0.0.1:44672",
        "http://127.0.0.1:44672?q=1",
        "http://127.0.0.1:0",
        "http://127.0.0.1:99999",
        "http://127.0.0.1\t:44672",
        "http://127.0.0.1:44672/../etc",
    ):
        assert hindsight_http_json_request(bad_url, "GET", "/health") == (0, {})
    assert hindsight_http_json_request("http://127.0.0.1:44672", "GET", "/v1/../secret") == (0, {})
    assert hindsight_http_json_request("http://127.0.0.1:44672", "POST", "/health", {"x": float("nan")}) == (0, {})

    # 2. Live loopback HTTP test server verifying keep-alive pooled client, redirect blocking & KB semantic hits
    seen_paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):
            seen_paths.append(self.path)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1/other")
                self.end_headers()
                return
            payload = b'{"status":"healthy"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):
            seen_paths.append(self.path)
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length)
            payload = json.dumps({
                "results": [
                    {"document_id": "kb_local_dup", "text": "duplicaat van lokaal item"},
                    {"document_id": "kb_cv_ketel", "text": "CV-ketel reset: druk 3 seconden op de R-knop."},
                ]
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        assert hindsight_http_json_request(base_url, "GET", "/health") == (200, {"status": "healthy"})
        assert hindsight_http_json_request(base_url, "GET", "/redirect") == (0, {})

        engine = HindsightMemoryEngine(HindsightProjectionConfig(base_url))
        assert engine.health() == {"status": "healthy"}
        try:
            engine._request("GET", "/redirect")
            raise AssertionError("Expected redirect to be rejected")
        except HindsightProjectionProtocolError:
            pass

        monkeypatch.setenv("EVA_HINDSIGHT_URL", base_url)
        hub = UniversalIntegrationHub(tmp_path / "kb74")
        hub.knowledge_bank_file.write_text(
            json.dumps({"items": {"local_dup": {"item_id": "local_dup", "title": "Ketel", "category": "handleiding", "content": "verwarming", "updated_at": "2026-12-08T12:00:00Z"}}}),
            encoding="utf-8",
        )
        res = hub.handle_knowledge_bank_tool({"action": "zoeken", "query": "verwarming herstarten"})
        assert res["ok"] is True
        assert len(res["hindsight_knowledge_hits"]) == 1
        assert "R-knop" in res["hindsight_knowledge_hits"][0]["tekst"]
        assert any(p.endswith("/eva-gezins-kennisbank/memories/recall") for p in seen_paths)

        # Biometric privacy_shield_active must also block Hindsight KB recall even when guest_mode_active is false
        import os

        if os.name != "nt":
            from eva.application.holostage import HoloStageManager

            calls_before_shield = len(seen_paths)
            hs_mgr = HoloStageManager(hub.mp_dir)
            hs_mgr.biometrics.set_manual_privacy_shield(True)
            try:
                res_shield = hub.handle_knowledge_bank_tool({"action": "zoeken", "query": "verwarming herstarten"})
                assert res_shield["hindsight_knowledge_hits"] == []
                assert len(seen_paths) == calls_before_shield
            finally:
                hs_mgr.biometrics.set_manual_privacy_shield(False)

        # Malformed non-list "results" from Hindsight must fail soft without raising (scoped monkeypatch!)
        with monkeypatch.context() as mp:
            mp.setattr(
                hub, "_hindsight_kb_request",
                lambda *_a, **_kw: (200, {"results": "not-a-list"}),
            )
            res_bad = hub.handle_knowledge_bank_tool({"action": "zoeken", "query": "verwarming herstarten"})
            assert res_bad["ok"] is True and res_bad["hindsight_knowledge_hits"] == []

        # Guest mode must NOT query Hindsight knowledge bank (real HTTP client still active)
        calls_before_guest = len(seen_paths)
        priv = (tmp_path / "kb74" / "private")
        priv.mkdir(parents=True, exist_ok=True)
        (priv / "appliance-state.json").write_text(json.dumps({"guest_mode_active": True}), encoding="utf-8")
        res_guest = hub.handle_knowledge_bank_tool({"action": "zoeken", "query": "verwarming herstarten"})
        assert res_guest["hindsight_knowledge_hits"] == []
        assert len(seen_paths) == calls_before_guest
    finally:
        srv.shutdown()
        srv.server_close()


SAVE = {"action": "opslaan", "titel": "Baktijd", "inhoud_of_zoekterm": "Mix, bak 12 minuten en laat rusten.",
        "categorie": "recept"}


def test_default_test_routes_never_open_memory_client(tmp_path, monkeypatch):
    from eva.adapters.projection import hindsight
    def forbidden(*args, **kwargs):
        raise AssertionError("Live HTTP client requested by test fixture")
    monkeypatch.setattr(hindsight, "_get_pooled_hindsight_client", forbidden)
    hub = UniversalIntegrationHub(tmp_path)
    assert hub.handle_knowledge_bank_tool(SAVE)["projection"] == "unconfirmed"
    assert hub.handle_knowledge_bank_tool(dict(action="zoeken", query="Mix"))["aantal_gevonden"] == 1
    assert hub.handle_knowledge_bank_tool(dict(action="verwijder", titel="Baktijd"))["ok"]


def test_duplicate_writers_pending_completion_and_targeted_correction(tmp_path, monkeypatch):
    posts = []
    state = ["pending"]

    def memory(method, path, body=None, **options):
        if method == "POST":
            assert body is not None
            posts.append(body)
            return 202, dict(success=True, items_count=1, operation_id=body["operation_id"], **{"async": True})
        assert path.endswith("/operations/" + posts[-1]["operation_id"])
        return 200, dict(status=state[0], operation_id=posts[-1]["operation_id"])

    monkeypatch.setattr(household_tools.HouseholdToolsMixin, "_hindsight_kb_request", staticmethod(memory))
    hubs = [UniversalIntegrationHub(tmp_path) for _ in range(4)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda hub: hub.handle_knowledge_bank_tool(SAVE), hubs))
    assert len(posts) == 1 and sum(r["unchanged"] for r in results) == 3
    assert all(r["projection"] == "queued" and not r["hindsight_1_3_synced"] for r in results)
    state[0] = "completed"
    change = UniversalIntegrationHub(tmp_path).handle_knowledge_bank_tool
    assert change(SAVE)["projection"] == "completed" and len(posts) == 1
    patch = dict(action="corrigeer", titel="Baktijd", oude_tekst="12", inhoud_of_zoekterm="18")
    for bad in [dict(oude_tekst="e"), dict(oude_tekst="13"), dict(inhoud_of_zoekterm=None)]:
        assert not change({**patch, **bad})["ok"]
    assert change(patch)["projection"] == "queued"
    assert len(posts) == 2 and posts[0]["operation_id"] != posts[1]["operation_id"]
    assert posts[0]["items"][0]["document_id"] == posts[1]["items"][0]["document_id"]
    assert not change(patch)["ok"]
    row = json.loads(hubs[0].knowledge_bank_file.read_bytes())["items"]["baktijd"]
    assert row["content"] == "Mix, bak 18 minuten en laat rusten." and row["category"] == "recept"
    assert not change({**SAVE, "titel": "Baktijd!"})["ok"]
    assert not change(dict(action="verwijder", titel="Baktijd!"))["ok"]


def test_lost_ack_reuses_key_and_failed_projection_can_be_resubmitted(tmp_path, monkeypatch):
    posts = []
    state = ["missing"]
    def transport(method, path, body=None, **options):
        if method == "GET":
            if state[0] == "missing":
                return 404, {}
            return 200, {"status": state[0], "operation_id": posts[-1]}
        assert body is not None
        posts.append(body["operation_id"])
        return 0, {}
    monkeypatch.setattr(household_tools.HouseholdToolsMixin, "_hindsight_kb_request", staticmethod(transport))
    hub = UniversalIntegrationHub(tmp_path)
    assert hub.handle_knowledge_bank_tool(SAVE)["projection"] == "unconfirmed"
    hub.handle_knowledge_bank_tool(SAVE)
    assert posts[0] == posts[1]
    state[0] = "failed"
    hub.handle_knowledge_bank_tool(SAVE)
    assert posts[2] != posts[1]


def test_replayed_expansion_and_obsolete_remote_projection(tmp_path, monkeypatch):
    def stale(method, path, body=None, **options):
        if path.endswith("/recall"):
            return 200, {"results": [{"document_id": "kb_baktijd", "text": "old"},
                                     {"text": "unattributed"}]}
        return 503, {}
    monkeypatch.setattr(household_tools.HouseholdToolsMixin, "_hindsight_kb_request", staticmethod(stale))
    run = UniversalIntegrationHub(tmp_path).handle_knowledge_bank_tool
    run(SAVE)
    run({**SAVE, "titel": "Ander"})
    patch = dict(action="corrigeer", titel="Baktijd", oude_tekst="Mix", inhoud_of_zoekterm="Mix langzaam")
    assert run(patch)["ok"] and run(patch)["unchanged"]
    def remote():
        return run(dict(action="zoeken", query="old"))["hindsight_knowledge_hits"]
    assert [r["tekst"] for r in remote()] == ["Mix langzaam, bak 12 minuten en laat rusten."]
    assert not run(dict(action="verwijder", titel="Baktijd"))["remote_delete_acknowledged"]
    assert remote() == []


def test_destructive_target_must_not_be_truncated(tmp_path):
    run = UniversalIntegrationHub(tmp_path).handle_knowledge_bank_tool
    assert run({**SAVE, "titel": "a" * 120})["ok"]
    assert not run(dict(action="verwijder", titel="a" * 120 + "!"))["ok"]
    assert run(dict(action="overzicht"))["aantal"] == 1

"""Revalidation against the real LAN-gated, paired Wizard Stage file route."""
from hashlib import sha256
from pathlib import Path

from fastapi.testclient import TestClient

from eva.adapters.api import appliance_wizard
from eva.operations.appliance_setup import ApplianceSetupService


ASSET = "/internal/v1/appliance/stage-assets/eva.glb"
ORIGIN = "http://127.0.0.1:8765"


def test_revalidate_paired_stage_model_without_resending_it(tmp_path, monkeypatch):
    service = ApplianceSetupService(
        workspace=tmp_path / "workspace",
        runtime_root=tmp_path / "runtime",
        repo_root=Path(__file__).resolve().parents[3],
        codex_auth_file=tmp_path / "config" / "codex.json",
        dry_run_apply=True,
        http_get_json=lambda _url: (0, None),
    )
    app = appliance_wizard.create_appliance_wizard_app(service)
    local = TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 50000))
    assert local.post("/internal/v1/appliance/pair", json={"code": service.initial_pairing_code()}).status_code == 204

    package_model = appliance_wizard._CORTEX_STATIC_DIR / "eva.glb"
    first = local.get(ASSET)
    assert first.status_code == 200 and first.headers["content-type"] == "model/gltf-binary"
    assert sha256(first.content).digest() == sha256(package_model.read_bytes()).digest()
    assert len(first.content) > 6_000_000
    etag = first.headers["etag"]
    for validator in (etag, f'"another-version", W/{etag}', "*"):
        hit = local.get(ASSET, headers={"If-None-Match": validator})
        assert hit.status_code == 304 and hit.content == b""
        assert hit.headers["etag"] == etag
        assert hit.headers["cache-control"] == first.headers["cache-control"] == "private, max-age=3600"
        assert hit.headers["x-content-type-options"] == "nosniff"

    miss = local.get(ASSET, headers={"If-None-Match": '"different"'})
    assert miss.status_code == 200 and miss.content == first.content
    partial = local.get(ASSET, headers={"Range": "bytes=0-7", "If-None-Match": '"different"'})
    assert partial.status_code == 206 and partial.content == first.content[:8]

    unpaired = TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 50001))
    remote = TestClient(app, base_url=ORIGIN, client=("8.8.8.8", 50002), cookies=local.cookies)
    headers = {"If-None-Match": etag}
    assert unpaired.get(ASSET, headers=headers).status_code == 401
    assert remote.get(ASSET, headers=headers).status_code == 403
    assert local.get(ASSET.replace("eva.glb", "unlisted.glb"), headers=headers).status_code == 404

    monkeypatch.setattr(appliance_wizard, "_CORTEX_STATIC_DIR", tmp_path)
    assert local.get(ASSET, headers=headers).status_code == 404
    (tmp_path / "eva.glb").write_bytes(b"fixture with updated content")
    updated = local.get(ASSET, headers=headers)
    assert updated.status_code == 200 and updated.content == b"fixture with updated content"
    assert updated.headers["etag"] != etag

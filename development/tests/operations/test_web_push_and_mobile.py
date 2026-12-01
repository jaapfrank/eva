"""Tests for Eva Pocket RFC 8291/8292 Web Push, Service Worker, and Capacitor mobile config (#11)."""

from __future__ import annotations

import base64
import json
import secrets
from datetime import datetime
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from fastapi.testclient import TestClient

from eva.adapters.api.appliance_wizard import create_appliance_wizard_app
from eva.adapters.api.immersive_stage_html import IMMERSIVE_STAGE_HTML
from eva.operations.appliance_setup import ApplianceSetupService
from eva.operations.web_push import (
    WebPushManager,
    build_vapid_authorization,
    encrypt_web_push_payload,
    validate_push_endpoint,
)


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_dec(text: str) -> bytes:
    pad = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _make_fake_subscription(endpoint: str = "https://web.push.apple.com/QHSampleToken123") -> dict[str, object]:
    ua_priv = ec.generate_private_key(ec.SECP256R1())
    ua_pub = ua_priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return {
        "endpoint": endpoint,
        "keys": {
            "p256dh": _b64u(ua_pub),
            "auth": _b64u(secrets.token_bytes(16)),
        },
    }


def test_validate_push_endpoint_blocks_lan_and_http() -> None:
    assert validate_push_endpoint("https://web.push.apple.com/abc") == "https://web.push.apple.com/abc"
    assert validate_push_endpoint("https://fcm.googleapis.com/fcm/send/xyz").startswith("https://")
    for bad in (
        "http://fcm.googleapis.com/fcm/send/xyz",
        "https://localhost/push",
        "https://127.0.0.1/push",
        "https://10.0.20.149:8766/push",
        "https://192.168.1.10/push",
        "https://eva.local:8766/push",
    ):
        with pytest.raises(ValueError):
            validate_push_endpoint(bad)


def test_vapid_jwt_and_aes128gcm_encryption_roundtrip(tmp_path: Path) -> None:
    priv = ec.generate_private_key(ec.SECP256R1())
    pub_bytes = priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    pub_b64 = _b64u(pub_bytes)

    auth_hdr = build_vapid_authorization(
        endpoint="https://web.push.apple.com/token123",
        private_key=priv,
        public_key_b64=pub_b64,
        now_epoch=1764600000,
    )
    assert auth_hdr.startswith("vapid t=")
    token_part, key_part = auth_hdr.removeprefix("vapid ").split(", ")
    jwt_token = token_part.removeprefix("t=")
    assert key_part == f"k={pub_b64}"

    h_b64, c_b64, sig_b64 = jwt_token.split(".")
    claims = json.loads(_b64u_dec(c_b64))
    assert claims["aud"] == "https://web.push.apple.com"
    assert claims["exp"] > 1764600000

    # Cryptographically verify ES256 signature with the public key
    raw_sig = _b64u_dec(sig_b64)
    assert len(raw_sig) == 64
    r_val = int.from_bytes(raw_sig[:32], "big")
    s_val = int.from_bytes(raw_sig[32:], "big")
    der_sig = encode_dss_signature(r_val, s_val)
    priv.public_key().verify(der_sig, f"{h_b64}.{c_b64}".encode("ascii"), ec.ECDSA(hashes.SHA256()))

    # Verify RFC 8291 aes128gcm header structure (16 salt + 4 rs + 1 idlen=65 + 65 key + ciphertext)
    sub = _make_fake_subscription()
    keys = sub["keys"]
    assert isinstance(keys, dict)
    encrypted = encrypt_web_push_payload(b'{"title":"Eva","body":"Hoi"}', keys["p256dh"], keys["auth"])
    assert len(encrypted) > 86 + 16
    assert encrypted[20] == 65
    assert encrypted[21] == 0x04

    # Test manager subscribe, delivery, and 410 Gone automatic pruning
    sent_calls: list[tuple[str, dict[str, str], bytes]] = []

    def _fake_sender(endpoint: str, headers: dict[str, str], body: bytes, _timeout: float) -> tuple[int, bytes]:
        sent_calls.append((endpoint, headers, body))
        if "gone" in endpoint:
            return 410, b"Gone"
        return 201, b""

    mgr = WebPushManager(
        workspace_dir=tmp_path / "ws",
        secrets_dir=tmp_path / "secrets",
        http_sender=_fake_sender,
    )
    mgr.subscribe({"subscription": _make_fake_subscription("https://fcm.googleapis.com/fcm/send/ok1"), "label": "Android"})
    mgr.subscribe({"subscription": _make_fake_subscription("https://web.push.apple.com/gone2"), "label": "Old iPhone"})
    res = mgr.send_notification(title="Eva", body="Boodschappen bijgewerkt")
    assert res["ok"] is True
    assert res["sent"] == 1
    assert res["pruned"] == 1
    assert len(sent_calls) == 2
    assert sent_calls[0][1]["Content-Encoding"] == "aes128gcm"
    assert sent_calls[0][1]["Authorization"].startswith("vapid t=")
    assert mgr.public_status()["subscription_count"] == 1


def test_web_push_api_routes_and_quiet_hours_suppression(tmp_path: Path) -> None:
    service = ApplianceSetupService(
        workspace=tmp_path / "workspace",
        runtime_root=tmp_path / "runtime",
        repo_root=tmp_path / "repo",
        codex_auth_file=tmp_path / "codex" / "auth.json",
        dry_run_apply=True,
    )
    app = create_appliance_wizard_app(service)
    client = TestClient(
        app,
        headers={"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"},
        client=("127.0.0.1", 51020),
    )

    # Service worker, icon and manifest are reachable over LAN
    sw_res = client.get("/sw.js")
    assert sw_res.status_code == 200
    assert sw_res.headers.get("service-worker-allowed") == "/"
    assert "showNotification" in sw_res.text

    icon_res = client.get("/internal/v1/appliance/pocket-icon.svg")
    assert icon_res.status_code == 200
    assert "<svg" in icon_res.text

    man_res = client.get("/internal/v1/appliance/pocket-manifest.json")
    assert man_res.status_code == 200
    assert man_res.json()["icons"][0]["src"] == "/internal/v1/appliance/pocket-icon.svg"

    # Pair session and exercise Web Push endpoints
    assert client.post("/internal/v1/appliance/pair-local", json={}).status_code == 204
    st_res = client.get("/internal/v1/appliance/push/status")
    assert st_res.status_code == 200
    assert len(st_res.json()["vapid_public_key"]) > 60

    sub = _make_fake_subscription()
    sub_res = client.post(
        "/internal/v1/appliance/push/subscribe",
        json={"subscription": sub, "label": "iPhone Test"},
    )
    assert sub_res.status_code == 200
    assert sub_res.json()["subscription_count"] == 1

    test_res = client.post("/internal/v1/appliance/push/test", json={})
    assert test_res.status_code == 200
    assert test_res.json()["sent"] == 1

    # Proactive web push respects quiet hours (22:30-07:30)
    quiet = service.deliver_proactive_web_push("Nachtbericht", now_local=datetime(2026, 12, 1, 23, 15))
    assert quiet["sent"] == 0 and quiet["reason"] == "quiet_hours"

    daytime = service.deliver_proactive_web_push("Dagbericht", now_local=datetime(2026, 12, 1, 14, 0))
    assert daytime["sent"] == 1

    unsub = client.post("/internal/v1/appliance/push/unsubscribe", json={"endpoint": sub["endpoint"]})
    assert unsub.status_code == 200
    assert unsub.json()["subscription_count"] == 0

    assert 'id="btn-hud-web-push"' in IMMERSIVE_STAGE_HTML
    assert "serviceWorker.register('/sw.js'" in IMMERSIVE_STAGE_HTML


def test_capacitor_mobile_project_has_valid_config_and_no_private_ips() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    mobile_dir = repo_root / "deploy" / "eva-pocket-mobile"
    if not mobile_dir.is_dir():
        pytest.skip("Capacitor mobile directory not present in isolated test copy")

    cap_cfg = json.loads((mobile_dir / "capacitor.config.json").read_text(encoding="utf-8"))
    assert cap_cfg["appId"] == "nl.jaapfrank.eva.pocket"
    assert cap_cfg["appName"] == "Eva Pocket"
    assert cap_cfg["webDir"] == "www"

    pkg = json.loads((mobile_dir / "package.json").read_text(encoding="utf-8"))
    assert "@capacitor/android" in pkg["dependencies"]
    assert "@capacitor/ios" in pkg["dependencies"]

    for rel in ("www/index.html", "www/app.js", "scripts/configure-native.mjs"):
        content = (mobile_dir / rel).read_text(encoding="utf-8")
        assert "10.0.20." not in content
        assert "ts.net/" not in content

    wf = (repo_root / ".github" / "workflows" / "build-eva-pocket-mobile.yml").read_text(encoding="utf-8")
    assert "eva-pocket-android.apk" in wf
    assert "eva-pocket-ios-unsigned.ipa" in wf
    assert "CODE_SIGNING_ALLOWED=NO" in wf

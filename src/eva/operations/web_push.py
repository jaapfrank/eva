"""RFC 8291 (aes128gcm) & RFC 8292 (VAPID ES256) Web Push delivery for Eva Pocket (iOS 16.4+ & Android)."""

from __future__ import annotations

import base64
import ipaddress
import json
import secrets
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from eva.operations.installer_identity_storage import atomic_write_private

HttpPushSender = Callable[[str, dict[str, str], bytes, float], tuple[int, bytes]]

_MAX_SUBSCRIPTIONS = 24
_DEFAULT_VAPID_SUBJECT = "mailto:eva-pocket@eva.local"


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    clean = (text or "").strip()
    pad = "=" * ((4 - len(clean) % 4) % 4)
    return base64.urlsafe_b64decode(clean + pad)


def validate_push_endpoint(endpoint: str) -> str:
    """Validate that a Web Push subscription endpoint is a public HTTPS URL (prevents LAN SSRF)."""
    clean = (endpoint or "").strip()
    if not clean or len(clean) > 2048:
        raise ValueError("Ongeldige push-endpoint URL.")
    parsed = urllib.parse.urlsplit(clean)
    if parsed.scheme.lower() != "https":
        raise ValueError("Push-endpoint moet HTTPS gebruiken.")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        raise ValueError("Lokale of privé push-endpoints zijn niet toegestaan.")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ValueError("Privé IP-adressen zijn niet toegestaan als push-endpoint.")
    except ValueError as exc:
        if "niet toegestaan" in str(exc):
            raise
    return clean


def encrypt_web_push_payload(payload: bytes, p256dh_b64: str, auth_b64: str) -> bytes:
    """Encrypt a Web Push payload according to RFC 8291 (`aes128gcm` content coding)."""
    ua_pub_bytes = _b64u_decode(p256dh_b64)
    auth_secret = _b64u_decode(auth_b64)
    if len(ua_pub_bytes) != 65 or ua_pub_bytes[0] != 0x04:
        raise ValueError("Ongeldige p256dh-sleutel in Web Push-abonnement.")
    if len(auth_secret) < 16:
        raise ValueError("Ongeldige auth-sleutel in Web Push-abonnement.")

    ua_public_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub_bytes)
    as_private_key = ec.generate_private_key(ec.SECP256R1())
    as_pub_bytes = as_private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    ecdh_secret = as_private_key.exchange(ec.ECDH(), ua_public_key)

    key_info = b"WebPush: info\x00" + ua_pub_bytes + as_pub_bytes
    ikm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_secret,
        info=key_info,
    ).derive(ecdh_secret)

    salt = secrets.token_bytes(16)
    cek = HKDF(
        algorithm=hashes.SHA256(),
        length=16,
        salt=salt,
        info=b"Content-Encoding: aes128gcm\x00",
    ).derive(ikm)
    nonce = HKDF(
        algorithm=hashes.SHA256(),
        length=12,
        salt=salt,
        info=b"Content-Encoding: nonce\x00",
    ).derive(ikm)

    # RFC 8188 single-record padding delimiter (0x02 marks final record)
    plaintext = payload + b"\x02"
    ciphertext = AESGCM(cek).encrypt(nonce, plaintext, None)

    record_size = 4096
    header = salt + struct.pack("!IB", record_size, len(as_pub_bytes)) + as_pub_bytes
    return header + ciphertext


def build_vapid_authorization(
    *,
    endpoint: str,
    private_key: ec.EllipticCurvePrivateKey,
    public_key_b64: str,
    subject: str = _DEFAULT_VAPID_SUBJECT,
    now_epoch: int | None = None,
    ttl_seconds: int = 12 * 3600,
) -> str:
    """Build an RFC 8292 `vapid t=<jwt>, k=<pub>` Authorization header signed with ES256."""
    parsed = urllib.parse.urlsplit(endpoint)
    aud = f"{parsed.scheme}://{parsed.netloc}"
    iat = int(now_epoch if now_epoch is not None else time.time())
    exp = iat + max(300, min(ttl_seconds, 24 * 3600))

    header_b64 = _b64u_encode(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode("utf-8"))
    claims_b64 = _b64u_encode(
        json.dumps({"aud": aud, "exp": exp, "sub": subject}, separators=(",", ":")).encode("utf-8")
    )
    signing_input = f"{header_b64}.{claims_b64}".encode("ascii")
    der_sig = private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r_val, s_val = decode_dss_signature(der_sig)
    raw_sig = r_val.to_bytes(32, "big") + s_val.to_bytes(32, "big")
    jwt_token = f"{header_b64}.{claims_b64}.{_b64u_encode(raw_sig)}"
    return f"vapid t={jwt_token}, k={public_key_b64}"


def _default_http_push_sender(
    endpoint: str,
    headers: dict[str, str],
    body: bytes,
    timeout_s: float,
) -> tuple[int, bytes]:
    req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310
            return int(resp.status), resp.read(2048)
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read(1024)
        except Exception:
            err_body = b""
        return int(exc.code), err_body


class WebPushManager:
    """Household-scoped VAPID keypair + Web Push subscription store and delivery service."""

    def __init__(
        self,
        *,
        workspace_dir: Path,
        secrets_dir: Path,
        dry_run: bool = False,
        http_sender: HttpPushSender | None = None,
    ) -> None:
        self._workspace_dir = Path(workspace_dir)
        self._secrets_dir = Path(secrets_dir)
        self._dry_run = dry_run
        self._http_sender = http_sender or _default_http_push_sender
        self._lock = threading.Lock()

    def _vapid_path(self) -> Path:
        return self._secrets_dir / "web-push-vapid.json"

    def _subscriptions_path(self) -> Path:
        return self._workspace_dir / "web-push-subscriptions.private.json"

    def _load_or_create_vapid_locked(self) -> tuple[ec.EllipticCurvePrivateKey, str]:
        vpath = self._vapid_path()
        if vpath.is_file() and not vpath.is_symlink():
            try:
                raw = json.loads(vpath.read_text(encoding="utf-8"))
                pem = str(raw.get("private_key_pem") or "").encode("utf-8")
                pub_b64 = str(raw.get("public_key_b64") or "").strip()
                loaded = serialization.load_pem_private_key(pem, password=None)
                if isinstance(loaded, ec.EllipticCurvePrivateKey) and pub_b64:
                    return loaded, pub_b64
            except Exception:
                pass

        priv = ec.generate_private_key(ec.SECP256R1())
        pub_bytes = priv.public_key().public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint,
        )
        pub_b64 = _b64u_encode(pub_bytes)
        priv_pem = priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("utf-8")
        self._secrets_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_private(
            vpath,
            (
                json.dumps(
                    {
                        "contract": "EvaWebPushVapid/v1",
                        "public_key_b64": pub_b64,
                        "private_key_pem": priv_pem,
                        "created_at": int(time.time()),
                    },
                    indent=2,
                )
                + "\n"
            ).encode("utf-8"),
        )
        return priv, pub_b64

    def _load_subscriptions_locked(self) -> list[dict[str, Any]]:
        spath = self._subscriptions_path()
        if not spath.is_file() or spath.is_symlink():
            return []
        try:
            parsed = json.loads(spath.read_text(encoding="utf-8"))
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, dict) and item.get("endpoint")]
        except Exception:
            pass
        return []

    def _save_subscriptions_locked(self, items: list[dict[str, Any]]) -> None:
        self._workspace_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_private(
            self._subscriptions_path(),
            (json.dumps(items[-_MAX_SUBSCRIPTIONS:], ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )

    def public_status(self) -> dict[str, Any]:
        with self._lock:
            _, pub_b64 = self._load_or_create_vapid_locked()
            subs = self._load_subscriptions_locked()
        devices = [
            {
                "id": str(item.get("id") or ""),
                "label": str(item.get("label") or "Mobiel apparaat"),
                "host": urllib.parse.urlsplit(str(item.get("endpoint") or "")).hostname or "",
                "updated_at": int(item.get("updated_at") or 0),
            }
            for item in subs
        ]
        return {
            "ok": True,
            "enabled": True,
            "vapid_public_key": pub_b64,
            "subscription_count": len(devices),
            "devices": devices,
        }

    def subscribe(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        sub_obj = payload.get("subscription") if isinstance(payload.get("subscription"), Mapping) else payload
        if not isinstance(sub_obj, Mapping):
            raise ValueError("Web Push-abonnement ontbreekt.")
        endpoint = validate_push_endpoint(str(sub_obj.get("endpoint") or ""))
        keys = sub_obj.get("keys")
        if not isinstance(keys, Mapping):
            raise ValueError("Web Push-sleutels (p256dh/auth) ontbreken.")
        p256dh = str(keys.get("p256dh") or "").strip()
        auth = str(keys.get("auth") or "").strip()
        # Validate keys by test-decoding them up front
        if len(_b64u_decode(p256dh)) != 65 or len(_b64u_decode(auth)) < 16:
            raise ValueError("Ongeldige Web Push-sleutellengte.")
        label = str(payload.get("label") or "Eva Pocket").strip()[:60] or "Eva Pocket"
        now_ts = int(time.time())
        with self._lock:
            _, pub_b64 = self._load_or_create_vapid_locked()
            subs = self._load_subscriptions_locked()
            existing = next((s for s in subs if s.get("endpoint") == endpoint), None)
            if existing is not None:
                existing["p256dh"] = p256dh
                existing["auth"] = auth
                existing["label"] = label
                existing["updated_at"] = now_ts
                sub_id = str(existing.get("id") or "")
            else:
                sub_id = "push_" + secrets.token_hex(4)
                subs.append(
                    {
                        "id": sub_id,
                        "endpoint": endpoint,
                        "p256dh": p256dh,
                        "auth": auth,
                        "label": label,
                        "created_at": now_ts,
                        "updated_at": now_ts,
                    }
                )
            self._save_subscriptions_locked(subs)
            count = len(subs)
        return {
            "ok": True,
            "id": sub_id,
            "subscription_count": count,
            "vapid_public_key": pub_b64,
        }

    def unsubscribe(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        endpoint = str(payload.get("endpoint") or "").strip()
        sub_id = str(payload.get("id") or "").strip()
        with self._lock:
            subs = self._load_subscriptions_locked()
            kept = [
                s
                for s in subs
                if not ((endpoint and s.get("endpoint") == endpoint) or (sub_id and s.get("id") == sub_id))
            ]
            removed = len(subs) - len(kept)
            if removed > 0:
                self._save_subscriptions_locked(kept)
        return {"ok": True, "removed": removed, "subscription_count": len(kept)}

    def send_notification(
        self,
        *,
        title: str,
        body: str,
        url: str = "/?pocket=1",
        tag: str = "eva-pocket",
    ) -> dict[str, Any]:
        clean_title = (title or "Eva").strip()[:120] or "Eva"
        clean_body = (body or "").strip()[:480]
        if not clean_body:
            return {"ok": True, "sent": 0, "failed": 0, "pruned": 0}
        clean_url = url if url.startswith("/") and not url.startswith("//") else "/?pocket=1"

        with self._lock:
            priv, pub_b64 = self._load_or_create_vapid_locked()
            subs = list(self._load_subscriptions_locked())

        if not subs:
            return {"ok": True, "sent": 0, "failed": 0, "pruned": 0, "reason": "no_subscriptions"}

        msg_bytes = json.dumps(
            {"title": clean_title, "body": clean_body, "url": clean_url, "tag": tag},
            ensure_ascii=False,
        ).encode("utf-8")

        sent = 0
        failed = 0
        gone_endpoints: set[str] = set()

        for sub in subs:
            endpoint = str(sub.get("endpoint") or "")
            p256dh = str(sub.get("p256dh") or "")
            auth = str(sub.get("auth") or "")
            try:
                validate_push_endpoint(endpoint)
                encrypted = encrypt_web_push_payload(msg_bytes, p256dh, auth)
                auth_header = build_vapid_authorization(
                    endpoint=endpoint,
                    private_key=priv,
                    public_key_b64=pub_b64,
                )
            except Exception:
                failed += 1
                continue

            if self._dry_run and self._http_sender is _default_http_push_sender:
                sent += 1
                continue

            headers = {
                "Authorization": auth_header,
                "Content-Encoding": "aes128gcm",
                "Content-Type": "application/octet-stream",
                "TTL": "3600",
                "Urgency": "normal",
            }
            try:
                status_code, _ = self._http_sender(endpoint, headers, encrypted, 8.0)
                if 200 <= status_code < 300:
                    sent += 1
                elif status_code in (404, 410):
                    gone_endpoints.add(endpoint)
                else:
                    failed += 1
            except Exception:
                failed += 1

        if gone_endpoints:
            with self._lock:
                current = self._load_subscriptions_locked()
                kept = [s for s in current if s.get("endpoint") not in gone_endpoints]
                self._save_subscriptions_locked(kept)

        return {"ok": True, "sent": sent, "failed": failed, "pruned": len(gone_endpoints)}

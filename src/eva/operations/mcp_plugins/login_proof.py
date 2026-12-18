"""Bind a gateway card to a probed vault version without opening any secret or changing files."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from eva.operations.mcp_plugins.common import SERVICE_ID_RE, slugify_id

_CARD_FIELDS = {
    "service_id",
    "title",
    "default_url",
    "service_kind",
    "auth_mode",
    "instructions_nl",
    "contract",
    "request_id",
    "requested_at",
    "expires_epoch",
}
_PIN_FIELDS = {"service_id", "request_id", "requested_at", "expires_epoch", "request_sha256"}
_AUTH = {
    "rest_api": {"api_key", "basic_auth", "bearer_token"},
    "unifi_network": {"api_key", "basic_auth"},
    "unifi_protect": {"api_key", "basic_auth"},
    "calendar": {"basic_auth", "bearer_token"},
    "email": {"imap_password"},
}
_RESERVED = {"eva_modules", "modules", "ha_hey_eva", "hey_eva", "spraak_module", "eva_appliance"}
_INVALID = "Het koppelverzoek is verlopen, vervangen of niet bevestigd."
_ERRORS = (KeyError, ValueError, TypeError, OSError, RecursionError, OverflowError)


def _require(condition):
    if not condition:
        raise ValueError(_INVALID)


def _digest(obj):
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _unique(items):
    obj = dict(items)
    _require(len(obj) == len(items))
    return obj


def _metadata(path, *, optional=False):
    # These are atomic replacements. Avoid the normal vault loader's
    # create/repair/quarantine behavior entirely on the read path.
    _require(not path.parent.is_symlink())
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if optional:
            return None
        raise
    with os.fdopen(fd, "rb") as stream:
        _require(stat.S_ISREG(os.fstat(fd).st_mode))
        raw = stream.read(4_194_305)
    _require(len(raw) <= 4_194_304)
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    _require(isinstance(obj, dict))
    return obj


def _epoch(timestamp):
    _require(
        isinstance(timestamp, str)
        and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", timestamp)
    )
    return int(datetime.fromisoformat(timestamp).timestamp())


def _check_pin(pin):
    _require(isinstance(pin, dict) and pin.keys() == _PIN_FIELDS)
    sid = pin["service_id"]
    _require(SERVICE_ID_RE.fullmatch(sid) and slugify_id(sid) == sid and sid not in _RESERVED)
    _require(re.fullmatch(r"[a-f0-9]{32}", pin["request_id"]))
    _require(re.fullmatch(r"[a-f0-9]{64}", pin["request_sha256"]))
    _require(type(pin["expires_epoch"]) is int and pin["expires_epoch"] == _epoch(pin["requested_at"]) + 600)


def _check_route(kind, auth, url):
    _require(auth in _AUTH[kind])
    scheme = "imaps" if kind == "email" else "https"
    _require(isinstance(url, str) and url.startswith(scheme + "://") and len(url) <= 260)
    _require(not re.search(r"[\x00-\x20\x7f\\?#]", url))
    parsed = urlsplit(url)
    _require(parsed.hostname and parsed.username is None and parsed.port != 0 and "%" not in parsed.netloc)
    _require(kind != "email" or parsed.path in {"", "/"})


def request_pin(request):
    """The stable projection omits both link credentials and all free text."""
    _require(isinstance(request, dict))
    card = {k: v for k, v in request.items() if k not in {"fill_token_sha256", "fill_attempts"}}
    _require(card.keys() == _CARD_FIELDS and card["contract"] == "EvaPendingConnectionRequest/v1")
    _check_route(card["service_kind"], card["auth_mode"], card["default_url"])
    pin = {k: card[k] for k in _PIN_FIELDS if k != "request_sha256"}
    pin["request_sha256"] = _digest(card)
    _check_pin(pin)
    return pin


def service_version(record):
    """Normal reads update the summary and access time. All other fields bind this login."""
    _check_route(record["service_kind"], record["auth_mode"], record["base_url"])
    _require(record["verify_tls"] is True)
    ignored = {"login_proof", "last_summary", "updated_at", "verified"}
    return _digest({k: v for k, v in record.items() if k not in ignored})


def credential_version(services_file, pin, record, verified_at):
    """Hash the sealed entry itself. Second-resolution timestamps alone cannot detect rotation."""
    key = services_file.with_name(".credential-vault.key").lstat()
    _require(stat.S_ISREG(key.st_mode) and not key.st_mode & 0o077 and key.st_size == 32)
    index = _metadata(services_file.with_name("credential-vault.enc.json"))
    _require(index and index.get("contract") == "EvaPreLlmVault/v1")
    entries = (index or {})["entries"]
    _require(isinstance(entries, dict))
    sealed = entries[pin["service_id"]]
    _require(
        isinstance(sealed, dict)
        and sealed.keys()
        == {
            "credential_kind",
            "has_username",
            "require_tls",
            "updated_at",
            "nonce_b64",
            "ciphertext_b64",
        }
    )
    _require(sealed["credential_kind"] == record["auth_mode"] and sealed["require_tls"] is True)
    _require(type(sealed["has_username"]) is bool)
    _require(sealed["has_username"] or record["auth_mode"] not in {"basic_auth", "imap_password"})
    _require(_epoch(pin["requested_at"]) <= _epoch(sealed["updated_at"]) <= _epoch(verified_at))
    _require(len(base64.b64decode(sealed["nonce_b64"], validate=True)) == 12)
    _require(16 < len(base64.b64decode(sealed["ciphertext_b64"], validate=True)) <= 65536)
    return _digest(sealed)


def _check_goal(path, pin):
    goals = _metadata(path.with_name("connection-goals.json"))
    goal = (goals or {})["goals"][pin["service_id"]]
    _require(isinstance(goal, dict) and goal["status"] in {"waiting_credentials", "completed"})
    _require(
        all(goal[key] == pin[key] for key in ("service_id", "request_id", "requested_at", "request_sha256"))
    )
    return goal


def active_request(services_file, pin):
    """Check the single active card. The writer also holds the connection transaction lock."""
    card = _metadata(services_file.with_name("pending-connection.json"))
    _require(card and request_pin(card) == pin)
    _require(_epoch(pin["requested_at"]) <= int(time.time()) < pin["expires_epoch"])
    _require(_check_goal(services_file, pin)["status"] == "waiting_credentials")


def authorize_save(services_file, request_id, record, has_username):
    """Reject a changed destination or an old form before writing any credential."""
    try:
        card = _metadata(services_file.with_name("pending-connection.json")) or {}
        pin = request_pin(card)
        _require(pin["request_id"] == request_id)
        active_request(services_file, pin)
        _require(all(record[key] == card[key] for key in ("service_id", "service_kind", "auth_mode")))
        _require(record["base_url"] == card["default_url"])
        _require(has_username or record["auth_mode"] not in {"basic_auth", "imap_password"})
        service_version(record)
        return pin
    except _ERRORS:
        raise ValueError(_INVALID) from None


class LoginProof:
    """The caller authenticates the original gateway receipt and the current owner."""

    def __init__(self, services_file: Path):
        self.services = Path(services_file)

    def pending(self, args: dict, result: dict, occurred_at: str) -> dict:
        try:
            _require(isinstance(result, dict) and result["ok"] is True)
            _require(result["status"] == "connection_card_opened_on_stage")
            card = result["request"]
            _require(isinstance(card, dict) and card.keys() == _CARD_FIELDS)
            pin = request_pin(card)
            _require(
                isinstance(args, dict)
                and all(
                    args[k] == card[k]
                    for k in (
                        "service_id",
                        "title",
                        "service_kind",
                        "auth_mode",
                        "default_url",
                        "instructions_nl",
                    )
                )
            )
            _require(_epoch(occurred_at) <= _epoch(card["requested_at"]) <= int(time.time()))
            # The owner may already have completed the form by the time the
            # model's turn is committed. In that case demand the final proof.
            self.verified(pin)
            return pin
        except _ERRORS:
            raise ValueError(_INVALID) from None

    def _state(self, pin):
        path = self.services
        _check_goal(path, pin)
        current = _metadata(path.with_name("pending-connection.json"), optional=True)
        if current and current["service_id"] == pin["service_id"]:
            active_request(path, pin)
            return None
        registry = _metadata(path) or {}
        record = registry["services"][pin["service_id"]]
        _require(isinstance(record, dict) and record["verified"] is True)
        _require(record["service_id"] == pin["service_id"])
        proof = record["login_proof"]
        _require(isinstance(proof, dict))
        stamp = proof["verified_at"]
        _require(_epoch(pin["requested_at"]) <= _epoch(stamp) < pin["expires_epoch"])
        _require(_epoch(stamp) <= _epoch(record["updated_at"]) <= int(time.time()))
        expected = {
            **pin,
            "verified_at": stamp,
            "service_sha256": service_version(record),
            "credential_sha256": credential_version(path, pin, record, stamp),
        }
        _require(expected == proof)
        return _digest(expected)

    def verified(self, pin: dict) -> str | None:
        """Return None only while this card is still open, or a stable digest after a real login."""
        try:
            _check_pin(pin)
            binding = self._state(pin)
            if binding is not None:
                # The registry, goals, pending card and vault rotate atomically
                # but independently. Never accept a mixed-version observation.
                _require(self._state(pin) == binding)
            return binding
        except _ERRORS:
            raise ValueError(_INVALID) from None

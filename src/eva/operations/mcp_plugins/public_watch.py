"""Re-read one verified public JSON registration. The caller owns receipt and turn authority."""

from __future__ import annotations

import json
import math
import os
import re
import stat
from concurrent.futures import Future
from pathlib import Path
from threading import BoundedSemaphore, Thread

from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.timestamps import parse_utc_timestamp
from eva.operations.mcp_plugins import vault_public as public
from eva.operations.mcp_plugins.common import canonical_safe_value

# The existing transport sets socket timeouts. Also bound total waiting time
# (including DNS and slow responses), with no backlog if a resolver hangs.
_SLOTS = BoundedSemaphore(2)
_REQUIRED = {
    "service_id",
    "title",
    "service_kind",
    "auth_mode",
    "verify_tls",
    "verified",
    "base_url",
    "public_query_keys",
    "expect_keys",
    "public_result_types",
    "updated_at",
}
_INVALID = "Public watch binding unavailable"
_ERRORS = (ValueError, KeyError, TypeError, RecursionError, OSError, OverflowError)


def _unique(items):
    data = dict(items)
    if len(data) != len(items):
        raise ValueError
    return data


def _metadata(path, *, optional=False):
    # Atomic replacement files. No directory/lock creation or registry repair.
    if path.parent.is_symlink():
        raise ValueError
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if optional:
            return None
        raise
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError
        raw = stream.read(4_194_305)
    if len(raw) > 4_194_304:
        raise ValueError
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(data, dict):
        raise TypeError
    return data


def _check_slots(folder, service_id):
    pending = _metadata(folder / "pending-connection.json", optional=True)
    if pending and (
        not isinstance(pending.get("service_id"), str) or pending["service_id"].lower() == service_id
    ):
        raise ValueError
    # Inspect only entry names in the encrypted index. Never open the key, request
    # credentials or run the vault loader's repair path on malformed metadata.
    index = _metadata(folder / "credential-vault.enc.json", optional=True)
    if index is not None and (
        index.get("contract") != "EvaPreLlmVault/v1"
        or not isinstance(index.get("entries"), dict)
        or any(slot.lower() == service_id for slot in index["entries"])
    ):
        raise ValueError


def _verified_shape(data, record):
    kinds = record["public_result_types"]
    if not isinstance(data, dict) or data.keys() != kinds.keys() or public.negative_fields(data):
        raise ValueError
    for name, value in data.items():
        if value in (None, "", [], {}):
            raise ValueError
        if public._kind(value) == kinds[name]:
            continue
        # A non-integral wire number can round to e.g. the *string* "1" or
        # "-0" in the gateway. Match its decimal format even for those cases.
        # _verify_fields still requires an actual number on every fresh GET.
        if kinds[name] != "number" or not isinstance(value, str) or len(value) > 32:
            raise ValueError
        number = float(value)
        if not math.isfinite(number) or format(round(number, 6), "g") != value:
            raise ValueError
    canonical_sha256(data)


def _bounded_read(host, path, query, record, timeout):
    result = Future()

    def read():
        try:
            values, _ = public._verify_fields(host, path, query, record["expect_keys"], record, None)
            result.set_result(values)
        except Exception:  # noqa: BLE001 - never include remote failure details in a receipt
            result.set_result(None)
        finally:
            _SLOTS.release()

    if not _SLOTS.acquire(blocking=False):
        raise ValueError
    try:
        Thread(target=read, name="eva-public-watch", daemon=True).start()
    except RuntimeError as exc:
        _SLOTS.release()
        raise ValueError from exc
    values = result.result(timeout)
    if not values:
        raise ValueError
    return canonical_safe_value(values)


class PublicWatchReader:
    """Only the registered GET can be replayed. A URL in the proof is a constraint, never a target."""

    def __init__(self, services_file: Path, mandate_file: Path, *, timeout_seconds: float = 6.0):
        self.services = Path(services_file)
        self.mandate = Path(mandate_file)
        if type(timeout_seconds) not in (int, float) or not 0 < timeout_seconds <= 10:
            raise ValueError("Invalid public watch timeout")
        self.timeout = timeout_seconds

    def _binding(self, service_id, query):
        if not isinstance(service_id, str) or not re.fullmatch(r"public_[a-z][a-z0-9_-]{1,54}", service_id):
            raise ValueError
        mandate = _metadata(self.mandate)
        if (
            mandate is None
            or mandate.get("contract") != "OwnerConnectorMandate/v1"
            or mandate.get("enabled") is not True
            or mandate.get("public_https") is not True
        ):
            raise ValueError
        _check_slots(self.services.parent, service_id)
        registry = _metadata(self.services)
        if registry is None or not isinstance(registry.get("services"), dict):
            raise ValueError
        record = registry["services"][service_id]
        if (
            not isinstance(record, dict)
            or not _REQUIRED <= record.keys() <= _REQUIRED | {"public_field_map"}
            or record["auth_mode"] != "public_get"
            or record["service_kind"] != "rest_api"
            or record["service_id"] != service_id
            or record["title"] != service_id
            or record["verify_tls"] is not True
            or record["verified"] is not True
            or record["public_query_keys"] != public._query(query)
        ):
            raise ValueError
        parse_utc_timestamp(record["updated_at"])
        host, path = public._endpoint(record["base_url"])
        fields, kinds = record["expect_keys"], record["public_result_types"]
        if (
            record["base_url"] != f"https://{host}{path}"
            or not fields
            or not public._fields(fields)
            or not isinstance(kinds, dict)
            or kinds.keys() != set(fields)
            or not set(kinds.values()) <= {"number", "string", "boolean", "array", "object"}
        ):
            raise ValueError
        public._mapping(record.get("public_field_map", {}), fields)
        # Query floats may be valid connector input but not Eva canonical JSON.
        encoded = json.dumps(query, sort_keys=True, separators=(",", ":"), allow_nan=False)
        identity = canonical_sha256({"mandate": mandate, "registration": record, "query": encoded})
        return identity, record, host, path

    def pin(self, service_id: str, query: dict, verified_data: dict, *, expected_url: str | None = None) -> str:
        try:
            identity, record, host, path = self._binding(service_id, query)
            if expected_url is not None and public._endpoint(expected_url) != (host, path):
                raise ValueError
            _verified_shape(verified_data, record)
            return identity
        except _ERRORS:
            raise ValueError(_INVALID) from None

    def read(self, service_id: str, query: dict, binding: str) -> dict:
        try:
            if not isinstance(query, dict) or not isinstance(binding, str):
                raise TypeError
            fixed = dict(query)
            identity, record, host, path = self._binding(service_id, fixed)
            if identity != binding:
                raise ValueError
            data = _bounded_read(host, path, fixed, record, self.timeout)
            _verified_shape(data, record)
            if self._binding(service_id, fixed)[0] != identity:
                raise ValueError
            return data
        except _ERRORS:
            raise ValueError(_INVALID) from None

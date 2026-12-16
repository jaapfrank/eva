"""One private, versioned operating record per company. No credentials or project handles."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from eva.application.company_metrics import company_metrics
from eva.application.company_review import company_review, review_scope
from eva.contracts.canonical_json import canonical_json_bytes, canonical_sha256


def _key(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[a-z0-9][a-z0-9_-]{0,47}", value
    ):
        raise ValueError("Invalid company key")
    return value


def _text(value, maximum):
    if (
        not isinstance(value, str)
        or not value.isprintable()
        or not 1 <= len(value.strip()) <= maximum
    ):
        raise ValueError("Invalid company field")
    return value.strip()


def validate_profile(profile):
    fields = {
        "company_id",
        "name",
        "goal",
        "stage",
        "blockers",
        "experiments",
        "target_cents",
        "due_at",
        "strategy",
    }
    if not isinstance(profile, dict) or set(profile) - fields:
        raise ValueError("Unknown company fields")
    _key(profile.get("company_id"))
    if not re.fullmatch(r"[\w][\w&.'’ -]{0,63}", _text(profile.get("name"), 64)):
        raise ValueError("Invalid company name")
    _text(profile.get("goal"), 320)
    if "strategy" in profile:
        _text(profile["strategy"], 800)
    for field in ("blockers", "experiments"):
        items = profile.get(field, [])
        if not isinstance(items, list) or len(items) > 10:
            raise ValueError("Invalid proposals")
        for value in items:
            _text(value, 200)
    target = profile.get("target_cents")
    if target is not None and (type(target) is not int or not 0 <= target < 10**14):
        raise ValueError("Invalid contribution goal")
    if (
        profile.get("due_at") is not None
        and datetime.fromisoformat(_text(profile["due_at"], 40)).utcoffset() is None
    ):
        raise ValueError("Expected deadline with time zone")
    if profile.get("stage") not in {"prelaunch", "live"}:
        raise ValueError("Invalid company stage")
    return profile


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate key in company record")
    return result


def _read(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4_000_000:
        raise ValueError("Invalid company data source")
    with path.open("rb") as f:
        data = f.read(4_000_001)
    if len(data) > 4_000_000:
        raise ValueError("Company source too large")
    return json.loads(data, object_pairs_hook=_unique)


def source_digest(snapshot):
    """Treat identical replays, including repeated rows, as one verified publication."""
    fields = {**snapshot}
    for key in ("orders", "requests"):
        fields[key] = sorted(
            {
                json.dumps(item, sort_keys=True, allow_nan=False)
                for item in fields.get(key, [])
            }
        )
    return hashlib.sha256(
        json.dumps(fields, allow_nan=False, sort_keys=True).encode()
    ).hexdigest()


def _check_revision(source, earlier):
    if (
        datetime.fromisoformat(source["at"]) < datetime.fromisoformat(earlier["at"])
        or source["at"] == earlier["at"]
        and source != earlier
    ):
        raise ValueError("Superseded or conflicting company data")


def _write(path, record):
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(
                record if isinstance(record, bytes) else canonical_json_bytes(record)
            )
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(temp).unlink(missing_ok=True)


class CompanyOffice:
    """Atomic records, isolated by the same live owner/binding pair as the work queue."""

    def __init__(self, root, owner, binding):
        if not owner or not binding:
            raise ValueError("Owner scope required")
        self.scope = canonical_sha256([str(owner), str(binding)])
        self.directory = Path(root) / ("business-" + self.scope)

    @contextmanager
    def locked(self, key, *, wait=True):
        import fcntl

        _key(key)
        if self.directory.is_symlink():
            raise ValueError("Invalid office directory")
        self.directory.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(
            self.directory / (key + ".lock"),
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(fd, "r+") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            yield

    def _record(self, key):
        return self.directory / (_key(key) + ".office.json")

    def snapshot(self, key):
        return self.directory / (_key(key) + ".snapshot.json")

    def read(self, key):
        if self.directory.is_symlink():
            raise ValueError("Invalid office directory")
        record = _read(self._record(key))
        if (
            record.get("scope") != self.scope
            or validate_profile(record["profile"])["company_id"] != key
        ):
            raise ValueError("Mismatched company record")
        return record

    def companies(self):
        if self.directory.is_symlink() or not self.directory.is_dir():
            return {}
        names = {}
        for path in sorted(self.directory.glob("*.office.json")):
            key = path.name.split(".")[0]
            try:
                names[key] = self.read(key)["profile"]["name"]
            except (
                OSError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                RecursionError,
            ):
                continue
        return names

    def register(self, profile, authorize):
        profile = validate_profile(profile)
        key = profile["company_id"]
        with self.locked("registry"):
            names = self.companies()
            values = {s.casefold() for s in (*names, *names.values())}
            if (
                self._record(key).exists()
                or len(names) >= 32
                or key in values
                or profile["name"].casefold() in values
            ):
                raise ValueError("Company name unavailable")
            authorize()
            _write(
                self._record(key),
                {
                    "scope": self.scope,
                    "profile": profile,
                    "paused": False,
                    "history": [],
                    "jobs": [],
                },
            )

    def edit(self, key, *, authorize, paused=None, changes=None, event):
        with self.locked(key):
            row = self.read(key)
            if event in row.get("events", []):
                return row
            if changes and set(changes) == {"field", "add", "value"}:
                field, value = changes["field"], _text(changes["value"], 200)
                if field not in ("experiments", "blockers"):
                    raise ValueError("Invalid change")
                entries = row["profile"].get(field, [])
                if not changes["add"] and value not in entries:
                    raise ValueError("Unknown entry")
                changes = {
                    field: list(dict.fromkeys([*entries, value]))
                    if changes["add"]
                    else [old for old in entries if old != value]
                }
            if changes:
                if set(changes) - {
                    "goal",
                    "stage",
                    "target_cents",
                    "due_at",
                    "blockers",
                    "experiments",
                    "strategy",
                }:
                    raise ValueError("Unsupported profile edit")
                row["profile"] = validate_profile({**row["profile"], **changes})
                row.pop("brief", None)
            if paused is not None:
                row["paused"] = paused
            row["events"] = [*row.get("events", []), event][-64:]
            authorize()
            _write(self._record(key), row)
            return row

    def update_jobs(self, key, evidence_id, manage, authorize):
        with self.locked(key):
            row = self.read(key)
            if row["paused"] or row.get("brief", {}).get("evidence_id") != evidence_id:
                raise ValueError("Stale company review")
            authorize()
            jobs = manage(row["jobs"])
            authorize()
            if jobs != row["jobs"]:
                row["jobs"] = jobs
                _write(self._record(key), row)
            return jobs

    def check_results(self, key, brief, read_results, authorize):
        """Reconcile completed work with its own evidence. Never start, retry or deliver from a read."""
        row = self.read(key)
        jobs = row["jobs"]
        if not jobs or row["paused"]:
            return
        terminal = {"succeeded", "verified", "stopped", "failed", "expired"}
        last = row.get("results", {})
        ref = canonical_sha256(jobs)
        if (
            last.get("refs") == ref
            and last.get("outcomes")
            and all(o["state"] in terminal for o in last["outcomes"])
        ):
            return
        if any(job["company_id"] != key for job in jobs):
            raise ValueError("Invalid job references")
        authorize()
        results = read_results(jobs)
        outcomes = [
            {
                "role": r["role"],
                "state": r["state"],
                "evidence_id": r["evidence_id"],
                "advice_verified": bool(r.get("advice") and r.get("completed_at")),
            }
            for r in results
        ]
        changed = {"refs": ref, "outcomes": outcomes}
        if changed != last:
            with self.locked(key, wait=False):
                row = self.read(key)
                if (
                    row["paused"]
                    or jobs != row["jobs"]
                    or row.get("results", {}) != last
                    or row.get("brief", {}).get("evidence_id") != brief["evidence_id"]
                ):
                    return
                authorize()
                row["results"] = changed
                _write(self._record(key), row)

    def publish(self, key, snapshot, now, authorize):
        """Trusted export adapter boundary. Validate before replacing a prior complete snapshot."""
        data = json.dumps(
            snapshot, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode()
        if len(data) > 4_000_000:
            raise ValueError("Company source too large")
        with self.locked(key):
            row = self.read(key)
            if snapshot is None or row["paused"]:
                raise ValueError("No current data or company paused")
            metrics = company_metrics(key, snapshot, now)
            candidate = {"at": metrics["as_of"], "digest": source_digest(snapshot)}
            path = self.snapshot(key)
            if path.is_symlink():
                raise ValueError("Invalid company data source")
            if row.get("source"):
                _check_revision(candidate, row["source"])
            if path.exists():
                existing = _read(path)
                checked = company_metrics(key, existing, now)
                previous = {"at": checked["as_of"], "digest": source_digest(existing)}
                _check_revision(candidate, previous)
                if previous == candidate:
                    return False
            authorize()
            _write(path, data)
            return True

    def review(self, key, now, authorize, *, periodic=False):
        with self.locked(key, wait=not periodic):
            row = self.read(key)
            if row["paused"]:
                return None
            previous = row.get("brief", {})
            path = self.snapshot(key)
            snapshot = _read(path) if path.is_symlink() or path.exists() else None
            if snapshot is None and (row.get("source") or path.exists()):
                raise ValueError("Source unavailable")
            metrics = company_metrics(key, snapshot, now)
            if snapshot is not None:
                source = {"at": metrics["as_of"], "digest": source_digest(snapshot)}
                if row.get("source"):
                    _check_revision(source, row["source"])
                row["source"] = source
            profile = row["profile"]
            review = company_review(
                {**profile, "last_evidence_id": previous.get("evidence_id")},
                metrics,
                now,
            )
            changed = previous.get("evidence_id") != review["evidence_id"]
            _, stale, current = review_scope(profile, metrics, now)
            if changed:
                event = dict(
                    at=now.isoformat(),
                    evidence_id=review["evidence_id"],
                    priority=review["actions"][0]["kind"],
                    status=metrics["status"],
                    current=current,
                    **{
                        k: metrics[k] if current else None
                        for k in ("open_requests", "paid_orders", "contribution_cents")
                    },
                )
                row["history"] = [*row["history"], event][-24:]
            from eva.application.company_findings import company_findings

            brief = {
                **profile,
                "prepared": company_findings(profile, metrics, now),
                **review,
                "metrics": metrics,
                "recent": row["history"][-3:],
            }
            brief.update(current=current, stale=stale)
            if not changed:
                brief["material_change"] = previous.get("material_change", False)
            row["brief"] = brief
            last = row.get("checked_at")
            due = not last or now - datetime.fromisoformat(last) >= timedelta(hours=1)
            authorize()
            if (
                previous != brief
                or periodic
                and (due or "last_service_check" not in row)
            ):
                if periodic:
                    row["last_service_check"] = now.isoformat()
                row["checked_at"] = now.isoformat()
                _write(self._record(key), row)
            return brief

"""WSL handoff for the existing independent repair controller. No model-facing installer."""
import grp
import os
from pathlib import Path

from eva.contracts.canonical_json import canonical_sha256
from eva.operations.component_evaluation import EvaluationConfig
from eva.operations.reviewed_component_application import _artifact, _save
from eva.operations.runtime_repair_development import (
    RuntimeRepairDevelopment, _put, validate_repair_review,
)
from eva.operations.runtime_repair_evaluation import RuntimeRepairEvaluator, validate_repair_candidate
from eva.operations.runtime_repair_target import _sha, repair_services
from eva.operations.wsl_repair_image import build_snapshot, verify_snapshot

_CONFIG = EvaluationConfig("unused", ("/usr/local/bin/python",), deadline_seconds=12)
_ORACLE, _REVIEW = "original_behavior_oracle", "independent_review"


def _value(job, name):
    return _artifact(job[name])[1]


def _publish(inputs: Path, data: dict) -> None:
    directory = inputs / _sha(data["target_id"])
    path = directory / (data["role"] + ".json")
    gid = grp.getgrnam("eva-runtime").gr_gid
    directory.mkdir(exist_ok=True, mode=0o700)
    if directory.resolve() != directory or directory.stat().st_uid or directory.stat().st_mode & 0o022:
        raise ValueError("untrusted assessment destination")
    os.chown(directory, 0, gid)
    directory.chmod(0o750)
    if path.exists():
        from eva.contracts.canonical_json import decode_json_bytes
        if path.is_symlink() or decode_json_bytes(path.read_bytes(), maximum_bytes=4194304) != data:
            raise ValueError("assessment replaced")
    else:
        _save(path, data)
    os.chown(path, 0, gid)
    path.chmod(0o640)


class SystemdRepair(RuntimeRepairDevelopment):
    def __init__(self, base: Path, host, scope: str):
        self.host = host
        self.inputs = base / "inputs"
        super().__init__(base / "jobs" / _sha(scope), runtime=host, targets=self, evaluator=self,
                         artifacts=host, publisher=None, applications=None, scope_sha256=scope, start=False)

    def offer(self, item: dict) -> None:
        failure, meta = item["binding"], item["meta"]
        target = {"failure": failure, "sources": item["sources"]}
        identity = canonical_sha256(target)
        if (failure["scope_sha256"] != self.scope_sha256 or meta["incident_id"] != failure["incident_id"]
                or meta["role"] is not None or not meta["work_succeeded"] or not meta["usage_measured"]):
            raise ValueError("unmeasured or unrelated proposal")
        if identity in self.jobs:
            return
        candidate = validate_repair_candidate({**target, "target_id": identity}, item["candidate"])
        directory = self.root / identity
        directory.mkdir(mode=0o700, exist_ok=True)
        job = dict(target, incident_id=failure["incident_id"], scope_sha256=self.scope_sha256,
                   target_id=identity, task_id=meta["task_id"], state="waiting_for_builder",
                   candidate=_put(directory / "candidate.json", candidate),
                   candidate_sha256=canonical_sha256(candidate), builder=meta)
        self._save(job)
        self.jobs[identity] = job

    def current(self, identity):
        job = self.jobs[identity]
        pin, sources = self.host.snapshot()
        if job.get("pin", pin) != pin:
            raise ValueError("installation changed during review")
        self.host.check_sources(sources, job["sources"])
        if "pin" not in job:
            job.update(pin=pin, image=build_snapshot(sources))
        target = {key: job[key] for key in ("failure", "sources", "target_id")}
        target["contract"] = "EvaRuntimeRepairTarget/v1"
        target["installation"] = {role: dict(image=job["image"], configuration_sha256=canonical_sha256(pin))
                                  for role in repair_services(target)}
        if "criteria" in job:
            target["criteria"] = job["criteria"]
        return target

    def resolve(self, incident_id):
        job = next(j for j in self.jobs.values() if j["incident_id"] == incident_id)
        return self._current(job)

    prepare = resolve

    def _stage(self, job, role, target):
        data = {k: job[k] for k in ("incident_id", "target_id", "sources")}
        for name in ("candidate", "comparison", "oracle"):
            data[name] = _value(job, name) if role == _REVIEW else None
        _publish(self.inputs, dict(data, role=role))
        return super()._stage(job, role, target)

    def evaluate(self, identity, candidate):
        result = RuntimeRepairEvaluator(self, _CONFIG).evaluate(identity, candidate)
        return dict(result, oracle_sha256=canonical_sha256(_value(self.jobs[identity], "oracle")))

    @staticmethod
    def _same(actual, expected):
        if actual.get("state") == "verified" and expected.get("state") == "succeeded":
            expected = dict(expected, state="verified")
        return actual == expected

    def _authorize(self, job):
        if self._call(job, "binding") != job["failure"] or not self._same(
                self._metadata(job, job["task_id"]), job["builder"]):
            raise ValueError("repair authority changed")
        for role, receipt in ((_ORACLE, _value(job, "criteria")["independent_work"]), (_REVIEW, job["review_work"])):
            meta = self._metadata(job, job[role + "_task_id"])
            if not self._same(meta, _artifact(receipt)[1]["work"]) or meta["role"] != role:
                raise ValueError("independent work changed")

    def _install(self, job):
        target = self._current(job)
        candidate = validate_repair_candidate(target, _value(job, "candidate"))
        comparison = _value(job, "comparison")
        review = validate_repair_review(target, candidate, comparison, _value(job, "review"))
        if (review["decision"] != "accept" or review["findings"] or target != _value(job, "target")
                or job["comparison_sha256"] != canonical_sha256(comparison)
                or job["candidate_sha256"] != canonical_sha256(candidate)):
            raise ValueError("unresolved review")
        self._authorize(job)
        if not self.host.idle():
            return "publishing"

        def verify():
            pin, sources = self.host.snapshot()
            self.host.check_sources(sources, {**target["sources"], **{
                f["path"]: f["candidate_sha256"] for f in candidate["files"]}})
            image = build_snapshot(sources)
            if not verify_snapshot(target, candidate, image, _CONFIG):
                raise ValueError("installed behavior differs")
            self._authorize(job)
            return {"pin": pin, "image": image, "oracle_sha256": comparison["oracle_sha256"]}

        receipt = self.host.apply(job, candidate, lambda: self._authorize(job), verify, self._save)
        if receipt is None:
            return job["state"]
        proof = {name: job[name] for name in ("target_id", "candidate_sha256", "comparison_sha256")}
        proof.update(review_task_id=job[_REVIEW + "_task_id"], independent_review_sha256=canonical_sha256(review),
                     application_receipt_sha256=canonical_sha256(receipt),
                     installed_behavior_sha256=canonical_sha256(receipt["behavior"]))
        job.update(state="application_requested", installed_proof=proof, receipt=receipt)
        self._save(job)
        return self._advance(job)

    def run_once(self):
        for job in self.jobs.values():
            if job["state"] == "wsl_switching":
                self.host.rollback(job, self._save)
        return super().run_once()

    def _advance(self, job):
        if job["state"] == "waiting_for_builder":
            try:
                self.host.preflight(job, _value(job, "candidate"))
            except ValueError:
                job.update(state="blocked", reason="outside_automatic_installation_scope")
                return "blocked"
        if job["state"] == "publishing":
            return self._install(job)
        if job["state"] in {"application_requested", "application_unconfirmed"}:
            if self.host.snapshot()[0] != job["receipt"]["behavior"]["pin"]:
                raise ValueError("installed receipt changed")
            result = self._call(job, "close_verified", proof=job["installed_proof"])
            if not result.get("installed_behavior_verified"):
                raise ValueError("installation not recorded")
            job.update(state="completed")
            return job["state"]
        if job["state"] == "wsl_switching":
            self.host.rollback(job, self._save)
            return job["state"]
        if job["state"] == "blocked":
            return "blocked"
        return super()._advance(job)

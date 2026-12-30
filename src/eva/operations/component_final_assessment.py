"""Sealed selected-candidate transfer to independent assessment and managed application."""
from __future__ import annotations
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import threading
from eva.application.task_runtime import engine
from eva.operations.component_evaluation import (
    CandidateRequest, ComponentEvaluator, EvaluationConfig, validate_saved_artifact_target,
    validated_skill_package_context,
)
from eva.operations.reviewed_component_application import _artifact, _identifier, _path, _save
from eva.operations.component_release_import import canonical, digest, load_object


def public_decision(result, package):
    """Only named numeric aggregates; arbitrary/nested scorer text stays private."""
    return engine().assessment_public(result, package)


def validate_selected_package(package):
    return engine().assessment_selected(package)


def _assessor_protocol(assessor, protocol):
    if (isinstance(assessor, HostFinalAssessment)
            and assessor.config.get("source_target") != protocol.get("source_target")):
        raise ValueError("final protocol and fixed assessment target differ")


class HostFinalAssessment:
    """Fixed host scorer and private oracles; candidate executes only in isolation."""
    work_producer = None

    def __init__(self, config, *, runtime=None):
        if (not isinstance(config, dict)
                or set(config) - {"evaluation", "scorer", "registration", "bindings", "answer_evidence_file", "source_target", "work_execution"}
                or not {"evaluation", "scorer", "registration", "bindings"} <= set(config)):
            raise ValueError("invalid independent assessment configuration")
        self.config = json.loads(json.dumps(config))
        evaluation = dict(config["evaluation"])
        evaluation["command"] = tuple(evaluation["command"])
        if not evaluation["image"].startswith("sha256:"):
            raise ValueError("final evaluator image must be immutable")
        _identifier(evaluation["image"][7:])
        source_target = self.config.get("source_target")
        if source_target is not None:
            self.config["source_target"] = validate_saved_artifact_target(source_target)
        self.evaluator = ComponentEvaluator(EvaluationConfig(**evaluation),
                                           source_target=self.config.get("source_target"))
        self._validate()
        self.work_producer = None
        if "work_execution" in config:
            from eva.operations.component_work_execution import IndependentComponentWorkProducer
            if runtime is None or not config.get("answer_evidence_file"):
                raise ValueError("registered answer work requires the existing host runtime")
            work_config = dict(config["work_execution"])
            for name in ("criteria","runtime_admission"):
                if name in work_config or name not in config["bindings"]:
                    raise ValueError("registered independent work metadata differs")
                work_config[name] = config["bindings"][name]
            self.work_producer = IndependentComponentWorkProducer(
                work_config, runtime=runtime,
                registration_sha256=self.config["registration"]["sha256"])

    def _validate(self):
        if self.config.get("source_target") != self.evaluator.source_target:
            raise ValueError("fixed independent assessment target changed")
        _, registration = _artifact(self.config["registration"])
        scorer = _path(self.config["scorer"]["path"])
        if digest(scorer.read_bytes()) != self.config["scorer"]["sha256"]:
            raise ValueError("independent scorer changed")
        for binding in self.config["bindings"].values():
            source = _path(binding["path"])
            if digest(source.read_bytes()) != binding["sha256"]:
                raise ValueError("independent assessment inputs changed")
        self._baseline_package_content()
        self.registration = registration
        spec = importlib.util.spec_from_file_location("eva_final_" + self.config["registration"]["sha256"], scorer)
        self.scorer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.scorer)

    def _baseline_package_content(self):
        """Read only the host-pinned baseline envelope, never developer context."""
        target = self.config.get("source_target")
        skill_binding = target.get("skill_package_binding") if isinstance(target, dict) else None
        binding = self.config["bindings"].get("baseline_skill_package")
        if skill_binding is None:
            if binding is not None:
                raise ValueError("baseline skill package requires a fixed package target")
            return None
        if (not isinstance(binding, dict) or set(binding) != {"path", "sha256"}
                or binding["sha256"] != skill_binding["package_content_sha256"]):
            raise ValueError("fixed baseline skill package binding is missing or differs")
        from eva.application.skill_packages import MAX_PACKAGE_BYTES
        with _path(binding["path"]).open("rb") as stream:
            raw = stream.read(MAX_PACKAGE_BYTES * 2 + 1)
        if len(raw) > MAX_PACKAGE_BYTES * 2 or digest(raw) != binding["sha256"]:
            raise ValueError("fixed baseline skill package content changed")
        content = raw.decode("utf-8", errors="strict")
        validated_skill_package_context(target, content)
        return content

    def _candidate(self, package):
        validate_selected_package(package)
        request = CandidateRequest(
            package["path"], package["baseline_sha256"], package["candidate_content"],
            **({"baseline_source": package["baseline_content"],
                "source_target": package["source_target"]} if "source_target" in package else {}),
            baseline_package_content=self._baseline_package_content())
        if request.source_target != self.evaluator.source_target:
            raise ValueError("selected source differs from fixed independent target")
        return request

    def __call__(self, package, output_root):
        self._validate()
        request = self._candidate(package)
        self.scorer.check_candidate(package["candidate_content"].encode(), package["candidate_sha256"])
        report = self.evaluator.evaluate(request)
        engine().assessment_report(self, package, report, False)
        _save(output_root / "isolated-final.private.json", report, initial=True)
        return self._decide(package, report, output_root)

    def answer_evidence_ready(self):
        filename = self.config.get("answer_evidence_file")
        return bool(filename and (Path(filename).exists() or self.work_producer is not None))

    def prepare_answer_work(self, package, output_root, *, task_id, review_id, job_snapshot):
        if self.work_producer is not None:
            self._validate()
            self.work_producer.activate(package, task_id=task_id, review_id=review_id,
                output_root=output_root, job_snapshot=job_snapshot)

    def authorize_answer_work(self, binding):
        if self.work_producer is None:
            raise ValueError("independent work producer unavailable")
        return self.work_producer.authorize(binding)

    def complete(self, package, output_root):
        self._validate()
        self._candidate(package)
        report = load_object(_path(str(output_root / "isolated-final.private.json")))
        engine().assessment_report(self, package, report, True)
        filename = self.config.get("answer_evidence_file")
        if not filename:
            raise ValueError("no separately admitted answer evidence")
        if self.work_producer is not None:
            self.work_producer.execute(package, answer_evidence_file=Path(filename))
        answer = _path(filename)
        binding = {"path": str(answer), "sha256": digest(answer.read_bytes())}
        return self._decide(package, report, output_root, answer_evidence=binding)

    def _decide(self, package, report, output_root, *, answer_evidence=None):
        result = self.scorer.assess(report, candidate_source=package["candidate_content"].encode(),
                                   answer_evidence=answer_evidence)
        public = engine().assessment_decision(self.config, package, report, result)
        suffix = "-answer" if answer_evidence is not None else ""
        _save(output_root / ("decision" + suffix + ".private.json"), result, initial=True)
        public_file = output_root / ("decision" + suffix + ".json")
        _save(public_file, public, initial=True)
        return {"decision": result["decision"], "public": public,
                "evidence": {"path": str(public_file), "sha256": digest(canonical(public))},
                "registration": self.config["registration"]}

class FinalComponentAssessments:
    """One final candidate per registered experiment; no holdout feedback loop."""
    def __init__(self, config, *, assessors, publisher, applications, task_state,
                 retained_assessors=None, retained_publishers=None):
        self.retained_assessors = retained_assessors or {}
        self.retained_publishers = retained_publishers or {}
        self.scope, self.protocols, self.retained_rounds = engine().assessment_protocols(
            config, assessors, self.retained_assessors, self.retained_publishers)
        self.root = _path(config["receipt_root"], exists=False)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.root.stat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("final receipts require a private host directory")
        self._file = (self.root / ".dispatcher.lock").open("a+b")
        try:
            fcntl.flock(self._file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except Exception:
            self._file.close()
            raise ValueError("another final dispatcher owns these receipts") from None
        self.assessors, self.publisher, self.applications, self.task_state = assessors, publisher, applications, task_state
        self.condition, self.closed, self.jobs = threading.Condition(), False, {}
        try:
            for path in self.root.glob("*.json"):
                job = load_object(_path(path))
                if engine().assessment_receipt(self, job, path.name):
                    _save(path, job)
                self.jobs[job["review_id"]] = job
        except Exception:
            self._file.close()
            raise
        self.thread = threading.Thread(target=self._run, name="component-final-assessment", daemon=True)
        self.thread.start()

    def _result(self, job):
        return engine().assessment_result(job, self.applications)

    def request(self, package, *, request_id, task_id, scope_sha256):
        validate_selected_package(package)
        _identifier(request_id)
        self.applications._task(task_id)
        if scope_sha256 != self.scope: raise ValueError("final source differs")
        if self.task_state(task_id) == "cancelled": raise ValueError("final task was stopped")
        review_id = package["candidate_package_sha256"]
        with self.condition:
            if self.closed: raise ValueError("final dispatcher is closed")
            existing = self.jobs.get(review_id)
            if existing:
                if (existing["task_id"] != task_id or existing["request_id"] != request_id
                        or self._queued_package(existing) != package):
                    raise ValueError("final replay differs")
                return self._result(existing)
            protocol = engine().assessment_package(self, package, None)
            directory = self.root / review_id
            directory.mkdir(mode=0o700)
            _save(directory / "package.json", package, initial=True)
            job = {"contract": "EvaSelectedComponentFinalAssessment/v1", "review_id": review_id,
                   "request_id": request_id, "task_id": task_id, "scope_sha256": self.scope,
                   "protocol_sha256": protocol["registration_sha256"], "path": package["path"],
                   "package": {"path": str(directory / "package.json"), "sha256": digest(canonical(package))},
                   "state": "queued"}
            _save(self.root / (review_id + ".json"), job, initial=True)
            self.jobs[review_id] = job
            self.condition.notify_all()
            return self._result(job)

    def status(self, review_id, *, scope_sha256):
        _identifier(review_id)
        with self.condition:
            job = self.jobs.get(review_id)
            if scope_sha256 != self.scope or job is None: raise ValueError("final assessment is unavailable")
            return self._result(job)

    def authorize_native_work(self, binding):
        from eva.operations.component_work_execution import validate_final_work_binding
        binding = validate_final_work_binding(binding)
        with self.condition:
            assessor = engine().assessment_dispatch(self, binding)
        return assessor.authorize_answer_work(binding)

    def _queued_package(self, job):
        _, package = _artifact(job["package"])
        engine().assessment_package(self, package, job)
        return package

    def _round(self, job):
        return engine().assessment_round(self, job)

    def round_status(self, path, *, scope_sha256):
        """Public current-round metadata; no scorer, oracle or private file paths."""
        with self.condition:
            return engine().assessment_status(self, path, scope_sha256)

    def _run(self):
        while True:
            with self.condition:
                if self.closed: return
                pending = [j for j in self.jobs.values() if j["state"] in {"queued", "waiting"}
                    or (j["state"] == "awaiting_independent_answer_assessment"
                         and getattr(self._round(j)[1], "answer_evidence_ready", lambda:False)())]
                if not pending:
                    self.condition.wait(timeout=0.5)
                    continue
            for job in pending:
                try:
                    try:
                        ready = self.task_state(job["task_id"])
                    except Exception:
                        # A readiness read has no effects and is safe to retry.
                        # Preserve answer-stage state so the isolated suite never repeats.
                        with self.condition:
                            if self.closed: return
                            if job["state"] == "queued":
                                job["state"] = "waiting"
                            job["readiness_unavailable"] = True
                            _save(self.root / (job["review_id"] + ".json"), job)
                        continue
                    with self.condition:
                        job.pop("readiness_unavailable", None)
                        if self.closed: return
                        engine().assessment_advance(job, ready, None)
                        _save(self.root / (job["review_id"] + ".json"), job)
                    if ready != "ready": continue
                    package = self._queued_package(job)
                    _, assessor, publisher = self._round(job)
                    directory = self.root / job["review_id"]
                    if job["state"] == "answer_assessing":
                        prepare = getattr(assessor, "prepare_answer_work", None)
                        if prepare is not None:
                            snapshot = directory / "answer-job.private.json"
                            _save(snapshot, job, initial=True)
                            prepare(package, directory, task_id=job["task_id"],
                                review_id=job["review_id"], job_snapshot={
                                    "path":str(snapshot), "sha256":digest(canonical(job))})
                        result = assessor.complete(package, directory)
                    else:
                        result = assessor(package, directory)
                    after_assessment = self.task_state(job["task_id"])
                    with self.condition:
                        engine().assessment_advance(job, after_assessment, result)
                        _save(self.root / (job["review_id"] + ".json"), job)
                    if job["state"] == "publishing":
                        # Keep status/stop available while trusted image building runs.
                        release = publisher(package, result, self.root / job["review_id"])
                        _, published_package = _artifact(release["package"])
                        if published_package != package:
                            raise ValueError("publisher did not prepare the exact selected package")
                        after_publication = self.task_state(job["task_id"])
                        if after_publication != "cancelled":
                            self.applications.register(job["review_id"], release)
                            self.applications.request(job["review_id"], job["request_id"], job["task_id"])
                        with self.condition:
                            job["state"] = "cancelled" if after_publication == "cancelled" else "application_requested"
                            _save(self.root / (job["review_id"] + ".json"), job)
                except Exception:
                    with self.condition:
                        job.update(state="unconfirmed", reason="final_assessment_or_publication_unconfirmed")
                        _save(self.root / (job["review_id"] + ".json"), job)
            with self.condition:
                if not self.closed: self.condition.wait(timeout=0.5)

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
        self.thread.join(timeout=1)
        if not self.thread.is_alive(): self._file.close()


def configured_review_authorities(config):
    """Build immutable review trust from existing host-pinned assessor protocols.

    This function consumes host configuration only. Review artifacts cannot
    nominate new authorities, paths, source targets or baseline revisions.
    """
    return engine().assessment_authorities(config)


def configured_final_assessments(config, *, applications, runtime_config):
    from eva.operations.component_application_runtime import ComponentApplicationRuntime
    from eva.operations.component_release_publisher import ComponentReleasePublisher
    required = {"receipt_root", "scope_sha256", "protocols", "assessments", "publisher"}
    if (not isinstance(config, dict) or not required <= set(config)
            or set(config) - required - {"retained_rounds"}):
        raise ValueError("final assessment host configuration differs")
    review_authorities = configured_review_authorities(config)
    runtime = ComponentApplicationRuntime(runtime_config)
    if config["scope_sha256"] != runtime.config["scope_sha256"]:
        raise ValueError("final and application source scopes differ")
    assessors = {path: HostFinalAssessment(value, runtime=runtime) for path, value in config["assessments"].items()}
    for path, assessor in assessors.items():
        if config["protocols"][path]["registration_sha256"] != assessor.config["registration"]["sha256"]:
            raise ValueError("final protocol and independent registration differ")
        _assessor_protocol(assessor, config["protocols"][path])
    retained, retained_assessors, retained_publishers = {}, {}, {}
    if not isinstance(config.get("retained_rounds", {}), dict):
        raise ValueError("retained independent host rounds differ")
    for registration, value in config.get("retained_rounds", {}).items():
        if (not isinstance(value, dict) or set(value) != {"path", "protocol", "assessment", "publisher"}
                or not isinstance(value.get("protocol"), dict)
                or value["protocol"].get("registration_sha256") != registration):
            raise ValueError("retained independent host round differs")
        assessor = HostFinalAssessment(value["assessment"], runtime=runtime)
        if assessor.config["registration"]["sha256"] != registration:
            raise ValueError("retained protocol and independent registration differ")
        retained[registration] = {"path": value["path"], "protocol": value["protocol"]}
        retained_assessors[registration] = assessor
        retained_publishers[registration] = ComponentReleasePublisher(value["publisher"], review_authorities=review_authorities)
    return FinalComponentAssessments({key: config[key] for key in
        ("receipt_root", "scope_sha256", "protocols")} | {"retained_rounds": retained}, assessors=assessors,
        publisher=ComponentReleasePublisher(config["publisher"], review_authorities=review_authorities), applications=applications,
        task_state=runtime.ready_to_apply, retained_assessors=retained_assessors,
        retained_publishers=retained_publishers)

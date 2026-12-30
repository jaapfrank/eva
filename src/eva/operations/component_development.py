"""Score fixed public development outputs outside the candidate container."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat

from eva.application.component_development import validate_development_criteria
from eva.application.task_runtime import engine as native_engine
from eva.contracts.canonical_json import canonical_sha256


class DevelopmentAssessment:
    def __init__(self, config):
        if (not isinstance(config, dict) or set(config) not in (
                {"cases_file", "scorer_file", "criteria"},
                {"cases_file", "scorer_file", "criteria", "work_evidence"})):
            raise ValueError("invalid development assessment configuration")
        self.paths = {}
        for key in ("cases_file", "scorer_file"):
            path = Path(config[key])
            if not path.is_absolute() or path.resolve() != path or not path.is_file():
                raise ValueError("fixed development assessment file required")
            raw = path.read_bytes()
            if len(raw) > 1_048_576:
                raise ValueError("development assessment file exceeds bound")
            self.paths[key] = (path, hashlib.sha256(raw).hexdigest())
        self.criteria = deepcopy(validate_development_criteria(config["criteria"]))
        self.cases = json.loads(self.paths["cases_file"][0].read_bytes())
        if not isinstance(self.cases, list) or not self.cases:
            raise ValueError("fixed public development cases required")
        self.assessment_sha256 = canonical_sha256({
            "criteria": self.criteria,
            "files": {key: digest for key, (_, digest) in self.paths.items()}})
        self.work_evidence = None
        if "work_evidence" in config:
            self.work_evidence = _WorkEvidence(config["work_evidence"], self.cases,
                                              self.paths["cases_file"][1])
            self.assessment_sha256 = canonical_sha256({
                "static_assessment_sha256": self.assessment_sha256,
                # Admission/runtime identities are checked against every sealed run.
                # They cannot identify this suite: the model profile itself includes
                # the client suite binding. Reference bytes are pinned separately.
                "work_evidence": {key: value for key, value in
                    self.work_evidence.config.items() if key != "runtime_bindings"}})
        spec = importlib.util.spec_from_file_location("eva_fixed_development_scorer",
                                                     self.paths["scorer_file"][0])
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.scorer = module.score

    def assess(self, report):
        for path, digest in self.paths.values():
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError("fixed development assessment changed")
        result = {"contract": "EvaComponentDevelopmentAssessment/v1",
            "assessment_sha256": self.assessment_sha256,
            "criteria": deepcopy(self.criteria)}
        if self.work_evidence is not None:
            return self.work_evidence.assess(report, result, self.scorer, self.cases)
        for name in ("baseline", "candidate"):
            outcome = report[name]
            try:
                if (outcome["exit_code"] != 0 or outcome["timed_out"]
                        or outcome["stdout_truncated"] or outcome["stderr_truncated"]):
                    raise ValueError("incomplete or failed candidate execution")
                outputs = json.loads(outcome["stdout"])
                metrics = self.scorer(deepcopy(self.cases), outputs)
                if not isinstance(metrics, dict):
                    raise ValueError("development scorer must return an object")
                # All metrics are computed by this fixed host scorer, never accepted from the model.
                result[name] = {"complete": True, "metrics": metrics, "error": None}
            except (ValueError, KeyError, TypeError) as error:
                result[name] = {"complete": False, "metrics": None, "error": type(error).__name__}
        return result


class _WorkEvidenceError(ValueError):
    """Safe failure label, never private work contents or candidate error text."""


def _require(condition, label):
    if not condition:
        raise _WorkEvidenceError(label)


_MAX_WORK_BYTES = 8 * 1024 * 1024


class _WorkEvidence:
    """Validate sealed host observations; never dispatch work or adopt a late baseline."""

    def __init__(self, config, cases, case_set_sha256):
        self.case_ids = native_engine().work_config(config, cases, case_set_sha256, _WorkEvidenceError)
        self.config = deepcopy(config)
        self.roots = {}
        for key in ("evidence_root", "run_bindings_root"):
            _require(isinstance(config[key], str), "unsafe_owner_mode_or_symlink")
            root = Path(config[key])
            self._root(root)
            self.roots[key] = root
        # Store only exact hashes, not cached work. Missing baselines require fresh
        # composition after the producer has sealed both reference files.
        self.baseline_reference = {}
        self.baseline_error = None
        for key in self.roots:
            try:
                raw = self._read(key, config["baseline_sha256"])
                self.baseline_reference[key] = hashlib.sha256(raw).hexdigest()
            except _WorkEvidenceError as error:
                self.baseline_reference[key] = None
                self.baseline_error = str(error)

    @staticmethod
    def _root(root):
        try:
            _require(root.is_absolute() and root.resolve() == root, "unsafe_owner_mode_or_symlink")
            for part in (root, *root.parents):
                _require(not stat.S_ISLNK(part.lstat().st_mode), "unsafe_owner_mode_or_symlink")
            info = root.stat()
            _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o700, "unsafe_owner_mode_or_symlink")
        except OSError:
            raise _WorkEvidenceError("unsafe_owner_mode_or_symlink") from None

    def _read(self, key, source_sha256):
        _require(isinstance(source_sha256, str) and re.fullmatch(r"[0-9a-f]{64}", source_sha256),
                 "registration_case_or_source_mismatch")
        root = self.roots[key]
        self._root(root)
        try:
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                info = os.fstat(directory)
                _require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700,
                         "unsafe_owner_mode_or_symlink")
                descriptor = os.open(source_sha256 + ".json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            finally:
                os.close(directory)
            with os.fdopen(descriptor, "rb") as stream:
                info = os.fstat(stream.fileno())
                _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) in {0o400, 0o600},
                    "unsafe_owner_mode_or_symlink")
                _require(info.st_size <= _MAX_WORK_BYTES, "oversized_or_duplicate_json")
                raw = stream.read(_MAX_WORK_BYTES + 1)
                after = os.fstat(stream.fileno())
                _require(len(raw) <= _MAX_WORK_BYTES and info.st_size == len(raw)
                    and info.st_mtime_ns == after.st_mtime_ns, "oversized_or_duplicate_json")
                return raw
        except FileNotFoundError:
            raise _WorkEvidenceError("evidence_missing") from None
        except OSError:
            raise _WorkEvidenceError("unsafe_owner_mode_or_symlink") from None

    @staticmethod
    def _decode(raw):
        def unique(pairs):
            result = {}
            for key, value in pairs:
                _require(key not in result, "oversized_or_duplicate_json")
                result[key] = value
            return result
        def invalid_constant(value):
            raise _WorkEvidenceError("oversized_or_duplicate_json")
        try:
            return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid_constant)
        except (ValueError, UnicodeError, RecursionError):
            raise _WorkEvidenceError("oversized_or_duplicate_json") from None

    def _evidence(self, source, *, baseline, seen):
        if baseline:
            _require(self.baseline_error is None, self.baseline_error or "evidence_missing")
        raw = {key: self._read(key, source) for key in self.roots}
        if baseline:
            _require(all(hashlib.sha256(v).hexdigest() == self.baseline_reference[k] for k, v in raw.items()),
                     "missing_receipt_or_export_hash_mismatch")
        evidence = self._decode(raw["evidence_root"])
        trusted = self._decode(raw["run_bindings_root"])
        native_engine().work_evidence(self.config, self.case_ids, source, evidence, trusted,
                                      raw["run_bindings_root"], seen, _WorkEvidenceError)
        return evidence

    def assess(self, report, result, scorer, cases):
        seen = {key: set() for key in ("requests", "tasks", "sessions", "receipts")}
        seen["totals"] = {"provider_attempts": 0, "input_tokens": 0, "output_tokens": 0}
        baseline_valid = False
        for name in ("baseline", "candidate"):
            try:
                source = native_engine().work_source(
                    self.config, report, name, baseline_valid, _WorkEvidenceError
                )
                outputs = self._evidence(source, baseline=name == "baseline", seen=seen)
                metrics = scorer(deepcopy(cases), deepcopy(outputs))
                _require(isinstance(metrics, dict), "extra_or_missing_fields")
                result[name] = {"complete": True, "metrics": metrics, "error": None}
                if name == "baseline":
                    baseline_valid = True
            except _WorkEvidenceError as error:
                result[name] = {"complete": False, "metrics": None, "error": str(error)}
            except (ValueError, KeyError, TypeError):
                result[name] = {"complete": False, "metrics": None, "error": "extra_or_missing_fields"}
        return result

"""Offline WSL comparison and post-install replay; no actual service changes."""
import json
import os
from pathlib import Path

import pytest

from eva.operations.component_evaluation import ComponentEvaluator
from eva.operations.runtime_repair_evaluation import RuntimeRepairEvaluator
from eva.operations.wsl_repair_image import build_snapshot, verify_snapshot
from tests.operations.test_runtime_repair_evaluation import BASELINE, PATH, comparison

_FIX = """def product_behavior(value):
    from eva.contracts.base import BaseModel
    import sqlalchemy, fastapi
    return '' if value is None else value.strip()
"""


@pytest.mark.parametrize("name", ["/absolute.py", "../other.py", "pkg/../other.py",
                                  "pkg//nested.py", "pkg/.env", "Dockerfile", "pkg/evil\n.py"])
def test_snapshot_rejects_non_modules_before_docker(name):
    with pytest.raises(ValueError, match="relative Eva Python"):
        build_snapshot({name: b""})


def test_replay_needs_every_case_and_actual_source_execution(comparison, monkeypatch):
    evaluator, target, make = comparison
    candidate = make(_FIX)
    image = "sha256:" + "5" * 64
    calls = []

    def container(self, actual, command):
        assert self.config.image == actual == image
        script = command[-1]
        assert "expected" not in script.split("import contextlib")[0]
        assert "import sqlalchemy" not in script
        assert "driver.py" not in script and "def run(" not in script
        assert '"call":{' in script and '"function":"product_behavior"' in script
        assert candidate["files"][0]["candidate_sha256"] in script
        case = ("original", "normal", "empty")[len(calls) % 3]
        calls.append(case)
        row = {"contract": "EvaRuntimeRepairCaseResult/v1", "target_id": target["target_id"],
               "criteria_sha256": target["criteria"]["sha256"], "case_id": case,
               "executed_sources": {PATH: "a" * 64} if len(calls) <= 3 else {},
               "outcome": {"kind": "value", "value": "hello" if case == "normal" else ""}}
        if len(calls) == 1:
            row["outcome"]["value"] = "wrong"
        return dict(stdout=json.dumps(row), exit_code=0, timed_out=False,
                    stdout_truncated=False, stderr_truncated=False)

    monkeypatch.setattr(ComponentEvaluator, "_container", container)
    assert not verify_snapshot(target, candidate, image, evaluator.config)
    assert not verify_snapshot(target, candidate, image, evaluator.config)
    assert calls == ["original", "normal", "empty"] * 2


@pytest.mark.skipif(os.environ.get("EVA_WSL_REPAIR_TEST") != "1", reason="requires pinned local Docker base")
def test_real_snapshot_comparison_replays_installed_bytes_without_candidate_overlay(comparison):
    previous, target, make = comparison
    root = Path(__file__).resolve().parents[3] / "src/eva"
    sources = {"contracts/base.py": (root / "contracts/base.py").read_bytes(),
               PATH: BASELINE.encode()}
    baseline = build_snapshot(sources)
    assert build_snapshot(dict(reversed(sources.items()))) == baseline
    for role in target["installation"].values():
        role["image"] = baseline
    evaluator = RuntimeRepairEvaluator(previous.targets, previous.config)
    candidate = make(_FIX)
    report = evaluator.evaluate(target["target_id"], candidate)
    assert report["state"] == "awaiting_independent_review"
    installed = build_snapshot({**sources, PATH: _FIX.encode()})
    assert installed != baseline
    assert verify_snapshot(target, candidate, installed, evaluator.config)
    with pytest.raises(ValueError, match="incomplete"):
        verify_snapshot(target, candidate, baseline, evaluator.config)

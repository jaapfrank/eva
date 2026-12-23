"""Controller restart, real Docker comparison (opt in), and reversible unit switch."""
from copy import deepcopy
import os

import pytest

from eva.contracts.canonical_json import canonical_sha256
from eva.operations import runtime_repair_systemd as controller
from eva.operations.wsl_repair_host import WslHost, _safe_delta
from tests.operations.test_runtime_repair_development import BASELINE, CANDIDATE, PATH, flow


@pytest.mark.parametrize("name, replacement", [
    ("application/biometric_presence.py", CANDIDATE),
    ("adapters/postgres/example.py", CANDIDATE),
    (PATH, CANDIDATE.replace("strip", "lower")),
    (PATH, CANDIDATE.replace("None", "False")),
    (PATH, CANDIDATE.replace("value.strip()", "execute(value)")),
    (PATH, "import os\n" + CANDIDATE),
    (PATH, BASELINE.replace("value.strip()", "not value.strip()")),
])
def test_host_refuses_non_local_changes(name, replacement):
    with pytest.raises(ValueError):
        _safe_delta(name, BASELINE.encode(), replacement.encode())


@pytest.mark.parametrize("fault", ["ok", "health", "stop", "unsupported", "receipt", "regression", "tie"])
def test_restart_and_replay(flow, tmp_path, monkeypatch, fault):
    f = flow
    f.meta.update(work_succeeded=True, usage_measured=True, state="succeeded")
    f.oracle["cases"][0]["driver_source"] = "def run():\n    from eva.application.example import example\n    return example(None)\n"
    f.oracle["cases"][1].update(driver_source="def run():\n    from eva.application.example import example\n    return example(' x ')\n",
                                expected={"kind": "value", "value": "x"})
    if fault == "tie":
        # Both versions miss the target, even though only one throws.
        f.oracle["cases"][0]["expected"]["value"] = "missing"
    if fault == "regression":
        # A caller which previously handled the exception must keep working.
        f.oracle["cases"].append({"id": "caller", "expected": {"kind": "value", "value": "handled"},
            "driver_source": ("def run():\n    from eva.application.example import example\n"
                              "    try: return example(None)\n    except AttributeError: return 'handled'\n")})
    f.review.update(decision="accept", behavioral_reason="Both cases checked.")
    log, inputs = [], []
    monkeypatch.setattr(controller, "_publish", lambda root, data: inputs.append(deepcopy(data)))
    if os.getenv("EVA_WSL_REPAIR_TEST") != "1":
        monkeypatch.setattr(controller, "build_snapshot", lambda sources: "sha256:" + "1" * 64)
        monkeypatch.setattr(controller, "verify_snapshot", lambda *args: True)
        def evaluate(self, identity, candidate):
            return dict(target_id=identity, candidate_sha256=canonical_sha256(candidate),
                        state="baseline_retained" if fault in {"tie", "regression"} else "awaiting_independent_review")
        monkeypatch.setattr(controller.RuntimeRepairEvaluator, "evaluate", evaluate)

    class Host(WslHost):
        active = False

        def repair_call(self, action, **kwargs):
            if action != "close_verified":
                return f.runtime.repair_call(action, **kwargs)
            log.append("ack")
            if fault == "receipt" and log.count("ack") == 1:
                raise TimeoutError()
            return {"installed_behavior_verified": True}

        def read(self, meta, name, **kwargs):
            return f.Artifacts().read(meta, name)

        def snapshot(self):
            return {"active": self.active}, {PATH: (CANDIDATE if self.active else BASELINE).encode()}

        def idle(self):
            return True

        def preflight(self, job, candidate):
            if fault == "unsupported":
                raise ValueError()
            super().preflight(job, candidate)

        def _stage(self, *args):
            if fault == "stop":
                f.binding["mandate_sha256"] = "7" * 64
            return {"layer": "new", "files": {}, "profile": "agree"}

        def switch(self, receipt, *, restore):
            log.append("restore" if restore else "switch")
            self.active = not restore
            if fault == "health" and self.active:
                raise RuntimeError()

        def _profiles(self, *args):
            return "agree"

        def healthy(self, expected):
            pass

    host = Host()
    sources = {PATH: f.source_sha}
    identity = canonical_sha256({"failure": f.binding, "sources": sources})
    for document in (f.candidate, f.oracle, f.review):
        document["target_id"] = identity
    f.review["candidate_sha256"] = canonical_sha256(f.candidate)
    for step in range(10):
        wsl = controller.SystemdRepair(tmp_path / "host", host, f.binding["scope_sha256"])
        try:
            if not step:
                wsl.offer(dict(binding=deepcopy(f.binding), meta=f.meta, candidate=f.candidate, sources=sources))
            state = wsl.run_once()
            if state in ("original_behavior_oracle", "independent_review"):
                for m in f.metadata.values():
                    m.update(work_succeeded=True, usage_measured=True, state="succeeded")
                f.meta["state"] = "verified"
            if state == "independent_review":
                f.review["comparison_sha256"] = wsl.jobs[identity]["comparison_sha256"]
            if state in {"completed", "blocked", "baseline_retained"}:
                break
        finally:
            wsl.close()
    if fault == "unsupported":
        assert state == "blocked" and not log and not inputs
        return
    assert inputs[0]["candidate"] is inputs[0]["comparison"] is inputs[0]["oracle"] is None
    if fault in {"tie", "regression"}:
        assert state == "baseline_retained" and not log and len(inputs) == 1
        return
    assert inputs[1]["candidate"] == f.candidate
    if fault == "health":
        assert state == "baseline_retained" and log == ["switch", "restore"] and not host.active
    elif fault == "stop":
        assert state == "blocked" and not log
    else:
        assert state == "completed" and log == ["switch", "ack"] + (["ack"] if fault == "receipt" else [])


def test_quiet_timer_checks_only_pending_work(monkeypatch, tmp_path):
    from eva.operations import wsl_repair_host as host
    calls = []
    monkeypatch.setattr(host, "_BASE", tmp_path)

    def poll(self, program):
        calls.append(program)
        return len(calls) > 1 if program == host._PENDING else []

    monkeypatch.setattr(host.WslHost, "child", poll)
    host.main()
    assert calls == [host._PENDING]
    host.main()
    assert calls == [host._PENDING, host._PENDING, host._RPC]

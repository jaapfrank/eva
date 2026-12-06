"""Existing-project updater sequencing without invoking a user's Docker daemon."""
from __future__ import annotations

from contextlib import nullcontext
import importlib
from pathlib import Path
import subprocess

import pytest

_BASE = "sha256:" + "a" * 64
_NEW = "sha256:" + "b" * 64


@pytest.fixture
def stub(monkeypatch):
    tools = Path(__file__).resolve().parents[2] / "tools"
    monkeypatch.syspath_prepend(str(tools))
    module = importlib.import_module("update_compose_runtime")

    class Stack:
        def __init__(self):
            self.tag = "eva-compose:test"
            self.active = _BASE
            self.state = {svc: (svc, _BASE, "healthy") for svc in module._APPS}
            self.state.update(
                {svc: (svc, _BASE, "exited" if svc != "postgres" else "healthy") for svc in module._SUPPORT}
            )
            self.log = []
            self.fail = None

        def verify_config(self):
            pass

        def snapshot(self, service):
            return self.state[service]

        def ready(self):
            return True

        def switch_tag(self, before, after):
            assert self.active == before
            self.active = after
            self.log.append(("tag", before, after))

        def restart(self, service, _wait):
            self.log.append((service, self.active))
            if self.fail == service and self.active == _NEW:
                raise subprocess.CalledProcessError(1, ["fixture"])
            self.state[service] = (f"{service}-replacement", self.active, "healthy")

    stack = Stack()
    monkeypatch.setattr(module, "RuntimeProject", lambda _project: stack)
    monkeypatch.setattr(module, "image_id", lambda image: stack.active if image == stack.tag else image)
    monkeypatch.setattr(module, "persistence_manifest", lambda _image: "same-storage")
    monkeypatch.setattr(module, "project_lock", lambda _project: nullcontext())
    return module, stack


def test_rejects_storage_difference_before_any_container_replacement(stub, monkeypatch):
    module, stack = stub
    monkeypatch.setattr(module, "persistence_manifest", lambda image: image)
    with pytest.raises(module.UpdateBlocked, match="persistence"):
        module.update("test", _BASE, _NEW, 60)
    assert stack.log == [] and stack.active == _BASE


@pytest.mark.parametrize("failed, expected_restarts", [
    ("core", [("core", _NEW), ("core", _BASE)]),
    ("wizard", [("core", _NEW), ("wizard", _NEW), ("core", _BASE), ("wizard", _BASE)]),
])
def test_failed_start_recovers_only_touched_services(stub, failed, expected_restarts):
    module, stack = stub
    stack.fail = failed
    before = dict(stack.state)
    assert module.update("test", _BASE, _NEW, 60) == 1
    assert [entry for entry in stack.log if entry[0] != "tag"] == expected_restarts
    assert stack.active == _BASE
    assert all(stack.state[service] == before[service] for service in module._SUPPORT)


def test_success_changes_both_runtime_services_on_verified_candidate(stub):
    module, stack = stub
    assert module.update("test", _BASE, _NEW, 60) == 0
    assert stack.log == [("tag", _BASE, _NEW), ("core", _NEW), ("wizard", _NEW)]
    assert stack.active == _NEW


def test_does_not_replace_a_project_that_is_not_healthy(stub):
    module, stack = stub
    stack.state["core"] = ("core", _BASE, "exited")
    with pytest.raises(module.UpdateBlocked, match="not healthy"):
        module.update("test", _BASE, _NEW, 60)
    assert stack.log == [] and stack.active == _BASE


def test_restores_a_previous_ready_status_not_just_process_liveness(stub, monkeypatch):
    module, stack = stub
    monkeypatch.setattr(stack, "ready", lambda: stack.active == _BASE)
    assert module.update("test", _BASE, _NEW, 60) == 1
    assert stack.log == [("tag", _BASE, _NEW), ("core", _NEW), ("tag", _NEW, _BASE), ("core", _BASE)]


def test_tag_write_with_missing_reply_recovers_without_restarting(stub, monkeypatch):
    module, stack = stub
    switch = stack.switch_tag
    baseline_state = dict(stack.state)

    def switch_with_lost_receipt(before, after):
        switch(before, after)
        if after == _NEW:
            raise subprocess.TimeoutExpired(["fixture"], 1)

    monkeypatch.setattr(stack, "switch_tag", switch_with_lost_receipt)
    assert module.update("test", _BASE, _NEW, 60) == 1
    assert stack.log == [("tag", _BASE, _NEW), ("tag", _NEW, _BASE)]
    assert stack.active == _BASE and stack.state == baseline_state


def test_unexpected_tag_owner_is_not_overwritten(stub, monkeypatch):
    module, stack = stub
    outside = "sha256:" + "c" * 64
    switch = stack.switch_tag

    def switch_then_external_write(before, after):
        switch(before, after)
        stack.active = outside
        raise subprocess.TimeoutExpired(["fixture"], 1)

    monkeypatch.setattr(stack, "switch_tag", switch_then_external_write)
    with pytest.raises(module.UpdateBlocked, match="different image"):
        module.update("test", _BASE, _NEW, 60)
    assert stack.active == outside
    assert stack.log == [("tag", _BASE, _NEW)]


def test_controlled_interrupt_recovers_touched_runtime(stub, monkeypatch):
    module, stack = stub
    restart = stack.restart

    def interrupt_candidate(service, wait):
        restart(service, wait)
        if stack.active == _NEW:
            raise KeyboardInterrupt

    monkeypatch.setattr(stack, "restart", interrupt_candidate)
    assert module.update("test", _BASE, _NEW, 60) == 1
    assert stack.log == [("tag", _BASE, _NEW), ("core", _NEW), ("tag", _NEW, _BASE), ("core", _BASE)]

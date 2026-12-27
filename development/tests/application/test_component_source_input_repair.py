"""Invalid source selectors remain correctable within the existing task."""
import pytest
from eva.adapters.postgres.component_improvement_actions import ComponentImprovementActions
from eva.application.conversation import ConversationActionInputRejected, ConversationConflict


def test_invalid_resource_can_be_corrected_to_installed_source(tmp_path):
    source = tmp_path / "bootstrap"
    source.mkdir()
    (source / "camera_observer.py").write_text("VALUE = 1\n")
    adapter = ComponentImprovementActions.__new__(ComponentImprovementActions)
    adapter.root = tmp_path
    adapter.source_resolver = lambda *a, **k: pytest.fail("must not resolve an artifact")
    with pytest.raises(ConversationActionInputRejected) as caught:
        adapter._source("", resource_path="bootstrap/camera_observer.py")
    assert caught.value.fields == ("resource_path",)
    assert "omit resource_path" in caught.value.prompt
    result, binding = adapter._source("bootstrap/camera_observer.py", resource_path=None)
    assert result["content"] == "VALUE = 1\n"
    assert binding is None


def test_saved_reference_still_requires_existing_resolver():
    adapter = ComponentImprovementActions.__new__(ComponentImprovementActions)
    adapter.source_resolver = None
    with pytest.raises(ConversationConflict, match="route unavailable"):
        adapter._source("procedure-reference:" + "a" * 64, resource_path="scripts/read.py")


def test_installed_read_keeps_path_boundary(tmp_path):
    adapter = ComponentImprovementActions.__new__(ComponentImprovementActions)
    adapter.root = tmp_path
    with pytest.raises(ValueError, match="relative"):
        adapter._source("../outside.py")


@pytest.mark.parametrize("resource", [None, ""])
def test_execute_uses_normalized_optional_selectors(tmp_path, resource):
    from tests.application.test_scoped_component_evaluation_actions import adapter
    from eva.adapters.postgres.component_improvement_actions import READ
    from eva.application.conversation import ConversationActionCall
    component, checks, _ = adapter()
    component.action_names = (READ,)
    component.root = tmp_path
    component.evaluator = None
    component._source = ComponentImprovementActions._source.__get__(component)
    (tmp_path / "example.py").write_text("VALUE = 1\n")
    call = ConversationActionCall("read", READ,
        {"path": "example.py", "resource_path": resource, "start_line": None})
    result = component.execute(component.source, call, step_index=3)
    assert result.call == call
    assert result.output["operation_result"]["content"] == "VALUE = 1\n"
    assert component.execute(component.source, call, step_index=3) == result
    assert sum(kind == "dispatch" for kind, turn in checks) == 1


def test_absent_runtime_source_is_correctable_without_claiming_module_absent(tmp_path):
    component = ComponentImprovementActions.__new__(ComponentImprovementActions)
    component.root = tmp_path
    with pytest.raises(ConversationActionInputRejected) as error:
        component._source("bootstrap/not_installed.py")
    assert error.value.fields == ("path",)
    listing, _ = component._source("")
    assert listing["kind"] == "directory"


@pytest.mark.parametrize("path", ["manual.txt", "large.py", "sample.py/file.py"])
def test_unsuitable_source_can_be_corrected_in_same_step(tmp_path, path):
    from tests.application.test_scoped_component_evaluation_actions import adapter
    from eva.adapters.postgres.component_improvement_actions import READ
    from eva.application.conversation import ConversationActionCall
    component, _, _ = adapter()
    component.action_names = (READ,)
    component.root = tmp_path
    component.evaluator = None
    component._source = ComponentImprovementActions._source.__get__(component)
    (tmp_path / "sample.py").write_text("VALUE = 1\n")
    (tmp_path / "manual.txt").write_text("private placeholder")
    (tmp_path / "large.py").write_bytes(b"x" * 1_048_577)
    with pytest.raises(ConversationActionInputRejected) as refused:
        component.execute(component.source, ConversationActionCall("bad", READ, {"path": path}), step_index=1)
    assert refused.value.fields == ("path",)
    assert "private placeholder" not in refused.value.prompt
    assert component.pending(component.source, step_index=1) is None
    listing, _ = component._source("")
    assert [entry["path"] for entry in listing["entries"]] == ["sample.py"]
    read = ConversationActionCall("read", READ, {"path": "sample.py"})
    receipt = component.execute(component.source, read, step_index=1)
    assert receipt.output["operation_result"]["content"] == "VALUE = 1\n"
    assert component.pending(component.source, step_index=1) == receipt


def test_malformed_draft_is_rejected_before_assessment():
    from tests.application.test_scoped_component_evaluation_actions import adapter
    from eva.adapters.postgres.component_improvement_actions import EVALUATE
    from eva.application.conversation import ConversationActionCall
    component, _, calls = adapter()
    event = component.timeline.events(component._thread(2))[0]
    data = event.payload["data"]
    assert isinstance(data, dict)
    output = data["output"]
    assert isinstance(output, dict)
    output["operation_result"] = "invalid"
    with pytest.raises(ConversationConflict, match="must be an object"):
        component.execute(component.source, ConversationActionCall("evaluate", EVALUATE, {"draft_step": 2}), step_index=3)
    assert not calls


def test_active_source_binds_listing_read_draft_and_repair_observation(tmp_path, monkeypatch):
    from hashlib import sha256
    from eva.application import component_improvements as ci
    from eva.application.self_repair import RepairObservation
    from eva.operations import aide2_source

    base, live = tmp_path / "base", tmp_path / "active"
    for folder in (base, live):
        (folder / "application").mkdir(parents=True)
    name = "application/feature.py"
    (base / name).write_text("VALUE = 1\n")
    (live / name).write_text("VALUE = 2\n")
    extra = "application/new.py"
    (live / extra).write_text("EXTRA = 1\n")
    monkeypatch.setattr(ci, "_INSTALLED_ROOT", base)
    monkeypatch.setattr(aide2_source, "ACTIVE_SOURCES", {name: live / name, extra: live / extra})
    assert [entry["path"] for entry in ci.read_component(base, "application")["entries"]] == [name, extra]
    expected = sha256((live / name).read_bytes()).hexdigest()
    assert ci.read_component(base, name)["source_sha256"] == expected
    assert ci.read_component(base, extra)["content"] == "EXTRA = 1\n"
    args = dict(path=name, source_sha256=expected, old_text="VALUE = 2", new_text="VALUE = 3",
                problem="fixture", expected_gain="fixture", verification_plan="fixture")
    assert ci.draft_component(base, args)["candidate_content"] == "VALUE = 3\n"
    for origin in (base, live):
        with pytest.raises(RuntimeError) as caught:
            exec(compile("raise RuntimeError()", str(origin / name), "exec"), {})
        observed = RepairObservation.from_error(caught.value, source_root=base)
        assert observed.frames[-1][0] == name and observed.frames[-1][2] == expected
    (live / name).write_text("VALUE = 4\n")
    with pytest.raises(ValueError, match="changed"):
        ci.draft_component(base, args)
    (live / name).unlink()
    with pytest.raises(FileNotFoundError):
        ci.read_component(base, name)
    assert [entry["path"] for entry in ci.read_component(base, "application")["entries"]] == [extra]
    (live / name).symlink_to(base / name)
    with pytest.raises(ValueError, match="symbolic"):
        ci.read_component(base, name)


def test_follow_directory_without_repeating_the_first_page(tmp_path):
    from eva.application.component_improvements import read_component
    for i in range(101):
        (tmp_path / f"part{i:03d}.py").touch()
    first = read_component(tmp_path, "")
    assert first["truncated"] and len(first["entries"]) == 100
    last = read_component(tmp_path, "", start_line=first["next_line"])
    assert not last["truncated"] and last["next_line"] is None
    assert last["entries"] == [{"path": "part100.py", "kind": "python"}]

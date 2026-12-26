from pathlib import Path
from types import SimpleNamespace
import re
import shutil

from eva.bootstrap.household_release import _release_id


def test_installed_sources_and_verified_overrides_split_observation_windows(tmp_path: Path):
    provider = SimpleNamespace(worker_program_sha256="a" * 64, engine_release_sha256="b" * 64)
    root = tmp_path / "package"
    root.mkdir()
    module = root / "operation.py"
    module.write_text("status = 1")
    first = _release_id(root, provider, None)
    assert re.fullmatch("rel-[a-f0-9]{16}-b{16}", first)
    assert first == _release_id(shutil.copytree(root, tmp_path / "other"), provider, None)
    (root / "log.txt").write_text("runtime log")
    module.touch()
    assert first == _release_id(root, provider, None)
    module.write_text("status = 2")
    second = _release_id(root, provider, None)
    assert second != first
    loader = tmp_path / "sitecustomize.py"
    loader.write_text("# loader")
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"revision":1}')
    third = _release_id(root, provider, loader)
    assert third != second
    manifest.write_text('{"revision":2}')
    assert _release_id(root, provider, loader) != third


def test_partial_local_loader_and_linked_code_are_included(tmp_path, monkeypatch):
    import sys
    import eva
    from eva.bootstrap.household_release import household_release_id

    package = tmp_path / "package"
    package.mkdir()
    target = tmp_path / "linked.py"
    target.write_text("status = 1")
    (package / "code.py").symlink_to(target)
    monkeypatch.setattr(eva, "__path__", [str(package)])
    provider = SimpleNamespace(worker_program_sha256="a" * 64, engine_release_sha256="b" * 64)
    loader = tmp_path / "sitecustomize.py"
    loader.write_text("# active")
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"revision":1}')
    finder = type("PatchFinder", (), {"__module__": "sitecustomize"})
    monkeypatch.setitem(sys.modules, "sitecustomize", SimpleNamespace(__file__=str(loader)))
    monkeypatch.setattr(sys, "meta_path", [*sys.meta_path, finder()])
    first = household_release_id(provider)
    target.write_text("status = 2")
    second = household_release_id(provider)
    assert first != second
    manifest.write_text('{"revision":2}')
    assert household_release_id(provider) != second

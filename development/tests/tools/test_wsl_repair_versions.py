"""Missing or outdated repair code must not pass the offline release check."""
from pathlib import Path
from runpy import run_path


differences = run_path(str(Path(__file__).resolve().parents[2] / "tools/check_wsl_repair_versions.py"))["differences"]


def test_repair_evaluator_and_replay_are_checked_on_both_hosts(tmp_path):
    source, core, host = [tmp_path / name for name in ("source", "core", "host")]
    for folder in (source, core, host):
        folder.mkdir()
        (folder / "runtime_repair_evaluation.py").write_text("current")
    for folder, name in ((host, "wsl_repair_image.py"), (core, "runtime_repair_application.py")):
        (source / name).write_text("current")
        (folder / name).write_text("current")
    assert differences(core, host, source=source) == []
    (host / "runtime_repair_evaluation.py").write_text("old")
    (core / "runtime_repair_application.py").unlink()
    assert differences(core, host, source=source) == [
        "core runtime_repair_application.py unavailable", "host runtime_repair_evaluation.py differs",
    ]

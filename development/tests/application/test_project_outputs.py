from datetime import datetime, UTC, timedelta
import os

from eva.adapters.connectors.project_outputs import project_outputs


def test_only_regular_visible_finished_outputs_count(tmp_path):
    folder = tmp_path / "outputs"
    folder.mkdir()
    project = dict(path=str(folder), name="Schilderij", kind="outputs", project_id="demo")
    other = tmp_path / "private"
    other.write_text("private")
    (folder / "link").symlink_to(other)
    (folder / ".partial").write_bytes(b"partial")
    (folder / "zero").touch()
    (folder / "nested").mkdir()
    now = datetime.now(UTC)
    empty = project_outputs(project, now)
    assert empty["output_count"] == 0 and empty["last_change"] is None
    item = folder / "private-name"
    item.write_bytes(b"an output")
    for days in (0, 15):
        stamp = int((now - timedelta(days=days)).timestamp())
        os.utime(item, (stamp, stamp))
        row = project_outputs(project, now)
        assert row["output_count"] == 1 and row["status"] == ("stale" if days else "recent")
        assert "private" not in repr(row) and "path" not in row and not row["is_execution_permission"]
    assert project_outputs(project, now - timedelta(days=16)) is None
    alias = tmp_path / "alias"
    alias.symlink_to(folder)
    for path in (alias, "/", "relative", other, tmp_path / "missing"):
        assert project_outputs(dict(project, path=str(path)), now) is None
    for index in range(129):
        (folder / str(index)).touch()
    assert project_outputs(project, now) is None

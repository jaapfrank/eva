"""No database, cgroup or root permissions required."""
import errno
import os

import pytest

from tools import reclaim_postgres_cache as cache


@pytest.fixture
def scope(tmp_path, monkeypatch):
    (tmp_path / "memory.current").write_text(str(640 << 20))
    (tmp_path / "memory.swap.current").write_text("0")
    (tmp_path / "memory.stat").write_text(
        "file 536870912\nshmem 67108864\nfile_mapped 83886080\nfile_dirty 8388608\nfile_writeback 8388608\n")
    monkeypatch.setattr(cache, "target", lambda: ("a" * 64, tmp_path))
    monkeypatch.setattr(cache, "docker", lambda *args: "t")
    return tmp_path


@pytest.mark.skipif(os.name != "posix", reason="Linux cgroup file descriptor")
def test_reclaim_discounts_shared_buffers_mappings_and_writes(scope):
    cache.run(False)
    assert not (scope / "memory.reclaim").exists()
    (scope / "memory.reclaim").touch()
    cache.run(True)
    assert (scope / "memory.reclaim").read_text() == "224M swappiness=0\n"
    assert not (scope / "memory.high").exists()


@pytest.mark.parametrize("file_mib,swap,expected", [(100, 0, 0), (350, 0, 0), (512, 1, 0), (4096, 0, 320)])
def test_reserve_and_cap(scope, file_mib, swap, expected):
    path = scope / "memory.stat"
    path.write_text(path.read_text().replace("536870912", str(file_mib << 20)))
    (scope / "memory.swap.current").write_text(str(swap))
    assert cache.sample(scope)[2] == expected


@pytest.mark.parametrize("answer", ["f", "", "t\nt", "t"])
def test_busy_unreadable_or_replaced_database(scope, monkeypatch, answer):
    targets = iter([("a" * 64, scope), ("b" * 64, scope)])
    monkeypatch.setattr(cache, "target", lambda: next(targets))
    monkeypatch.setattr(cache, "docker", lambda *args: answer)
    with pytest.raises(RuntimeError):
        cache.run(True)
    assert not (scope / "memory.reclaim").exists()


@pytest.mark.parametrize("row", ["healthy other postgres", "unhealthy eva2-local postgres", "healthy eva2-local worker"])
def test_wrong_container_is_never_used(monkeypatch, row):
    monkeypatch.setattr(cache, "docker", lambda *args: "a" * 64 + " /eva2-local-postgres " + row + " 123")
    with pytest.raises(RuntimeError, match="identity"):
        cache.target()


@pytest.mark.skipif(os.name != "posix", reason="Linux cgroup file descriptor")
@pytest.mark.parametrize("partial", [True, False])
def test_partial_reclaim_is_not_repeated(scope, monkeypatch, partial):
    attempts = []
    (scope / "memory.reclaim").touch()

    def write_once(fd, data):
        attempts.append((fd, data))
        if partial:
            raise OSError(errno.EAGAIN, "partial")
        return 2

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", write_once)
        if partial:
            cache.run(True)
        else:
            with pytest.raises(RuntimeError, match="short"):
                cache.run(True)
    attempt, = attempts
    assert attempt[1] == b"224M swappiness=0\n"
    with pytest.raises(OSError):
        os.fstat(attempt[0])


@pytest.fixture
def local_units(scope, monkeypatch):
    proc = scope / "proc"
    monkeypatch.setattr(cache, "_SYSTEM", scope)
    monkeypatch.setattr(cache, "_PROC", proc)
    group = scope / ("docker-" + "c"*64 + ".scope")
    group.mkdir()
    monkeypatch.setattr(cache, "docker", lambda *args:
        f"{'c'*64} /eva2-local-hindsight healthy eva2-local hindsight 4" if args[0] == "inspect" else "t")
    (scope / "memory.current").write_text(str(640 << 20))
    with (scope / "memory.stat").open("a") as stream:
        stream.write("inactive_file 52428800\n")
    for i, size in enumerate((400, 400, 300, 1, 860, 80), start=1):
        unit = scope / (cache._UNITS[i-1] + ".service") if i <= 3 else group
        unit.mkdir(exist_ok=True)
        with (unit / "cgroup.procs").open("a") as stream:
            stream.write(f"{i}\n")
        d = proc / str(i)
        d.mkdir(parents=True)
        (d / "comm").write_text("hindsight-api" if i == 5 else "other")
        (d / "status").write_text(f"VmRSS:  {size * 1024} kB\n")
        (d / "cgroup").write_text(f"0::/system.slice/{unit.name}\n")
    return proc


@pytest.mark.skipif(os.name != "posix", reason="Linux cgroup file descriptor")
def test_only_idle_and_above_threshold(scope, local_units, monkeypatch):
    request = scope / "memory.reclaim"
    request.touch()
    cache.run(False, if_needed=True)
    assert request.read_bytes() == b""
    current = scope / "memory.current"
    current.write_text(str((640 << 20) - 1))
    cache.run(True, if_needed=True)
    assert request.read_bytes() == b""
    current.write_text(str(640 << 20))
    original = cache.docker
    with monkeypatch.context() as patch:
        patch.setattr(cache, "docker", lambda *args: "f" if args[0] == "exec" else original(*args))
        cache.run(True, if_needed=True)
        assert request.read_bytes() == b""
    cache.run(True, if_needed=True)
    assert request.read_text() == "174M swappiness=0\n"


@pytest.mark.parametrize("file", ["1/cgroup", "2/status", "4/cgroup", "5/comm", "5/cgroup", "5/status"])
def test_missing_or_changed_process_never_reclaims(scope, local_units, file):
    (local_units / file).write_text("changed")
    with pytest.raises(RuntimeError):
        cache.run(True, if_needed=True)
    assert not (scope / "memory.reclaim").exists()


@pytest.mark.parametrize("value", ["", "1\n2", "../other"])
def test_service_not_stable(scope, local_units, value):
    (scope / "eva2-local-core.service" / "cgroup.procs").write_text(value)
    with pytest.raises(RuntimeError):
        cache.run(True, if_needed=True)
    assert not (scope / "memory.reclaim").exists()


def test_only_inactive_file_cache_is_ignored(scope, local_units):
    stats = scope / "memory.stat"
    stats.write_text(stats.read_text().replace("inactive_file 52428800", "inactive_file 369098752"))
    (local_units / "1/status").write_text("VmRSS: 800000 kB\n")
    assert cache.pressure(scope)
    cache.run(True, if_needed=True)
    assert not (scope / "memory.reclaim").exists()


def test_pressure_must_persist_until_recheck(scope, local_units, monkeypatch):
    checks = iter((True, False))
    monkeypatch.setattr(cache, "pressure", lambda _: next(checks))
    cache.run(True, if_needed=True)
    assert not (scope / "memory.reclaim").exists()


def _wizard_helper(scope, proc, parent="3"):
    group = scope / "eva2-appliance-wizard.service"
    (group / "cgroup.procs").write_text("7\n3\n")
    (proc / "3/status").write_text("PPid:\t1\nVmRSS: 307200 kB\n")
    child = proc / "7"
    child.mkdir()
    (child / "comm").write_text("codex\n")
    (child / "status").write_text(f"State:\tS (sleeping)\nPPid:\t{parent}\nVmRSS: 133120 kB\n")
    (child / "cgroup").write_text("0::/system.slice/" + group.name + "\n")
    for tid in ("7", "8"):
        task = child / "task" / tid
        task.mkdir(parents=True)
        (task / "status").write_text("State:\tS (sleeping)\n")
    return group


def test_running_helper_is_counted_once_and_busy_guard_remains(scope, local_units, monkeypatch):
    group = _wizard_helper(scope, local_units)
    assert cache._rss(group) == 430 << 20
    (scope / "memory.current").write_text(str(540 << 20))
    assert cache.pressure(scope)
    original = cache.docker
    monkeypatch.setattr(cache, "docker", lambda *args: "f" if args[0] == "exec" else original(*args))
    cache.run(True, if_needed=True)
    assert not (scope / "memory.reclaim").exists()


@pytest.mark.parametrize("parent", ["1", "99", "7"])
def test_foreign_or_unattached_process_never_reclaims(scope, local_units, parent):
    _wizard_helper(scope, local_units, parent)
    with pytest.raises(RuntimeError, match="process tree"):
        cache.run(True, if_needed=True)
    assert not (scope / "memory.reclaim").exists()


def test_helper_membership_is_rechecked(scope, local_units, monkeypatch):
    group = _wizard_helper(scope, local_units)
    original = cache.Path.read_text

    def read(path, *args, **kwargs):
        if path == local_units / "7/status":
            (group / "cgroup.procs").write_text("3\n")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(cache.Path, "read_text", read)
    with pytest.raises(RuntimeError, match="processes changed"):
        cache.run(True, if_needed=True)
    assert not (scope / "memory.reclaim").exists()


def test_unrecognized_or_running_helper_never_reclaims(scope, local_units):
    _wizard_helper(scope, local_units)
    (local_units / "7/comm").write_text("other")
    with pytest.raises(RuntimeError, match="wizard helper"):
        cache.run(True, if_needed=True)
    (local_units / "7/comm").write_text("codex")
    (local_units / "7/task/8/status").write_text("State:\tR (running)\nPPid:\t3\nVmRSS: 133120 kB\n")
    cache.run(True, if_needed=True)
    assert not (scope / "memory.reclaim").exists()


def test_parallel_helpers_defer_reclaim_until_single_helper_remains(scope, local_units, capsys):
    import shutil

    group = _wizard_helper(scope, local_units)
    shutil.copytree(local_units / "7", local_units / "9")
    members = group / "cgroup.procs"
    members.write_text("9\n3\n7\n")
    (scope / "memory.current").write_text(str(540 << 20))
    cache.run(True, if_needed=True)
    assert "helper busy, skipped" in capsys.readouterr().out
    assert not (scope / "memory.reclaim").exists()
    (local_units / "9/comm").write_text("unexpected")
    with pytest.raises(RuntimeError, match="wizard helper"):
        cache.run(True, if_needed=True)
    assert not (scope / "memory.reclaim").exists()
    members.write_text("7\n3\n")
    assert cache.pressure(scope)


@pytest.mark.parametrize("with_codex", [False, True])
def test_wizard_python_child_defers_reclaim_even_when_sleeping(scope, local_units, capsys, with_codex):
    import shutil

    group = _wizard_helper(scope, local_units)
    (local_units / "3/exe").touch()
    (local_units / "7/comm").write_text("python\n")
    os.link(local_units / "3/exe", local_units / "7/exe")
    if with_codex:
        shutil.copytree(local_units / "7", local_units / "9")
        (local_units / "9/comm").write_text("codex\n")
        (group / "cgroup.procs").write_text("9\n3\n7\n")
    cache.run(True, if_needed=True)
    assert "helper busy, skipped" in capsys.readouterr().out
    assert not (scope / "memory.reclaim").exists()

    # An unrelated executable cannot opt into the busy path by changing its name.
    (local_units / "7/exe").unlink()
    (local_units / "7/exe").touch()
    with pytest.raises(RuntimeError, match="wizard helper"):
        cache.run(True, if_needed=True)
    assert not (scope / "memory.reclaim").exists()


def test_departed_python_child_defers_without_masking_a_missing_executable(scope, local_units, capsys, monkeypatch):
    group = _wizard_helper(scope, local_units)
    (local_units / "7/comm").write_text("python3.12\n")
    (local_units / "3/exe").touch()
    with pytest.raises(FileNotFoundError):
        cache.run(True, if_needed=True)
    assert not (scope / "memory.reclaim").exists()
    assert "helper busy" not in capsys.readouterr().out

    original = cache.Path.samefile

    def depart(path, other):
        (group / "cgroup.procs").write_text("3\n")
        return original(path, other)

    monkeypatch.setattr(cache.Path, "samefile", depart)
    cache.run(True, if_needed=True)
    assert "helper busy, skipped" in capsys.readouterr().out
    assert not (scope / "memory.reclaim").exists()


def test_native_worker_running_executor_is_busy(scope, local_units):
    group = scope / "eva2-local-worker.service"
    (group / "cgroup.procs").write_text("2\n7\n")
    (local_units / "2/comm").write_text("eva-worker-rs\n")
    (local_units / "2/status").write_text("PPid:\t1\nVmRSS: 1800 kB\n")
    child = local_units / "7"
    child.mkdir()
    (child / "status").write_text("PPid:\t2\nVmRSS: 152000 kB\n")
    (child / "cgroup").write_text("0::/system.slice/" + group.name + "\n")
    assert not cache.pressure(scope)
    (local_units / "2/comm").write_text("other\n")
    with pytest.raises(RuntimeError, match="unexpected service helper"):
        cache.pressure(scope)


def test_native_timer_uses_the_same_read_only_gate():
    query = cache.Path(__file__).resolve().parents[3] / "native/eva-edge-rs/src/idle.sql"
    assert query.read_text() == cache._IDLE_QUERY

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

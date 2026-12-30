"""A request may retain a tokenizer beyond idle expiry without pinning a second copy."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from types import SimpleNamespace
import weakref

import pytest

from eva.adapters import local_tokenizer as local


def test_overlapping_bursts_share_only_live_verified_tables(monkeypatch):
    timers, built, checked = [], [], []

    class Timer:
        def __init__(self, _delay, callback):
            self.callback = callback

        def start(self):
            timers.append(self.callback)

    def construct(data, count, _pattern):
        built.append((data, count))
        return object()

    monkeypatch.setattr(local, "native_text", lambda: SimpleNamespace(Vocabulary=construct))
    monkeypatch.setattr(local, "Timer", Timer)
    now = 0.0
    monkeypatch.setattr(local, "monotonic", lambda: now)
    data = b"synthetic"

    @local.idle_tokenizer
    def load():
        checked.append(data)
        if data != b"synthetic":
            raise ValueError("changed data")
        return local.from_verified_bytes(data, name="o200k_base", verified_sha256=sha256(data).hexdigest())

    active = load()
    now += local.IDLE_SECONDS
    timers.pop()()
    data = b"changed"
    with pytest.raises(ValueError, match="changed data"):
        load()
    data = b"synthetic"
    with ThreadPoolExecutor(max_workers=8) as pool:
        copies = list(pool.map(lambda _: load(), range(32)))
    assert all(value is active for value in copies)
    assert checked == [data, b"changed", data]
    assert built == [(data, 199998)]
    assert len(timers) == 1
    ref = weakref.ref(active)
    del active, copies
    now += local.IDLE_SECONDS
    timers.pop()()
    assert ref() is None
    load()
    assert built == [(data, 199998)] * 2


def test_verified_bytes_are_scoped_by_vocabulary_and_digest(monkeypatch):
    monkeypatch.setattr(local, "native_text", lambda: SimpleNamespace(Vocabulary=lambda *_: object()))

    def get(data, name):
        return local.from_verified_bytes(data, name=name, verified_sha256=sha256(data).hexdigest())

    with ThreadPoolExecutor(max_workers=4) as pool:
        copies = list(pool.map(lambda _: get(b"one", "o200k_base"), range(16)))
    assert all(value is copies[0] for value in copies)
    assert get(b"two", "o200k_base") is not copies[0]
    assert get(b"one", "cl100k_base") is not copies[0]

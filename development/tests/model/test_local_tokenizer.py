from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
import weakref

import pytest
import tiktoken
import tiktoken.load

from eva.adapters import local_tokenizer
from eva.adapters.model.pydantic_conversation import ConversationModelError, _input_tokenizer
from eva.adapters.projection.hindsight import HindsightProjectionProtocolError, _recall_tokenizer


def test_parallel_use_extends_one_timer_and_preserves_live_references(monkeypatch: pytest.MonkeyPatch) -> None:
    timers: list[Any] = []
    now = 0.0

    class Timer:
        daemon = False

        def __init__(self, delay: float, callback: Any):
            self.delay = delay
            self.callback = callback

        def start(self) -> None:
            assert self.daemon
            timers.append(self)

    class Vocabulary:
        pass

    monkeypatch.setattr(local_tokenizer, "Timer", Timer)
    monkeypatch.setattr(local_tokenizer, "monotonic", lambda: now)
    acquire = local_tokenizer.idle_tokenizer(Vocabulary)
    with ThreadPoolExecutor(max_workers=8) as pool:
        copies = list(pool.map(lambda _: acquire(), range(32)))
    ref = weakref.ref(copies[0])
    assert all(v is ref() for v in copies)
    assert len(timers) == 1
    now = 45.0
    assert acquire() is ref()
    now = 60.0
    timers.pop().callback()
    assert len(timers) == 1 and timers[0].delay == 45.0
    now = 105.0
    timers.pop().callback()
    assert not timers
    assert ref() is copies[0] and acquire() is not ref()
    del copies
    assert ref() is None


@pytest.mark.parametrize(("acquire", "name", "error"), [
    (_input_tokenizer, "o200k_base", ConversationModelError),
    (_recall_tokenizer, "cl100k_base", HindsightProjectionProtocolError),
])
def test_local_encoding_matches_registry_and_rechecks_data(
    acquire: Any, name: str, error: type[Exception], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    def forbid_download(*args: Any, **kwargs: Any) -> None:
        pytest.fail("unexpected tokenizer download")

    monkeypatch.setattr(tiktoken.load, "read_file", forbid_download)
    cache = Path(__file__).resolve().parents[3] / "src/eva/adapters/model/tokenizer_data"
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(cache))
    local = acquire()
    reference = tiktoken.get_encoding(name)
    assert reference is not local
    assert (reference._pat_str, reference._special_tokens, reference._mergeable_ranks) == (
        local._pat_str, local._special_tokens, local._mergeable_ranks,
    )
    assert acquire() is local
    for sample in ["", "👋 Hé, hoe gaat het?\n", "<|endoftext|>", "東京 " * 502]:
        expected = reference.encode_ordinary(sample)
        assert local.encode_ordinary(sample) == expected
        assert local.encode(sample, disallowed_special=()) == expected
        assert local.decode_bytes(expected) == sample.encode()
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path))
    with pytest.raises(error):
        acquire.__wrapped__()

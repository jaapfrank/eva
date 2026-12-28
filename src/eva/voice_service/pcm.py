"""One PCM implementation for media, wake and the isolated display reader."""
from functools import cache
from importlib import import_module


@cache
def _native():
    # The reader runs with -I and only admits its own site-packages.
    module = import_module("eva_text_rs")
    if getattr(module, "SPEECH_PCM_VERSION", None) != 1:
        raise ImportError("Install the matching Eva PCM runtime")
    return module


def peak_s16le(pcm: bytes) -> int:
    return _native().pcm_peak(pcm)


def native_cadence(pcm: bytes, limit: int, state: tuple[int, int, int, int]):
    if len(pcm) % 2 or not all(isinstance(n, int) and 0 <= n < 2**64 for n in (limit, *state)):
        return None
    return _native().pcm_cadence(pcm, limit, state)

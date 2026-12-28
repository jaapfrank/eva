"""PCM16 little-endian DSP shared by the wall and media relay.

Only immutable, whole samples cross ctypes. Older installations and media-only
images can still play speech without the optional native library.
"""
from __future__ import annotations

import ctypes
from functools import cache
from struct import iter_unpack

_MAX_BYTES = 8 * 1024 * 1024


@cache
def _native():
    # Load independently from the appliance. The isolated reader has no
    # package path and must never search its cwd or environment for code.
    path = "/usr/local/lib/eva2/libeva_native_rs.so"
    if __package__:
        import os
        override = os.environ.get("EVA_NATIVE_RS_LIB", "").strip()
        if os.path.isabs(override):
            path = override
    try:
        lib = ctypes.CDLL(path)
        peak, cadence = lib.eva_pcm_peak_v1, lib.eva_pcm_cadence_v1
    except (AttributeError, OSError):
        return None
    source = [ctypes.c_char_p, ctypes.c_size_t]
    dest = ctypes.POINTER(ctypes.c_char)
    peak.argtypes, peak.restype = source, ctypes.c_int32
    cadence.argtypes = [*source, ctypes.c_uint64, ctypes.POINTER(ctypes.c_uint64), dest]
    cadence.restype = ctypes.c_ssize_t
    return lib


def peak_s16le(pcm: bytes) -> int:
    """Return the absolute peak of all whole PCM samples."""
    size = len(pcm) & ~1
    if not size:
        return 0
    lib = _native()
    if lib is not None and size <= _MAX_BYTES:
        peak = lib.eva_pcm_peak_v1(pcm, size)
        if 0 <= peak <= 32768:
            return peak
    return max(abs(value) for value, in iter_unpack("<h", memoryview(pcm)[:size]))


def native_cadence(pcm: bytes, limit: int, state: tuple[int, int, int, int]):
    lib = _native()
    if (lib is None or len(pcm) > _MAX_BYTES or len(pcm) % 2
            or not all(isinstance(n, int) and 0 <= n < 2**64 for n in (limit, *state))):
        return None
    counters = (ctypes.c_uint64 * 4)(*state)
    output = ctypes.create_string_buffer(len(pcm))
    n = lib.eva_pcm_cadence_v1(pcm, len(pcm), limit, counters, output)
    if not 0 <= n <= len(pcm) or n % 2:
        return None
    return output[:n], tuple(counters)

"""Optional zero-GIL `ctypes` bridge to `libeva_native_rs` (`native/eva-native-rs`, #14).

Automatically loads the compiled Rust shared library when present (e.g.
`/usr/local/lib/eva2/libeva_native_rs.so` on WSL/Linux or `EVA_NATIVE_RS_LIB`) and
falls back cleanly to pure Python when absent (e.g. Windows dev machines without a
compiled `.dll`).
"""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import threading
from typing import Sequence

_LOAD_LOCK = threading.Lock()
_LOADED_ATTEMPTED = False
_NATIVE_LIB: ctypes.CDLL | None = None


def _candidate_library_paths() -> list[Path]:
    env_override = os.environ.get("EVA_NATIVE_RS_LIB", "").strip()
    cands: list[Path] = []
    if env_override:
        cands.append(Path(env_override))
    cands.extend(
        [
            Path("/usr/local/lib/eva2/libeva_native_rs.so"),
            Path("/usr/local/lib/libeva_native_rs.so"),
            Path("/tmp/eva-cargo-target/release/libeva_native_rs.so"),
            Path(__file__).resolve().parents[3] / "native" / "target" / "release" / "libeva_native_rs.so",
            Path(__file__).resolve().parents[3] / "native" / "target" / "release" / "eva_native_rs.dll",
        ]
    )
    return cands


def get_native_rust_lib() -> ctypes.CDLL | None:
    global _LOADED_ATTEMPTED, _NATIVE_LIB
    if _LOADED_ATTEMPTED:
        return _NATIVE_LIB
    with _LOAD_LOCK:
        if _LOADED_ATTEMPTED:
            return _NATIVE_LIB
        _LOADED_ATTEMPTED = True
        for path in _candidate_library_paths():
            if not path.is_file():
                continue
            try:
                lib = ctypes.CDLL(str(path))
                lib.eva_pcm_normalize_16k_mono.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_size_t,
                    ctypes.c_uint32,
                    ctypes.c_uint32,
                    ctypes.c_uint32,
                    ctypes.c_char_p,
                    ctypes.c_size_t,
                ]
                lib.eva_pcm_normalize_16k_mono.restype = ctypes.c_ssize_t

                lib.eva_cosine_similarity_f64.argtypes = [
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.c_size_t,
                ]
                lib.eva_cosine_similarity_f64.restype = ctypes.c_double

                lib.eva_fft_power_512.argtypes = [
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.POINTER(ctypes.c_double),
                ]
                lib.eva_fft_power_512.restype = ctypes.c_int32

                _NATIVE_LIB = lib
                return _NATIVE_LIB
            except OSError:
                continue
        return None


def native_pcm_normalize_16k_mono(
    raw_pcm: bytes,
    *,
    sample_rate: int = 16000,
    width: int = 2,
    channels: int = 1,
) -> bytes | None:
    lib = get_native_rust_lib()
    if lib is None:
        return None
    if not raw_pcm:
        return b""
    ratio = max(1.0, 16000.0 / float(max(1, sample_rate)))
    est_cap = int(len(raw_pcm) * ratio * 2.0) + 64
    out_buf = ctypes.create_string_buffer(est_cap)
    n = int(
        lib.eva_pcm_normalize_16k_mono(
            raw_pcm,
            len(raw_pcm),
            int(max(1, sample_rate)),
            int(max(1, width)),
            int(max(1, channels)),
            out_buf,
            est_cap,
        )
    )
    if n < 0:
        needed = -n
        if needed <= 16 or needed > 32_000_000:
            return None
        out_buf = ctypes.create_string_buffer(needed)
        n = int(
            lib.eva_pcm_normalize_16k_mono(
                raw_pcm,
                len(raw_pcm),
                int(max(1, sample_rate)),
                int(max(1, width)),
                int(max(1, channels)),
                out_buf,
                needed,
            )
        )
    if n < 0:
        return None
    return out_buf.raw[:n]


def native_fft_power_512(windowed: Sequence[float]) -> list[float] | None:
    lib = get_native_rust_lib()
    if lib is None or len(windowed) != 512:
        return None
    in_arr = (ctypes.c_double * 512)(*windowed)
    out_arr = (ctypes.c_double * 257)()
    rc = int(lib.eva_fft_power_512(in_arr, out_arr))
    if rc != 0:
        return None
    return list(out_arr)


def native_cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float | None:
    lib = get_native_rust_lib()
    n = len(a)
    if lib is None or n == 0 or n != len(b):
        return None
    arr_a = (ctypes.c_double * n)(*a)
    arr_b = (ctypes.c_double * n)(*b)
    return float(lib.eva_cosine_similarity_f64(arr_a, arr_b, n))

"""Optional zero-GIL `ctypes` bridge to `libeva_native_rs` (`native/eva-native-rs`, #14, #281).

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
_POLICY_ABI_READY = False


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


def _bind_policy_symbols(lib: ctypes.CDLL) -> bool:
    required = (
        "eva_policy_decide_access",
        "eva_policy_decide_background_budget",
        "eva_policy_classify_ha_domain",
        "eva_policy_decide_smart_home",
        "eva_policy_decide_cloud_failover",
    )
    if any(getattr(lib, sym, None) is None for sym in required):
        return False

    lib.eva_policy_decide_access.argtypes = [
        ctypes.c_uint8,
        ctypes.c_uint64,
        ctypes.c_uint8,
        ctypes.c_uint8,
        ctypes.c_uint8,
        ctypes.c_uint64,
    ]
    lib.eva_policy_decide_access.restype = ctypes.c_int32

    lib.eva_policy_decide_background_budget.argtypes = [
        ctypes.c_uint64,
        ctypes.c_uint64,
        ctypes.c_uint64,
        ctypes.c_uint64,
        ctypes.c_uint64,
        ctypes.c_uint64,
        ctypes.c_uint64,
        ctypes.c_uint8,
    ]
    lib.eva_policy_decide_background_budget.restype = ctypes.c_int32

    lib.eva_policy_classify_ha_domain.argtypes = [
        ctypes.c_char_p,
        ctypes.c_size_t,
    ]
    lib.eva_policy_classify_ha_domain.restype = ctypes.c_int32

    lib.eva_policy_decide_smart_home.argtypes = [
        ctypes.c_uint8,
        ctypes.c_uint8,
        ctypes.c_uint8,
        ctypes.c_uint8,
        ctypes.c_uint8,
    ]
    lib.eva_policy_decide_smart_home.restype = ctypes.c_int32

    lib.eva_policy_decide_cloud_failover.argtypes = [
        ctypes.c_uint8,
        ctypes.c_uint8,
        ctypes.c_uint8,
        ctypes.c_uint8,
        ctypes.c_uint8,
    ]
    lib.eva_policy_decide_cloud_failover.restype = ctypes.c_int32
    return True


def get_native_rust_lib() -> ctypes.CDLL | None:
    global _LOADED_ATTEMPTED, _NATIVE_LIB, _POLICY_ABI_READY
    if _LOADED_ATTEMPTED:
        return _NATIVE_LIB
    with _LOAD_LOCK:
        if _LOADED_ATTEMPTED:
            return _NATIVE_LIB
        try:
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

                    # Older releases still provide FFT and the policy symbols.
                    pitch = getattr(lib, "eva_pitch_correlations_s16le_512", None)
                    if pitch is not None:
                        pitch.argtypes = [
                            ctypes.c_char_p,
                            ctypes.c_size_t,
                            ctypes.POINTER(ctypes.c_double),
                            ctypes.c_size_t,
                        ]
                        pitch.restype = ctypes.c_int32

                    _POLICY_ABI_READY = _bind_policy_symbols(lib)
                    _NATIVE_LIB = lib
                    return _NATIVE_LIB
                except OSError:
                    continue
            return None
        finally:
            _LOADED_ATTEMPTED = True


def has_native_policy_abi() -> bool:
    return get_native_rust_lib() is not None and _POLICY_ABI_READY


def native_policy_decide_access(
    *,
    role_code: int,
    person_id: int,
    guest_shield: bool,
    mandate_valid: bool,
    res_code: int,
    target_person_id: int,
) -> int | None:
    lib = get_native_rust_lib()
    if lib is None or not _POLICY_ABI_READY:
        return None
    if role_code < 0 or role_code > 255 or res_code < 0 or res_code > 255:
        return -1
    if person_id < 0 or target_person_id < 0:
        return -1
    if person_id > 0xFFFF_FFFF_FFFF_FFFF or target_person_id > 0xFFFF_FFFF_FFFF_FFFF:
        return None
    return int(
        lib.eva_policy_decide_access(
            role_code,
            person_id,
            1 if guest_shield else 0,
            1 if mandate_valid else 0,
            res_code,
            target_person_id,
        )
    )


def native_policy_decide_background_budget(
    *,
    max_tokens: int,
    max_steps: int,
    min_cooldown_sec: int,
    tokens_spent: int,
    steps_taken: int,
    requested_tokens: int,
    elapsed_cooldown_sec: int,
    duplicate_payload: bool,
) -> int | None:
    lib = get_native_rust_lib()
    if lib is None or not _POLICY_ABI_READY:
        return None
    vals = (
        max_tokens,
        max_steps,
        min_cooldown_sec,
        tokens_spent,
        steps_taken,
        requested_tokens,
        elapsed_cooldown_sec,
    )
    if any(v < 0 for v in vals):
        return -1
    if any(v > 0xFFFF_FFFF_FFFF_FFFF for v in vals):
        return None
    return int(
        lib.eva_policy_decide_background_budget(
            max_tokens,
            max_steps,
            min_cooldown_sec,
            tokens_spent,
            steps_taken,
            requested_tokens,
            elapsed_cooldown_sec,
            1 if duplicate_payload else 0,
        )
    )


def native_policy_classify_ha_domain(raw_domain: str) -> int | None:
    lib = get_native_rust_lib()
    if lib is None or not _POLICY_ABI_READY:
        return None
    if not isinstance(raw_domain, str) or "\x00" in raw_domain:
        return 2
    try:
        encoded = raw_domain.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return 2
    if not encoded or len(encoded) > 256:
        return 2
    return int(lib.eva_policy_classify_ha_domain(encoded, len(encoded)))


def native_policy_decide_smart_home(
    *,
    role_code: int,
    guest_shield: bool,
    guest_mode: bool,
    domain_class_code: int,
    is_mutation: bool,
) -> int | None:
    lib = get_native_rust_lib()
    if lib is None or not _POLICY_ABI_READY:
        return None
    if role_code < 0 or role_code > 255 or domain_class_code < 0 or domain_class_code > 255:
        return -1
    return int(
        lib.eva_policy_decide_smart_home(
            role_code,
            1 if guest_shield else 0,
            1 if guest_mode else 0,
            domain_class_code,
            1 if is_mutation else 0,
        )
    )


def native_policy_decide_cloud_failover(
    *,
    auto_fallback_enabled: bool,
    primary_on_cooldown: bool,
    is_target_paid_api: bool,
    target_ready: bool,
    explicit_owner_override: bool,
) -> int | None:
    lib = get_native_rust_lib()
    if lib is None or not _POLICY_ABI_READY:
        return None
    return int(
        lib.eva_policy_decide_cloud_failover(
            1 if auto_fallback_enabled else 0,
            1 if primary_on_cooldown else 0,
            1 if is_target_paid_api else 0,
            1 if target_ready else 0,
            1 if explicit_owner_override else 0,
        )
    )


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


def native_pitch_correlations_512(pcm_frames: bytes) -> list[list[float]] | None:
    """One bounded batch of packed 512-sample s16le frames; one row per frame."""
    frame_count, extra = divmod(len(pcm_frames), 512 * 2)
    if extra or not 1 <= frame_count <= 1024:
        return None
    pitch = getattr(get_native_rust_lib(), "eva_pitch_correlations_s16le_512", None)
    if pitch is None:
        return None
    width = 222 - 44 + 1
    out = (ctypes.c_double * (frame_count * width))()
    if pitch(pcm_frames, len(pcm_frames), out, len(out)) != 0:
        return None
    return [out[i : i + width] for i in range(0, len(out), width)]


def native_cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float | None:
    lib = get_native_rust_lib()
    n = len(a)
    if lib is None or n == 0 or n != len(b):
        return None
    arr_a = (ctypes.c_double * n)(*a)
    arr_b = (ctypes.c_double * n)(*b)
    return float(lib.eva_cosine_similarity_f64(arr_a, arr_b, n))

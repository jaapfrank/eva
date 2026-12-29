"""Speaker fixtures and the independent edge C ABI for numerical comparisons."""
from __future__ import annotations

import ctypes
from functools import cache
import json
from typing import Sequence

from eva.operations import native_rust_bridge


@cache
def get_native_rust_lib():
    current = native_rust_bridge.get_native_rust_lib()
    if current is None:
        return None
    lib = ctypes.CDLL(current._name)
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

    enroll = getattr(lib, "eva_enroll_vectors_v1", None)
    if enroll is not None:
        doubles = ctypes.POINTER(ctypes.c_double)
        enroll.argtypes = [doubles, ctypes.c_size_t, ctypes.c_size_t,
                           ctypes.c_size_t, doubles, ctypes.c_size_t]
        enroll.restype = ctypes.c_int32
    spaces = getattr(lib, "eva_speaker_spaces_v1", None)
    neural = getattr(lib, "eva_neural_speaker_v1", None)
    snapshot = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t]
    if spaces is not None:
        spaces.argtypes = snapshot
        spaces.restype = ctypes.c_int32
    if neural is not None:
        doubles = ctypes.POINTER(ctypes.c_double)
        neural.argtypes = [*snapshot, ctypes.c_uint8, doubles, ctypes.c_size_t, ctypes.c_double,
                           ctypes.c_uint8, doubles, doubles]
        neural.restype = ctypes.c_int32
    conflict = getattr(lib, "eva_speaker_conflict_v1", None)
    if conflict is not None:
        doubles = ctypes.POINTER(ctypes.c_double)
        conflict.argtypes = [doubles, ctypes.c_double, doubles, ctypes.c_size_t, ctypes.c_size_t]
        conflict.restype = ctypes.c_int32
    match = getattr(lib, "eva_live_speaker_v1", None)
    if match is not None:
        doubles = ctypes.POINTER(ctypes.c_double)
        match.argtypes = [doubles, ctypes.c_double, doubles, ctypes.c_size_t,
                          ctypes.c_char_p, ctypes.c_size_t, doubles]
        match.restype = ctypes.c_int32
    voiceprint = getattr(lib, "eva_voiceprint_s16le_v1", None)
    if voiceprint is not None:
        voiceprint.argtypes = [ctypes.c_char_p, ctypes.c_size_t,
                               ctypes.POINTER(ctypes.c_double), ctypes.c_size_t]
        voiceprint.restype = ctypes.c_int32

    return lib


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


_SPEAKER_SPACES = ("dsp64", "ecapa192", "sherpa192", "sherpa256", "sherpa512")


def native_enroll_vectors(
    vector: tuple[float, ...], previous: list[float] | None,
    examples: list[list[float]], count: int,
) -> tuple[list[float], list[float], int] | None:
    """Return only the updated centroid, changed exemplar and its slot."""
    from array import array

    enroll = getattr(get_native_rust_lib(), "eva_enroll_vectors_v1", None)
    dim = len(vector)
    if enroll is None or dim not in (64, 192, 256, 512) or not 1 <= count <= 32:
        return None
    if any(type(x) not in (int, float) for x in vector):
        return None
    if (previous is None) != (not examples) or len(examples) > 10:
        return None
    flat = array("d", vector)
    if previous is not None:
        if len(previous) != dim or any(type(x) not in (int, float) for x in previous):
            return None
        flat.extend(previous)
        for example in examples:
            if len(example) != dim:
                return None
            flat.extend(example)
    source = (ctypes.c_double * len(flat)).from_buffer(flat)
    result = (ctypes.c_double * (2 * dim))()
    slot = enroll(source, len(flat), dim, count, result, len(result))
    if (previous is None and slot != 11) or (previous is not None and slot != 10 and not 0 <= slot < len(examples)):
        return None
    return result[:dim], result[dim:], slot


def native_speaker_spaces(snapshot: bytes, active: tuple[str, ...]) -> set[str] | None:
    """Discover relevant models without allocating Python objects for every stored sample."""
    spaces = getattr(get_native_rust_lib(), "eva_speaker_spaces_v1", None)
    if spaces is None or len(active) > 64:
        return None
    ids = json.dumps(active).encode("ascii")
    mask = spaces(snapshot, len(snapshot), ids, len(ids))
    if not 0 <= mask < 1 << len(_SPEAKER_SPACES):
        return None
    return {space for i, space in enumerate(_SPEAKER_SPACES) if mask & (1 << i)}


def native_neural_speaker(snapshot: bytes, active: tuple[str, ...], space: str, features: Sequence[float],
                          pitch: float | None, require_pitch: bool,
                          dsp: Sequence[float] | None, *, require_support: bool = False) -> tuple[int, float, float] | None:
    """Return a local active-list index or a rejection code, with no cross-turn state."""
    compare = getattr(get_native_rust_lib(), "eva_neural_speaker_v1", None)
    if (compare is None or len(active) > 64 or space not in _SPEAKER_SPACES[1:]
            or len(features) not in (192, 256, 512) or (dsp is not None and len(dsp) != 64)):
        return None
    ids = json.dumps(active).encode("ascii")
    vec = (ctypes.c_double * len(features))(*features)
    aux = (ctypes.c_double * 64)(*dsp) if dsp is not None else None
    out = (ctypes.c_double * 3)()
    rc = compare(snapshot, len(snapshot), ids, len(ids), _SPEAKER_SPACES.index(space), vec, len(vec),
                 pitch if pitch is not None and 65 <= pitch <= 380 else 0.0, 3 if require_support else require_pitch, aux, out)
    if rc or not -4 <= out[0] < len(active) or not out[0].is_integer():
        return None
    return int(out[0]), out[1], out[2]


def native_speaker_conflict(features: Sequence[float], pitch: float, references: list[float],
                            candidate: int) -> bool | None:
    """Veto only. Never return an alternative identity or retain a previous turn."""
    conflict = getattr(get_native_rust_lib(), "eva_speaker_conflict_v1", None)
    if conflict is None or type(candidate) is not int or not 0 <= candidate < 64:
        return None
    try:
        count = len(references)
        if len(features) != 64 or not 0 < count <= 64 * 11 * 66 or count % 66:
            return None
        data = (ctypes.c_double * 64)(*features)
        refs = (ctypes.c_double * count)(*references)
        rc = conflict(data, pitch, refs, count, candidate)
    except (TypeError, ValueError, OverflowError, ctypes.ArgumentError):
        return None
    return bool(rc) if rc in (0, 1) else None


def live_speaker_score(features: Sequence[float], pitch: float, references: list[float],
                       pcm: bytes) -> tuple[int, float, float] | None:
    """Return a local row index, similarity and margin. Never keep speech across turns."""
    match = getattr(get_native_rust_lib(), "eva_live_speaker_v1", None)
    if match is None or len(features) != 64 or not 0 < len(references) <= 64 * 11 * 66:
        return None
    data = (ctypes.c_double * 64)(*features)
    refs = (ctypes.c_double * len(references))(*references)
    result = (ctypes.c_double * 3)()
    if match(data, pitch, refs, len(refs), pcm, len(pcm), result) != 0:
        return None
    return int(result[0]), result[1], result[2]


def native_voiceprint(pcm: bytes) -> tuple[tuple[float, ...], dict[str, int | float | None]] | None:
    """One bounded call for a complete 16 kHz s16le clip. Older libraries use the fallback."""
    extract = getattr(get_native_rust_lib(), "eva_voiceprint_s16le_v1", None)
    if extract is None:
        return None
    values = (ctypes.c_double * 69)()
    rc = extract(pcm, len(pcm), values, len(values))
    if rc == -2:
        raise ValueError("Onvoldoende stemgeluid gedetecteerd in audiofragment")
    if rc != 0:
        return None
    return tuple(values[:64]), {
        "voiced_frames": int(values[64]),
        "pitched_frames": int(values[65]),
        "f0_median_hz": round(values[66], 1) if values[65] else None,
        "voicing_ratio": round(values[67], 3),
        "rms_mean": round(values[68], 1),
    }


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


def enroll_reference(store, member_id, space, vector, pitch):
    """Use production membership checks and atomic publication for test references."""
    from eva.application.biometric_presence import _utc_now

    now = _utc_now(None)
    member = store._active_household_map(now)[member_id]
    store._enroll(member_id, [(space, vector, {"f0_median_hz": pitch})], now, now, member)

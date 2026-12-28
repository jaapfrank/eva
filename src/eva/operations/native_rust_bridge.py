"""Optional low-level audio, speaker and device bindings for the appliance.

Policy decisions and stream decoding use the required PyO3 modules. The edge
library exposes the same policy kernel for native clients and diagnostics.
"""

from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import threading
from typing import Sequence

_LOAD_LOCK = threading.Lock()
_LOADED_ATTEMPTED = False
_NATIVE_LIB: ctypes.CDLL | None = None
_POLICY_ABI_READY = False


class SileroFunctions(ctypes.Structure):
    """Borrowed C entry points in eva_silero_vad_v1 ABI order."""

    _fields_ = [(name, ctypes.c_void_p) for name in (
        "reset", "accept", "flush", "empty", "front", "destroy", "pop",
    )]
    owner: ctypes.CDLL


def bind_silero(api: ctypes.CDLL) -> SileroFunctions | None:
    """Only direct symbols of the loaded detector library may cross the FFI."""
    if type(api) is not ctypes.CDLL or getattr(get_native_rust_lib(), "eva_silero_vad_v1", None) is None:
        return None
    prefix = "SherpaOnnxVoiceActivityDetector"
    try:
        table = SileroFunctions(*(
            ctypes.cast(api[name], ctypes.c_void_p) for name in (
                prefix + "Reset", prefix + "AcceptWaveform", prefix + "Flush", prefix + "Empty",
                prefix + "Front", "SherpaOnnxDestroySpeechSegment", prefix + "Pop",
            )
        ))
    except (AttributeError, TypeError, ctypes.ArgumentError):
        return None
    table.owner = api
    return table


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
    return all(getattr(lib, name, None) is not None for name in required)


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

                    project = getattr(lib, "eva_inventory_v1", None)
                    free = getattr(lib, "eva_inventory_free_v1", None)
                    if project is not None and free is not None:
                        project.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_uint8,
                                            ctypes.POINTER(ctypes.c_void_p)]
                        project.restype = ctypes.c_size_t
                        free.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
                        free.restype = None
                    order = getattr(lib, "eva_release_order_v1", None)
                    if order is not None:
                        order.argtypes = [ctypes.c_uint8, ctypes.c_uint8]
                        order.restype = ctypes.c_uint32
                    wait = getattr(lib, "eva_worker_wait_v1", None)
                    if wait is not None:
                        wait.argtypes = [ctypes.c_double, ctypes.c_uint8, ctypes.c_uint8]
                        wait.restype = ctypes.c_double
                    peak = getattr(lib, "eva_pcm_peak_v1", None)
                    if peak is not None:
                        peak.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
                        peak.restype = ctypes.c_int32
                    whisper = getattr(lib, "eva_whisper_input_v1", None)
                    if whisper is not None:
                        whisper.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_float),
                                            ctypes.c_size_t]
                        whisper.restype = ctypes.c_int32
                    gain = getattr(lib, "eva_wake_gain_v1", None)
                    if gain is not None:
                        gain.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_char)]
                        gain.restype = ctypes.c_int32
                    level = getattr(lib, "eva_speech_level_v1", None)
                    if level is not None:
                        level.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_double,
                                          ctypes.c_double, ctypes.c_double, ctypes.c_double,
                                          ctypes.POINTER(ctypes.c_char)]
                        level.restype = ctypes.c_int32
                    silero = getattr(lib, "eva_silero_vad_v1", None)
                    if silero is not None:
                        silero.argtypes = [ctypes.POINTER(SileroFunctions), ctypes.c_void_p, ctypes.c_char_p,
                                           ctypes.c_size_t, ctypes.POINTER(ctypes.c_float), ctypes.c_size_t]
                        silero.restype = ctypes.c_int32
                    prepare = getattr(lib, "eva_sherpa_input_v1", None)
                    if prepare is not None:
                        prepare.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_uint8,
                                            ctypes.c_size_t, ctypes.POINTER(ctypes.c_float), ctypes.c_size_t]
                        prepare.restype = ctypes.c_int32
                    edges = getattr(lib, "eva_speaker_edges_v1", None)
                    if edges is not None:
                        edges.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
                        edges.restype = ctypes.c_int32
                    gate = getattr(lib, "eva_voice_gate_v1", None)
                    if gate is not None:
                        gate.argtypes = [ctypes.c_double] * 3 + [ctypes.c_uint8] * 7
                        gate.restype = ctypes.c_int32
                    publish = getattr(lib, "eva_voice_publication_v1", None)
                    if publish is not None:
                        publish.argtypes = [ctypes.c_double] * 6 + [ctypes.c_uint8] * 4
                        publish.restype = ctypes.c_int32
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


def native_inventory(raw: str | bytes, *, wall: bool) -> bytes | None:
    lib = get_native_rust_lib()
    project = getattr(lib, "eva_inventory_v1", None)
    free = getattr(lib, "eva_inventory_free_v1", None)
    if project is None or free is None or not 1 <= len(raw) <= 8_388_608:
        return None
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    if len(data) > 8_388_608:
        return None
    out = ctypes.c_void_p()
    written = project(data, len(data), wall, ctypes.byref(out))
    if not written:
        return None
    try:
        return ctypes.string_at(out, written)
    finally:
        free(out, written)


def worker_release_orders(count: int) -> tuple[tuple[int, ...], ...]:
    """Compile each possible starting position outside the polling loop."""
    if not 1 <= count <= 4:
        raise ValueError("invalid worker release count")
    order = getattr(get_native_rust_lib(), "eva_release_order_v1", None)
    if order is None:
        return tuple(tuple((i + j) % count for j in range(count)) for i in range(count))
    rows = []
    for first in range(count):
        packed = order(count, first)
        row = tuple(((packed >> (j * 8)) & 255) - 1 for j in range(count))
        if sorted(row) != list(range(count)) or row[0] != first:
            raise RuntimeError("invalid native worker order")
        rows.append(row)
    return tuple(rows)


def worker_idle_delays(interval: float, multi: bool) -> tuple[float, ...]:
    """Index by idle streak. The last delay applies to all longer streaks."""
    wait = getattr(get_native_rust_lib(), "eva_worker_wait_v1", None)
    if wait is not None:
        values = tuple(wait(interval, multi, i) for i in range(11))
        if not all(0.05 <= value <= 5 for value in values):
            raise RuntimeError("invalid native worker delay")
        return values
    ceiling = max(interval, 0.75) if multi else 2.5
    return tuple(interval if interval < 0.2 or i <= 4 else min(ceiling, interval * 1.5 ** (i - 4))
                 for i in range(11))


def peak_s16le(pcm: bytes) -> int:
    """Wake precheck and diagnostic peak, ignoring a partial last sample."""
    size = len(pcm) & ~1
    if not size:
        return 0
    peak = getattr(get_native_rust_lib(), "eva_pcm_peak_v1", None)
    if peak is not None:
        value = peak(pcm, size)
        if 0 <= value <= 32768:
            return value
    from struct import iter_unpack
    return max(abs(v) for v, in iter_unpack("<h", memoryview(pcm)[:size]))


def native_whisper_input(pcm: bytes) -> tuple[ctypes.Array[ctypes.c_float], int] | None:
    size = len(pcm) & ~1
    convert = getattr(get_native_rust_lib(), "eva_whisper_input_v1", None)
    if convert is None or not 4 <= size <= 640_000:
        return None
    samples = (ctypes.c_float * (size // 2))()
    peak = convert(pcm, size, samples, len(samples))
    return (samples, peak) if 0 <= peak <= 32768 else None


def native_wake_gain(pcm: bytes) -> tuple[bytes, int] | None:
    size = len(pcm) & ~1
    gain = getattr(get_native_rust_lib(), "eva_wake_gain_v1", None)
    if gain is None or not 4 <= size <= 640_000:
        return None
    output = ctypes.create_string_buffer(size)
    peak = gain(pcm, size, output)
    if not 0 <= peak <= 32768:
        return None
    return (output.raw if 320 <= peak < 18000 else pcm), peak


def native_speech_level(pcm: bytes, target: float, upper: float, lower: float, ceiling: int) -> bytes | None:
    level = getattr(get_native_rust_lib(), "eva_speech_level_v1", None)
    if level is None or not 64 <= len(pcm) <= 8 * 1024 * 1024 or len(pcm) % 2:
        return None
    out = ctypes.create_string_buffer(len(pcm))
    rc = level(bytes(pcm), len(pcm), target, upper, lower, ceiling, out)
    return out.raw if rc == 1 else pcm if rc == 0 else None


def native_silero_vad(pcm: bytes, functions: SileroFunctions, detector: ctypes.c_void_p) -> bytes | None:
    """The owner must hold the detector lock throughout this synchronous call."""
    silero = getattr(get_native_rust_lib(), "eva_silero_vad_v1", None)
    if silero is None:
        return None
    size = min(len(pcm) & ~1, 320_000)
    if size < 6400 or not detector:
        return b""
    source = bytes(pcm[:size])
    capacity = size // 2
    scratch = (ctypes.c_float * capacity)()
    written = silero(ctypes.byref(functions), detector, source, size, scratch, capacity)
    if written == -1:
        return None
    if not 0 < written <= size or written % 2:
        return b""
    return bytes(memoryview(scratch).cast("B")[:written])


def native_sherpa_input(pcm: bytes, *, detector: bool, margin: int) -> ctypes.Array[ctypes.c_float] | None:
    """Return a Sherpa-ready array, an empty array for silence or None for fallback."""
    prepare = getattr(get_native_rust_lib(), "eva_sherpa_input_v1", None)
    if (prepare is None or not 6400 <= len(pcm) <= 320_000 or len(pcm) % 2
            or margin not in (0, 2560) or (margin and not detector)):
        return None
    out = (ctypes.c_float * (len(pcm) // 2 + margin * 2))()
    rc = prepare(bytes(pcm), len(pcm), detector, margin, out, len(out))
    if rc == 0:
        return (ctypes.c_float * 0)()
    return out if rc == 1 else None


def native_speaker_edges(pcm: bytes) -> bytes | None:
    edges = getattr(get_native_rust_lib(), "eva_speaker_edges_v1", None)
    if edges is None:
        return None
    bounds = (ctypes.c_size_t * 2)()
    if edges(bytes(pcm), len(pcm), bounds) != 0:
        return None
    start, end = bounds
    if start % 2 or end % 2 or not (0 <= start <= end - 8000 and end <= len(pcm)):
        return None
    return pcm[start:end]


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

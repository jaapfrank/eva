"""Optional low-level audio, speaker and device bindings for the appliance.

Policy decisions and stream decoding use the required PyO3 modules. The edge
library exposes the same policy kernel for native clients and diagnostics.
"""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import threading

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
                    silero = getattr(lib, "eva_silero_vad_v1", None)
                    if silero is not None:
                        silero.argtypes = [ctypes.POINTER(SileroFunctions), ctypes.c_void_p, ctypes.c_char_p,
                                           ctypes.c_size_t, ctypes.POINTER(ctypes.c_float), ctypes.c_size_t]
                        silero.restype = ctypes.c_int32
                    gate = getattr(lib, "eva_voice_gate_v1", None)
                    if gate is not None:
                        gate.argtypes = [ctypes.c_double] * 3 + [ctypes.c_uint8] * 7
                        gate.restype = ctypes.c_int32
                    publish = getattr(lib, "eva_voice_publication_v1", None)
                    if publish is not None:
                        publish.argtypes = [ctypes.c_double] * 6 + [ctypes.c_uint8] * 4
                        publish.restype = ctypes.c_int32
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
    from eva.voice_service.pcm import peak_s16le as peak
    return peak(pcm)


def _floats(pcm: bytes, whisper: bool, detector: bool, margin: int):
    from importlib import import_module

    data, status = import_module("eva_text_rs").pcm_floats(pcm, whisper, detector, margin)
    return (ctypes.c_float * (len(data) // 4)).from_buffer(data), status


def native_whisper_input(pcm: bytes) -> tuple[ctypes.Array[ctypes.c_float], int] | None:
    size = len(pcm) & ~1
    if not 4 <= size <= 640_000:
        return None
    return _floats(pcm[:size], True, False, 0)


def native_speech_level(pcm: bytes, target: float, upper: float, lower: float, ceiling: int) -> bytes:
    from importlib import import_module

    return import_module("eva_text_rs").pcm_level(bytes(pcm), target, upper, lower, ceiling)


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
    if len(pcm) < 6400 or len(pcm) % 2 or margin not in (0, 2560) or (margin and not detector):
        return None
    out, present = _floats(bytes(pcm), False, detector, margin)
    return out if present else (ctypes.c_float * 0)()


def native_speaker_edges(pcm: bytes) -> bytes:
    from importlib import import_module

    return import_module("eva_text_rs").pcm_edges(bytes(pcm))

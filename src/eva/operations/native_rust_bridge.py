"""Optional low-level audio, speaker and device bindings for the appliance.

Policy decisions and stream decoding use the required PyO3 modules. The edge
library exposes the same policy kernel for native clients and diagnostics.
"""

from __future__ import annotations

import ctypes
from functools import cache
from importlib import import_module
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
                    silero = getattr(lib, "eva_silero_vad_v1", None)
                    if silero is not None:
                        silero.argtypes = [ctypes.POINTER(SileroFunctions), ctypes.c_void_p, ctypes.c_char_p,
                                           ctypes.c_size_t, ctypes.POINTER(ctypes.c_float), ctypes.c_size_t]
                        silero.restype = ctypes.c_int32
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
    if not 1 <= len(raw) <= 8_388_608:
        return None
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    return import_module("eva_text_rs").inventory_projection(data, wall)


@cache
def _pcm():
    native = import_module("eva_text_rs")
    if getattr(native, "SPEECH_PCM_VERSION", None) != 1 or not all(
        callable(getattr(native, symbol, None))
        for symbol in ("pcm_peak", "PcmPacketizer", "DisplaySpeechWindow", "clean_text_for_tts")
    ):
        raise ImportError("Install the matching Eva PCM runtime")
    return native


def peak_s16le(pcm: bytes) -> int:
    return _pcm().pcm_peak(pcm)


def _floats(pcm: bytes, whisper: bool, detector: bool, margin: int):
    data, status = _pcm().pcm_floats(pcm, whisper, detector, margin)
    return (ctypes.c_float * (len(data) // 4)).from_buffer(data), status


def native_whisper_input(pcm: bytes) -> tuple[ctypes.Array[ctypes.c_float], int] | None:
    size = len(pcm) & ~1
    if not 4 <= size <= 640_000:
        return None
    return _floats(pcm[:size], True, False, 0)


def native_speech_level(pcm: bytes, target: float, upper: float, lower: float, ceiling: int) -> bytes:
    return _pcm().pcm_level(bytes(pcm), target, upper, lower, ceiling)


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
    return _pcm().pcm_edges(bytes(pcm))

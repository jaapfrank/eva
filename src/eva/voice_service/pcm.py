"""One PCM implementation for media, wake and the isolated display reader."""
from functools import cache
from importlib import import_module


@cache
def _native():
    # The reader runs with -I and only admits its own site-packages.
    module = import_module("eva_text_rs")
    if getattr(module, "SPEECH_PCM_VERSION", None) != 1 or not all(
        callable(getattr(module, symbol, None))
        for symbol in ("PcmPacketizer", "DisplaySpeechWindow", "DisplayTranscript", "clean_text_for_tts")
    ):
        raise ImportError("Install the matching Eva PCM runtime")
    return module


def require_media_runtime() -> None:
    module = _native()
    if not all(callable(getattr(module, symbol, None)) for symbol in (
        "media_transport_state", "media_fidelity", "media_farewell", "media_transport_turn",
        "media_input_event", "media_input_flush", "media_voice_surface",
    )):
        raise ImportError("Install the matching Eva media runtime")


def peak_s16le(pcm: bytes) -> int:
    return _native().pcm_peak(pcm)


def native_cadence(pcm: bytes, limit: int, state: tuple[int, int, int, int]):
    if len(pcm) % 2 or not all(isinstance(n, int) and 0 <= n < 2**64 for n in (limit, *state)):
        return None
    return _native().pcm_cadence(pcm, limit, state)


def plane_s16le(frame) -> bytes:
    """Copy the mono samples once, excluding FFmpeg's plane alignment bytes."""
    return bytes(memoryview(frame.planes[0]).cast("B")[:2 * frame.samples])

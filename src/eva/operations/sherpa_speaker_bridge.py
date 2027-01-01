"""Local CPU neural speaker embedding bridge (`Sherpa-ONNX` C-API) & uniform audio loudness helpers (#77, #191).

Provides:
1. `SherpaSpeakerExtractor`: Loads the installed `libonnxruntime.so` + `libsherpa-onnx-c-api.so`
   via Python stdlib `ctypes` (`0` Python ML bloat, `<15ms` CPU inference) to compute 80-bin
   Kaldi Mel-Fbank features and extract L2-normalized neural speaker embeddings (CAM++ / ERes2Net /
   WeSpeaker, 192-D / 256-D / 512-D).
2. `normalize_pcm16_loudness` & `normalize_wav_bytes_loudness`: Uniform RMS (`~ -18 dBFS`) + peak-limited
   loudness normalization across `/wand`, Stage, Pocket, Voice PE, and doorbell speaker playback.
3. `synthesize_ha_local_tts_fallback`: Offline LAN TTS fallback via Home Assistant `/api/tts_get_url`
   (e.g. local `tts.piper`) when `edge_tts` (`nl-NL-FennaNeural`) has no internet connectivity.
"""

from __future__ import annotations

import ctypes
import io
import json
import math
import os
from pathlib import Path
import threading
from time import monotonic
from typing import Any, TypeVar
from urllib.parse import urlsplit
import wave
from weakref import WeakValueDictionary

from eva.adapters.connectors.home_assistant_rooms import ha_http_request
from eva.adapters.local_tokenizer import native_text, trim_native_heap
from eva.data_paths import runtime_data_dir
from eva.operations import native_rust_bridge

SHERPA_ALLOWED_DIMS: frozenset[int] = frozenset({192, 256, 512})


def _sherpa_input(pcm: bytes, *, detector: bool, margin: int = 0) -> ctypes.Array[ctypes.c_float] | None:
    """Feed Sherpa directly from a bounded float32 buffer, even for the padded VAD retry."""
    native = native_rust_bridge.native_sherpa_input(pcm, detector=detector, margin=margin)
    return native or None


class _SherpaSpeakerExtractorConfig(ctypes.Structure):
    _fields_ = [
        ("model", ctypes.c_char_p),
        ("num_threads", ctypes.c_int32),
        ("debug", ctypes.c_int32),
        ("provider", ctypes.c_char_p),
    ]


class _SherpaSileroVadModelConfig(ctypes.Structure):
    _fields_ = [
        ("model", ctypes.c_char_p),
        ("threshold", ctypes.c_float),
        ("min_silence_duration", ctypes.c_float),
        ("min_speech_duration", ctypes.c_float),
        ("window_size", ctypes.c_int32),
        ("max_speech_duration", ctypes.c_float),
    ]


class _SherpaTenVadModelConfig(ctypes.Structure):
    _fields_ = [
        ("model", ctypes.c_char_p),
        ("threshold", ctypes.c_float),
        ("min_silence_duration", ctypes.c_float),
        ("min_speech_duration", ctypes.c_float),
        ("window_size", ctypes.c_int32),
        ("max_speech_duration", ctypes.c_float),
    ]


class _SherpaVadModelConfig(ctypes.Structure):
    _fields_ = [
        ("silero_vad", _SherpaSileroVadModelConfig),
        ("sample_rate", ctypes.c_int32),
        ("num_threads", ctypes.c_int32),
        ("provider", ctypes.c_char_p),
        ("debug", ctypes.c_int32),
        ("ten_vad", _SherpaTenVadModelConfig),
    ]


class _SherpaSpeechSegment(ctypes.Structure):
    _fields_ = [
        ("start", ctypes.c_int32),
        ("samples", ctypes.POINTER(ctypes.c_float)),
        ("n", ctypes.c_int32),
    ]


class SherpaSileroVadGate:
    """Thread-safe C-API wrapper around `SherpaOnnxVoiceActivityDetector` (Silero VAD ONNX)."""

    def __init__(
        self,
        *,
        lib_dir: Path,
        model_path: Path,
        threshold: float = 0.50,
        min_silence_duration: float = 0.25,
        min_speech_duration: float = 0.22,
    ) -> None:
        self.lib_dir = Path(lib_dir)
        self.model_path = Path(model_path)
        self.threshold = float(threshold)
        self.min_silence_duration = float(min_silence_duration)
        self.min_speech_duration = float(min_speech_duration)
        self._lock = threading.Lock()
        self._api: Any = None
        self._vad: ctypes.c_void_p | None = None
        self._init_c_api()

    def _init_c_api(self) -> None:
        ort_so = self.lib_dir / "libonnxruntime.so"
        api_so = self.lib_dir / "libsherpa-onnx-c-api.so"
        if not ort_so.is_file() or not api_so.is_file() or not self.model_path.is_file():
            raise FileNotFoundError("sherpa-onnx Silero VAD C-API or model missing")

        rtld_global = getattr(os, "RTLD_GLOBAL", ctypes.RTLD_GLOBAL)
        ctypes.CDLL(str(ort_so), mode=rtld_global)
        api = ctypes.CDLL(str(api_so), mode=ctypes.RTLD_LOCAL)

        api.SherpaOnnxCreateVoiceActivityDetector.argtypes = [
            ctypes.POINTER(_SherpaVadModelConfig),
            ctypes.c_float,
        ]
        api.SherpaOnnxCreateVoiceActivityDetector.restype = ctypes.c_void_p
        api.SherpaOnnxDestroyVoiceActivityDetector.argtypes = [ctypes.c_void_p]
        api.SherpaOnnxDestroyVoiceActivityDetector.restype = None
        api.SherpaOnnxVoiceActivityDetectorAcceptWaveform.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int32,
        ]
        api.SherpaOnnxVoiceActivityDetectorAcceptWaveform.restype = None
        api.SherpaOnnxVoiceActivityDetectorEmpty.argtypes = [ctypes.c_void_p]
        api.SherpaOnnxVoiceActivityDetectorEmpty.restype = ctypes.c_int32
        api.SherpaOnnxVoiceActivityDetectorFront.argtypes = [ctypes.c_void_p]
        api.SherpaOnnxVoiceActivityDetectorFront.restype = ctypes.POINTER(_SherpaSpeechSegment)
        api.SherpaOnnxVoiceActivityDetectorPop.argtypes = [ctypes.c_void_p]
        api.SherpaOnnxVoiceActivityDetectorPop.restype = None
        api.SherpaOnnxVoiceActivityDetectorFlush.argtypes = [ctypes.c_void_p]
        api.SherpaOnnxVoiceActivityDetectorFlush.restype = None
        api.SherpaOnnxVoiceActivityDetectorReset.argtypes = [ctypes.c_void_p]
        api.SherpaOnnxVoiceActivityDetectorReset.restype = None
        api.SherpaOnnxDestroySpeechSegment.argtypes = [ctypes.POINTER(_SherpaSpeechSegment)]
        api.SherpaOnnxDestroySpeechSegment.restype = None

        model_bytes = str(self.model_path).encode("utf-8")
        provider_bytes = b"cpu"
        cfg = _SherpaVadModelConfig(
            silero_vad=_SherpaSileroVadModelConfig(
                model=model_bytes,
                threshold=self.threshold,
                min_silence_duration=self.min_silence_duration,
                min_speech_duration=self.min_speech_duration,
                window_size=512,
                max_speech_duration=15.0,
            ),
            sample_rate=16000,
            num_threads=1,
            provider=provider_bytes,
            debug=0,
            ten_vad=_SherpaTenVadModelConfig(
                model=None,
                threshold=0.5,
                min_silence_duration=0.25,
                min_speech_duration=0.22,
                window_size=256,
                max_speech_duration=15.0,
            ),
        )
        handle = api.SherpaOnnxCreateVoiceActivityDetector(ctypes.byref(cfg), 30.0)
        if not handle:
            raise RuntimeError("SherpaOnnxCreateVoiceActivityDetector returned NULL")
        self._api = api
        self._vad = ctypes.c_void_p(handle)
        self._native_vad = native_rust_bridge.bind_silero(api)

    def close(self) -> None:
        with self._lock:
            vad = self._vad
            api = self._api
            self._vad = None
            if vad is not None and api is not None:
                try:
                    api.SherpaOnnxDestroyVoiceActivityDetector(vad)
                except Exception:
                    pass

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def extract_speech_pcm16(
        self, pcm_bytes: bytes, *, sample_rate: int = 16000
    ) -> bytes:
        """Return concatenated original s16le PCM slices containing Silero-confirmed human speech."""
        functions = getattr(self, "_native_vad", None)
        if functions is not None:
            with self._lock:
                if sample_rate != 16000 or self._vad is None:
                    return b""
                if functions.owner is self._api:
                    native = native_rust_bridge.native_silero_vad(pcm_bytes, functions, self._vad)
                    if native is not None:
                        return native
        speech = self._detect(pcm_bytes, sample_rate=sample_rate, margin=0)
        if len(speech) >= 8000 or len(pcm_bytes) < 8000:
            return speech
        # Tight microphone windows can start or end inside a word. Give the
        # detector a quiet boundary, then intersect its spans with real input.
        # Neither the embedding nor the minimum speech length gets any padding.
        retry = self._detect(pcm_bytes, sample_rate=sample_rate, margin=2560)
        return retry if len(retry) > len(speech) else speech

    def _detect(self, pcm_bytes: bytes, *, sample_rate: int, margin: int) -> bytes:
        n_bytes = min(320_000, len(pcm_bytes) - (len(pcm_bytes) % 2))
        if sample_rate != 16000 or n_bytes < 6400 or self._vad is None or self._api is None:
            return b""
        f_buf = _sherpa_input(pcm_bytes[:n_bytes], detector=True, margin=margin)
        if f_buf is None:
            return b""
        original = n_bytes // 2
        n_samples = len(f_buf)
        elem_size = ctypes.sizeof(ctypes.c_float)

        spans: list[tuple[int, int]] = []
        with self._lock:
            api = self._api
            vad = self._vad
            if vad is None or api is None:
                return b""
            api.SherpaOnnxVoiceActivityDetectorReset(vad)
            try:
                offset = 0
                while offset < n_samples:
                    chunk = min(512, n_samples - offset)
                    ptr = ctypes.cast(ctypes.byref(f_buf, offset * elem_size), ctypes.POINTER(ctypes.c_float))
                    api.SherpaOnnxVoiceActivityDetectorAcceptWaveform(vad, ptr, chunk)
                    offset += chunk
                api.SherpaOnnxVoiceActivityDetectorFlush(vad)
                while not api.SherpaOnnxVoiceActivityDetectorEmpty(vad):
                    seg_ptr = api.SherpaOnnxVoiceActivityDetectorFront(vad)
                    if seg_ptr:
                        try:
                            start = int(seg_ptr.contents.start) - margin
                            st = max(0, start)
                            en = min(original, start + int(seg_ptr.contents.n))
                            if en > st:
                                spans.append((st, en))
                        finally:
                            api.SherpaOnnxDestroySpeechSegment(seg_ptr)
                    api.SherpaOnnxVoiceActivityDetectorPop(vad)
            finally:
                api.SherpaOnnxVoiceActivityDetectorReset(vad)

        if not spans:
            return b""
        spans.sort()
        out_parts: list[bytes] = []
        prev_end = 0
        for st, en in spans:
            s_clamped = max(prev_end, st)
            if en > s_clamped:
                out_parts.append(pcm_bytes[s_clamped * 2 : en * 2])
                prev_end = en
        return b"".join(out_parts)


class SherpaSpeakerExtractor:
    """Thread-safe C-API wrapper around `SherpaOnnxSpeakerEmbeddingExtractor`."""

    def __init__(self, *, lib_dir: Path, model_path: Path, num_threads: int = 2) -> None:
        self.lib_dir = Path(lib_dir)
        self.model_path = Path(model_path)
        self.num_threads = max(1, min(4, int(num_threads)))
        self._lock = threading.Lock()
        self._api: Any = None
        self._extractor: ctypes.c_void_p | None = None
        self.dim: int = 0
        self._init_c_api()

    def _init_c_api(self) -> None:
        ort_so = self.lib_dir / "libonnxruntime.so"
        api_so = self.lib_dir / "libsherpa-onnx-c-api.so"
        if not ort_so.is_file() or not api_so.is_file() or not self.model_path.is_file():
            raise FileNotFoundError("sherpa-onnx speaker C-API or model missing")

        rtld_global = getattr(os, "RTLD_GLOBAL", ctypes.RTLD_GLOBAL)
        ctypes.CDLL(str(ort_so), mode=rtld_global)
        api = ctypes.CDLL(str(api_so), mode=ctypes.RTLD_LOCAL)

        api.SherpaOnnxCreateSpeakerEmbeddingExtractor.argtypes = [
            ctypes.POINTER(_SherpaSpeakerExtractorConfig)
        ]
        api.SherpaOnnxCreateSpeakerEmbeddingExtractor.restype = ctypes.c_void_p
        api.SherpaOnnxDestroySpeakerEmbeddingExtractor.argtypes = [ctypes.c_void_p]
        api.SherpaOnnxDestroySpeakerEmbeddingExtractor.restype = None
        api.SherpaOnnxSpeakerEmbeddingExtractorDim.argtypes = [ctypes.c_void_p]
        api.SherpaOnnxSpeakerEmbeddingExtractorDim.restype = ctypes.c_int32
        api.SherpaOnnxSpeakerEmbeddingExtractorCreateStream.argtypes = [ctypes.c_void_p]
        api.SherpaOnnxSpeakerEmbeddingExtractorCreateStream.restype = ctypes.c_void_p
        api.SherpaOnnxDestroyOnlineStream.argtypes = [ctypes.c_void_p]
        api.SherpaOnnxDestroyOnlineStream.restype = None
        api.SherpaOnnxOnlineStreamAcceptWaveform.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int32,
        ]
        api.SherpaOnnxOnlineStreamAcceptWaveform.restype = None
        api.SherpaOnnxOnlineStreamInputFinished.argtypes = [ctypes.c_void_p]
        api.SherpaOnnxOnlineStreamInputFinished.restype = None
        api.SherpaOnnxSpeakerEmbeddingExtractorIsReady.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        api.SherpaOnnxSpeakerEmbeddingExtractorIsReady.restype = ctypes.c_int32
        api.SherpaOnnxSpeakerEmbeddingExtractorComputeEmbedding.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        api.SherpaOnnxSpeakerEmbeddingExtractorComputeEmbedding.restype = ctypes.POINTER(ctypes.c_float)
        api.SherpaOnnxSpeakerEmbeddingExtractorDestroyEmbedding.argtypes = [
            ctypes.POINTER(ctypes.c_float)
        ]
        api.SherpaOnnxSpeakerEmbeddingExtractorDestroyEmbedding.restype = None

        model_bytes = str(self.model_path).encode("utf-8")
        provider_bytes = b"cpu"
        cfg = _SherpaSpeakerExtractorConfig(
            model=model_bytes,
            num_threads=self.num_threads,
            debug=0,
            provider=provider_bytes,
        )
        handle = api.SherpaOnnxCreateSpeakerEmbeddingExtractor(ctypes.byref(cfg))
        if not handle:
            raise RuntimeError("SherpaOnnxCreateSpeakerEmbeddingExtractor returned NULL")
        dim = int(api.SherpaOnnxSpeakerEmbeddingExtractorDim(handle))
        if dim not in SHERPA_ALLOWED_DIMS:
            api.SherpaOnnxDestroySpeakerEmbeddingExtractor(handle)
            raise ValueError(f"unsupported sherpa speaker embedding dimension: {dim}")
        self._api = api
        self._extractor = ctypes.c_void_p(handle)
        self.dim = dim

    def close(self) -> None:
        with self._lock:
            handle, self._extractor = self._extractor, None
            if handle is not None:
                self._api.SherpaOnnxDestroySpeakerEmbeddingExtractor(handle)

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def extract_pcm16(
        self, pcm_bytes: bytes, *, sample_rate: int = 16000
    ) -> tuple[float, ...] | None:
        n_bytes = len(pcm_bytes) - (len(pcm_bytes) % 2)
        if n_bytes < 6400 or self._extractor is None or self._api is None:
            return None
        f_buf = _sherpa_input(pcm_bytes[:n_bytes], detector=False)
        if f_buf is None:
            return None
        n_samples = len(f_buf)

        with self._lock:
            api = self._api
            ext = self._extractor
            if ext is None:
                return None
            stream = api.SherpaOnnxSpeakerEmbeddingExtractorCreateStream(ext)
            if not stream:
                return None
            emb_ptr = None
            try:
                api.SherpaOnnxOnlineStreamAcceptWaveform(stream, int(sample_rate), f_buf, n_samples)
                api.SherpaOnnxOnlineStreamInputFinished(stream)
                if not api.SherpaOnnxSpeakerEmbeddingExtractorIsReady(ext, stream):
                    return None
                emb_ptr = api.SherpaOnnxSpeakerEmbeddingExtractorComputeEmbedding(ext, stream)
                if not emb_ptr:
                    return None
                raw = [float(emb_ptr[i]) for i in range(self.dim)]
            finally:
                if emb_ptr:
                    api.SherpaOnnxSpeakerEmbeddingExtractorDestroyEmbedding(emb_ptr)
                api.SherpaOnnxDestroyOnlineStream(stream)

        sq = sum(v * v for v in raw)
        norm = math.sqrt(sq)
        if not math.isfinite(norm) or norm <= 1e-8:
            return None
        return tuple(v / norm for v in raw)


def _sherpa_assets(biometric_dir: Path | None, *, speaker: bool) -> tuple[Path, Path] | None:
    model = "EVA_SPEAKER_ONNX_MODEL" if speaker else "EVA_SILERO_VAD_MODEL"
    resolved = root = None
    if biometric_dir is not None:
        try:
            resolved = Path(biometric_dir).resolve()
            root = runtime_data_dir().resolve()
        except Exception:
            pass  # Explicit and local candidates remain usable without global discovery.
    pair = native_text().sherpa_assets(
        speaker, os.environ.get(model, "").strip(), os.environ.get("EVA_SHERPA_LIB_DIR", "").strip(),
        biometric_dir, resolved, root,
    )
    return (Path(pair[0]), Path(pair[1])) if pair else None


def resolve_sherpa_speaker_assets(biometric_dir: Path | None = None) -> tuple[Path, Path] | None:
    return _sherpa_assets(biometric_dir, speaker=True)


_MODEL_LOCK = threading.Lock()
_IDLE_SECONDS = 60.0
_deadline = 0.0
_reaper: threading.Timer | None = None
_MODEL = TypeVar("_MODEL", SherpaSileroVadGate, SherpaSpeakerExtractor)
_EXTRACTOR_CACHE: dict[str, SherpaSpeakerExtractor | None] = {}
_VAD_CACHE: dict[str, SherpaSileroVadGate | None] = {}
_LIVE_MODELS: WeakValueDictionary[tuple[type, str], Any] = WeakValueDictionary()


def _schedule_idle(delay: float) -> None:
    global _reaper
    timer = threading.Timer(delay, release_speech_models, kwargs={"idle": True})
    timer.daemon = True
    try:
        timer.start()
    except RuntimeError:
        return
    _reaper = timer


def _model(
    assets: tuple[Path, Path], factory: type[_MODEL], cache: dict[str, _MODEL | None],
) -> _MODEL | None:
    global _deadline
    lib_dir, model_path = assets
    key = f"{lib_dir}:{model_path}"
    with _MODEL_LOCK:
        _deadline = monotonic() + _IDLE_SECONDS
        if _reaper is None:
            _schedule_idle(_IDLE_SECONDS)
        if key in cache:
            return cache[key]
        # An active caller may still own the previous detector after idle
        # eviction or an asset switch. Reuse it until the last call returns.
        model = _LIVE_MODELS.get((factory, key))
        if model is None:
            try:
                model = factory(lib_dir=lib_dir, model_path=model_path)
            except Exception:
                model = None
            if model is not None:
                _LIVE_MODELS[factory, key] = model
        cache.clear()
        cache[key] = model
        return model


def release_speech_models(*, idle: bool = False) -> None:
    """Only drop strong references. Renewed access postpones timed eviction."""
    global _reaper
    with _MODEL_LOCK:
        if idle:
            _reaper = None
        if not (_EXTRACTOR_CACHE or _VAD_CACHE):
            return
        if idle and (remaining := _deadline - monotonic()) > 0:
            _schedule_idle(remaining)
            return
        _EXTRACTOR_CACHE.clear()
        _VAD_CACHE.clear()
    trim_native_heap()


def resolve_sherpa_vad_assets(biometric_dir: Path | None = None) -> tuple[Path, Path] | None:
    return _sherpa_assets(biometric_dir, speaker=False)


def prepare_speech_models(directory: Path, spaces: set[str]) -> None:
    """Load only the installed detection and enrolled speaker models."""
    if os.name == "nt":
        return
    if assets := resolve_sherpa_vad_assets(directory):
        _model(assets, SherpaSileroVadGate, _VAD_CACHE)
    if any(name.startswith("sherpa") for name in spaces):
        if assets := resolve_sherpa_speaker_assets(directory):
            _model(assets, SherpaSpeakerExtractor, _EXTRACTOR_CACHE)


def extract_sherpa_vad_speech_pcm(
    pcm_bytes: bytes,
    *,
    biometric_dir: Path | None = None,
    sample_rate: int = 16000,
) -> bytes | None:
    """Return Silero-confirmed human-speech PCM (`b""` if non-speech), or `None` if VAD unavailable."""
    if os.name == "nt":
        return None
    assets = resolve_sherpa_vad_assets(biometric_dir)
    if assets is None:
        return None
    gate = _model(assets, SherpaSileroVadGate, _VAD_CACHE)
    if gate is None:
        return None
    speech = gate.extract_speech_pcm16(pcm_bytes, sample_rate=sample_rate)
    return _trim_speaker_edges(speech, sample_rate)


def _trim_speaker_edges(speech: bytes, sample_rate: int) -> bytes:
    """Keep internal pauses. Detector margins can dominate short speaker embeddings."""
    minimum = sample_rate // 4 * 2  # 250 ms of original PCM16
    if sample_rate != 16000 or len(speech) <= minimum or len(speech) % 2:
        return speech
    return native_rust_bridge.native_speaker_edges(speech)


def extract_sherpa_speaker_embedding(
    pcm_bytes: bytes,
    *,
    biometric_dir: Path | None = None,
    sample_rate: int = 16000, enrolled_spaces: set[str] | None = None,
) -> tuple[tuple[float, ...], str] | None:
    """Extract `(unit_vector, space_name)` via `SherpaOnnxSpeakerEmbeddingExtractor` when available."""
    if os.name == "nt":
        return None
    assets = resolve_sherpa_speaker_assets(biometric_dir)
    if assets is None:
        return None
    extractor = _model(assets, SherpaSpeakerExtractor, _EXTRACTOR_CACHE)
    if extractor is None or (enrolled_spaces is not None and f"sherpa{extractor.dim}" not in enrolled_spaces):
        return None
    vec = extractor.extract_pcm16(pcm_bytes, sample_rate=sample_rate)
    if vec is None:
        return None
    return vec, f"sherpa{extractor.dim}"


def normalize_pcm16_loudness(
    pcm_bytes: bytes,
    *,
    target_rms: float = 4200.0,
    max_gain: float = 4.2,
    min_gain: float = 0.35,
    peak_ceiling: int = 29500,
) -> bytes:
    """Normalize 16-bit mono/stereo PCM to uniform conversational loudness (`~ -18 dBFS`) without clipping."""
    n_bytes = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if n_bytes < 64:
        return pcm_bytes
    return native_rust_bridge.native_speech_level(
        pcm_bytes[:n_bytes], target_rms, max_gain, min_gain, peak_ceiling
    )


def normalize_wav_bytes_loudness(wav_bytes: bytes) -> bytes:
    """Normalize a standard 16-bit PCM WAV byte buffer to uniform loudness."""
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as rf:
            if rf.getsampwidth() != 2 or rf.getcomptype() != "NONE":
                return wav_bytes
            nch = rf.getnchannels()
            rate = rf.getframerate()
            frames = rf.readframes(rf.getnframes())
        norm_frames = normalize_pcm16_loudness(frames)
        out_io = io.BytesIO()
        with wave.open(out_io, "wb") as wf:
            wf.setnchannels(nch)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(norm_frames)
        return out_io.getvalue()
    except Exception:
        return wav_bytes


def _resolve_ha_url_and_token(ha_url: str | None, ha_token: str | None) -> tuple[str, str]:
    url = (ha_url or os.environ.get("EVA_HOME_ASSISTANT_URL") or "").strip().rstrip("/")
    tok = (ha_token or "").strip()
    tok_file = os.environ.get("EVA_HOME_ASSISTANT_TOKEN_FILE", "").strip()
    if not url or (not tok and not tok_file):
        try:
            from eva.data_paths import ha_runtime_paths
            url, tok_file = ha_runtime_paths(runtime_data_dir(), url, tok_file)
        except Exception:
            pass
    if not tok and tok_file and Path(tok_file).is_file():
        try:
            tok = Path(tok_file).read_text(encoding="utf-8").strip()
        except OSError:
            tok = ""
    return url, tok


def _validated_ha_tts_proxy_path(base_url: str, raw_audio_url: str) -> str | None:
    """Strictly validate that a returned TTS URL belongs to `base_url` and `/api/tts_proxy/` (prevents SSRF/token leak)."""
    cand = (raw_audio_url or "").strip()
    if not cand or cand.startswith("//") or "\\" in cand:
        return None
    base_p = urlsplit(base_url)
    cand_p = urlsplit(cand)
    if cand_p.scheme or cand_p.netloc:
        b_port = base_p.port or (443 if base_p.scheme == "https" else 8123)
        c_port = cand_p.port or (443 if cand_p.scheme == "https" else 8123)
        if (
            cand_p.scheme.lower() != base_p.scheme.lower()
            or (cand_p.hostname or "").lower() != (base_p.hostname or "").lower()
            or c_port != b_port
            or cand_p.username
            or cand_p.password
        ):
            return None
    rel = cand_p.path or ""
    if not rel.startswith("/api/tts_proxy/") or rel.startswith("//") or ".." in rel:
        return None
    return f"{rel}?{cand_p.query}" if cand_p.query else rel


def synthesize_ha_local_tts_fallback(
    text: str,
    *,
    ha_url: str | None = None,
    ha_token: str | None = None,
    language: str = "nl-NL",
) -> tuple[bytes, str] | None:
    """Synthesize offline LAN speech via Home Assistant `/api/tts_get_url` (`tts.piper` first) at €0 cost."""
    clean = (text or "").strip()
    if not clean:
        return None
    url, tok = _resolve_ha_url_and_token(ha_url, ha_token)
    if not url or not tok:
        return None

    lang_short = (language or "nl-NL").split("-", 1)[0].lower() or "nl"
    for engine_id, lang_arg in (("tts.piper", lang_short), ("piper", lang_short), ("tts.home_assistant_cloud", language)):
        body: dict[str, Any] = (
            {"engine_id": engine_id, "message": clean, "language": lang_arg}
            if "." in engine_id
            else {"platform": engine_id, "message": clean, "language": lang_arg}
        )
        st, _, raw = ha_http_request(url, tok, "POST", "/api/tts_get_url", body=body, timeout=6.0)
        if st != 200 or not raw:
            continue
        try:
            doc = json.loads(raw.decode("utf-8", errors="replace"))
            rel = _validated_ha_tts_proxy_path(url, str(doc.get("path") or doc.get("url") or ""))
            if not rel:
                continue
            a_st, a_hdrs, a_bytes = ha_http_request(url, tok, "GET", rel, timeout=8.0, max_bytes=4_194_304)
            if a_st == 200 and len(a_bytes) >= 256:
                mime = (a_hdrs.get("content-type") or "audio/wav").split(";", 1)[0].strip() or "audio/wav"
                if "wav" in mime or a_bytes[:4] == b"RIFF":
                    a_bytes = normalize_wav_bytes_loudness(a_bytes)
                    mime = "audio/wav"
                return a_bytes, mime
        except Exception:
            continue
    return None


__all__ = [
    "SHERPA_ALLOWED_DIMS",
    "SherpaSileroVadGate",
    "SherpaSpeakerExtractor",
    "extract_sherpa_speaker_embedding",
    "extract_sherpa_vad_speech_pcm",
    "normalize_pcm16_loudness",
    "normalize_wav_bytes_loudness",
    "resolve_sherpa_speaker_assets",
    "resolve_sherpa_vad_assets",
    "synthesize_ha_local_tts_fallback",
]

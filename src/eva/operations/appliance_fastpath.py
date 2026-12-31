"""Local Dutch wake detection, speech transcription and verified LAN controls."""

from __future__ import annotations

import ast
import atexit
import base64
from concurrent.futures import Future
from contextlib import suppress
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any, Mapping
import urllib.request
import zipfile

from eva.adapters.local_tokenizer import native_text
from eva.adapters.connectors.home_assistant_rooms import (
    ROOM_SYNONYMS as _ROOM_SYNONYMS,
    detect_room_in_text,
    ha_http_request,
    AmbiguousHomeTarget, rank_ha_entities,
)
from eva.domain.lean_policy_gate import is_forbidden_ha_domain
from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub
from eva.operations.voice_process import terminate_process_tree

_WEATHER_STATE_NL: dict[str, str] = {
    "clear-night": "helder",
    "cloudy": "bewolkt",
    "exceptional": "uitzonderlijk weer",
    "fog": "mistig",
    "hail": "hagel",
    "lightning": "onweer",
    "lightning-rainy": "regen en onweer",
    "partlycloudy": "halfbewolkt",
    "pouring": "stortregen",
    "rainy": "regenachtig",
    "snowy": "sneeuw",
    "snowy-rainy": "natte sneeuw",
    "sunny": "zonnig",
    "windy": "winderig",
    "windy-variant": "winderig en bewolkt",
}

_WAKE_CONTEXT_NL = "zet de opties op een rij, ik wil ermee verder"

# Isolated persistent subprocess script preferring local `faster-whisper` (base int8, 0 cloud tokens)
# with clean fallback to `vosk` when `faster_whisper` is not installed.
_VOSK_WORKER_SCRIPT = r"""
import json
import os
import sys

from eva_text_rs import pcm_floats, pcm_wake, decoder_input, whisper_text, vosk_result


vosk_model_path = sys.argv[1] if len(sys.argv) > 1 else ""
whisper_dir = sys.argv[2] if len(sys.argv) > 2 else ""
preparing = sys.argv[3:4] == ["prepare"]


def _normalize_far_field_pcm16(raw_pcm: bytes) -> tuple[bytes, int]:
    return pcm_wake(raw_pcm)


def _whisper_input(pcm):
    # NumPy borrows Rust's writable float32 buffer for this decode.
    size = len(pcm) & ~1
    if 4 <= size <= 640_000:
        return pcm_floats(pcm[:size], True, False, 0)
    return None


whisper_model = None
np_mod = None
engine_name = ""

try:
    import numpy as _np
    from faster_whisper import WhisperModel

    threads = max(2, min(6, (os.cpu_count() or 4) // 2))
    # Optional local model. Probe a real decode: a visible CUDA device does
    # not guarantee that the matching cuBLAS libraries are available.
    gpu_dir = os.environ.get("EVA_WALL_WHISPER_MODEL", "")
    if gpu_dir and os.path.isfile(os.path.join(gpu_dir, "model.bin")):
        try:
            whisper_model = WhisperModel(
                gpu_dir, device="cuda", compute_type="float16", local_files_only=True,
            )
            list(whisper_model.transcribe(
                _np.zeros(16000, dtype=_np.float32), language="nl",
                temperature=0, beam_size=1, max_new_tokens=8,
            )[0])
            engine_name = "faster-whisper-cuda"
        except Exception:
            whisper_model = None
    if whisper_model is None:
        # No network metadata lookup on each restart. A missing or incomplete
        # model still uses the normal installer/download path once.
        cpu = dict(device="cpu", compute_type="int8", cpu_threads=threads, download_root=whisper_dir or None)
        try:
            whisper_model = WhisperModel("base", local_files_only=True, **cpu)
        except (OSError, ValueError, RuntimeError):
            if preparing:
                # A hint must neither install assets nor select a different
                # fallback model. The real request retains normal recovery.
                sys.exit(0)
            whisper_model = WhisperModel("base", **cpu)
        engine_name = "faster-whisper-base"
    np_mod = _np
except Exception:
    whisper_model = None

# Optional Dutch pronunciation check, in this isolated offline CPU process.
pair_model = None
pair_attempted = False


def acoustic_pair(pcm):
    # Ordinary Whisper transcription never needs the second Dutch model.
    # This worker serves one request at a time. Avoid repeatedly loading
    # unavailable assets if an installation only has Whisper.
    global pair_model, pair_attempted
    if not pair_attempted:
        pair_attempted = True
        if whisper_model is not None and os.path.isdir(os.path.join(vosk_model_path, "conf")):
            try:
                from vosk import Model, SetLogLevel
                SetLogLevel(-1)
                pair_model = Model(vosk_model_path)
            except Exception:
                return False
    if pair_model is None:
        return False
    try:
        from vosk import KaldiRecognizer
        from eva_text_rs import pronunciation_grammar, pronunciation_pair
        pair = KaldiRecognizer(pair_model, 16000, pronunciation_grammar())
        pair.SetWords(True)
        pair.AcceptWaveform(pcm[:72000])
        return pronunciation_pair(pair.FinalResult())
    except Exception:
        return False


rec_gram = None
rec_full = None
if whisper_model is None:
    try:
        from vosk import KaldiRecognizer, Model, SetLogLevel

        SetLogLevel(-1)
        model = Model(vosk_model_path)
        WAKE_GRAMMAR = json.dumps([
            "he eva", "hé eva", "hè eva", "hey eva", "hee eva", "hij eva", "hi eva",
            "ey eva", "ei eva", "hoi eva", "hallo eva", "dag eva",
            "lieve eva", "luister eva", "oke eva", "oké eva", "eva",
            "stop eva", "slaap lekker eva", "welterusten eva",
            "even", "wacht even", "geef even", "geven", "leven", "zeven", "neven", "[unk]"
        ])
        rec_gram = KaldiRecognizer(model, 16000, WAKE_GRAMMAR)
        rec_gram.SetWords(True)
        rec_full = KaldiRecognizer(model, 16000)
        engine_name = "vosk-nl-small"
    except Exception as exc:
        sys.stdout.write(json.dumps({"ready": False, "error": str(exc)}) + "\n")
        sys.stdout.flush()
        sys.exit(0)

sys.stdout.write(json.dumps({"ready": True, "engine": engine_name}) + "\n")
sys.stdout.flush()

def process(line):
    pcm, full, check_pair, language, prompt = decoder_input(line)
    direct = _whisper_input(pcm) if whisper_model is not None and not check_pair else None
    if direct is not None:
        raw_peak = direct[1]
        pcm = b""  # only the float buffer is needed below
    else:
        pcm, raw_peak = _normalize_far_field_pcm16(pcm)
    result = {"ok": True, "engine": engine_name, "full_text": ""}
    if whisper_model is not None:
        cuda = engine_name == "faster-whisper-cuda"
        # Only a neutral check after native VAD can pass quiet audio.
        quiet = check_pair and cuda and 320 <= raw_peak < 900
        result.update(grammar_text="", eva_conf=0.0)
        if raw_peak < 900 and not quiet:
            return result
        samples = (np_mod.frombuffer(direct[0], dtype=np_mod.float32) if direct is not None else
                   np_mod.frombuffer(pcm, dtype="<i2", count=len(pcm)//2).astype(np_mod.float32) / 32768.0)
        segments, _ = whisper_model.transcribe(
            samples, language=language, beam_size=2 if full else 1, best_of=1, temperature=0.0,
            without_timestamps=True, max_new_tokens=160 if full else 32, vad_filter=False,
            condition_on_previous_text=False, initial_prompt=None if cuda else prompt,
        )
        text = whisper_text(segments)
        result.update(full_text=text, eva_conf=0.95 if "eva" in text.lower() else 0.0,
                      acoustic_pair=check_pair and acoustic_pair(pcm), quiet_wake=quiet)
    else:
        if not full:
            rec_gram.Reset()
            rec_gram.AcceptWaveform(pcm)
            grammar, score, full = vosk_result(rec_gram.FinalResult() or "{}", raw_peak)
            result.update(grammar_text=grammar, eva_conf=round(score, 3))
        if full:
            rec_full.Reset()
            rec_full.AcceptWaveform(pcm)
            result["full_text"] = (json.loads(rec_full.FinalResult() or "{}").get("text") or "").strip()
    return result


for line in sys.stdin:
    try:
        if line.strip():
            print(json.dumps(process(line)), flush=True)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), flush=True)
    finally:
        line = None
"""


def _fmt_nl_num(val: Any, decimals: int = 1) -> str:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return str(val)
    if abs(num - round(num)) < 1e-6 and decimals <= 1:
        return str(int(round(num)))
    formatted = f"{num:.{decimals}f}"
    if decimals == 1 and formatted.endswith(".0"):
        formatted = formatted[:-2]
    return formatted.replace(".", ",")


class SpeechClip:
    """One local request. Never pass permissively decoded PCM to speaker verification."""

    __slots__ = ("encoded", "pcm", "canonical", "peak", "started")

    def __init__(self, source: str) -> None:
        self.started = time.monotonic()
        self.encoded = (source or "").strip()
        self.canonical = True
        self.pcm: bytes | None
        native = native_text()
        try:
            self.pcm = native.speech_pcm(self.encoded)
        except ValueError:
            # Wake and STT historically accept folded base64. Only the original
            # text may reach the independent strict biometric decoder in this case.
            self.canonical = False
            try:
                self.pcm = base64.b64decode(self.encoded, validate=False)
            except ValueError:
                self.pcm = None
        self.peak: int = native.pcm_peak(self.pcm) if self.pcm else 0

    def worker_frame(self) -> str:
        if self.canonical:
            return self.encoded
        return base64.b64encode(self.pcm or b"").decode("ascii")

    def speaker_input(self) -> bytes | str:
        return self.pcm if self.canonical and self.pcm is not None else self.encoded


class LocalDutchWakeWordDaemon:
    """Zero-cloud offline 16 kHz PCM wake-word detector ('Hé Eva'), preferring native Rust/ONNX (#77)."""

    MODEL_URL = "https://alphacephei.com/vosk/models/vosk-model-small-nl-0.22.zip"
    MODEL_DIR_NAME = "vosk-model-small-nl-0.22"
    RUST_EDGE_BIN = Path("/usr/local/bin/eva-edge-rs")
    IDLE_REAP_SECONDS = 120.0
    STT_IDLE_REAP_SECONDS = 30.0 if sys.platform.startswith("linux") else 60.0

    def __init__(self, runtime_root: Path, *, auto_warm: bool = False) -> None:
        self.runtime_root = Path(runtime_root)
        self.wake_dir = self.runtime_root / "wakeword"
        self.sherpa_dir = self.wake_dir / "sherpa"
        self.model_dir = self.wake_dir / self.MODEL_DIR_NAME
        self._lock = threading.Condition(threading.Lock())
        self._proc: subprocess.Popen[str] | None = None
        self._wake_uses_stt = False
        self._stt_proc: subprocess.Popen[str] | None = None
        self._available: bool | None = None
        self._download_started = False
        self._last_used_mono = 0.0
        self._stt_last_used_mono = 0.0
        self._stt_engine = ""
        self._prewarm_stt = auto_warm and bool(
            os.environ.get("EVA_WALL_WHISPER_MODEL") or os.environ.get("EVA_WARM_LOCAL_STT") == "1"
        )
        # Keep explicit always-warm installations compatible. A positive
        # site-specific limit retains the initial warm-up but bounds idle RAM.
        try:
            idle = int(os.environ.get("EVA_LOCAL_STT_IDLE_SECONDS", "0"))
        except ValueError:
            idle = 0
        if 1 <= idle <= 86400:
            self.STT_IDLE_REAP_SECONDS = float(idle)
        self._keep_stt_ready = self._prewarm_stt and not 1 <= idle <= 86400
        self._reaper_running = False
        self._closed = False
        self._preparing = False
        if auto_warm and os.name != "nt":
            threading.Thread(
                target=self._warm_background,
                daemon=True,
                name="eva-wake-warm",
            ).start()

    def _rust_assets_ready(self) -> bool:
        if os.name == "nt":
            return False
        if not (self.RUST_EDGE_BIN.is_file() and os.access(self.RUST_EDGE_BIN, os.X_OK)):
            return False
        return (
            (self.sherpa_dir / "lib" / "libsherpa-onnx-c-api.so").is_file()
            and (self.sherpa_dir / "lib" / "libonnxruntime.so").is_file()
            and (self.sherpa_dir / "kws" / "tokens.txt").is_file()
        )

    def _warm_background(self) -> None:
        time.sleep(1.5)
        with self._lock:
            if self._closed:
                return
            if not self._prewarm_stt or self._rust_assets_ready():
                self._ensure_worker_locked()
            if self._prewarm_stt:
                self._ensure_stt_worker_locked()

    def prepare_transcription(self) -> None:
        """Overlap the normal cold start with speech already in progress.

        Hints cannot queue behind a busy recognizer, pin a warm one or trigger
        another launch when the real request gets there first.
        """
        if not self._lock.acquire(blocking=False):
            return
        try:
            if self._closed or self._preparing or self._stt_proc is not None:
                return
            self._preparing = True
            try:
                threading.Thread(target=self._prepare_turn, daemon=True, name="eva-stt-start").start()
            except RuntimeError:
                self._preparing = False
        finally:
            self._lock.release()

    def _prepare_turn(self) -> None:
        with self._lock:
            try:
                if not self._closed and self._stt_proc is None:
                    self._ensure_stt_worker_locked(prepare=True)
            finally:
                self._preparing = False

    def close(self) -> None:
        with self._lock:
            self._closed = True
            proc, stt_proc = self._proc, self._stt_proc
            self._proc = self._stt_proc = None
            self._wake_uses_stt = False
            self._lock.notify()
        self._terminate_proc(proc)
        self._terminate_proc(stt_proc)

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen[str] | None) -> None:
        if proc is None:
            return
        terminate_process_tree(proc, timeout_s=1.5)
        # Reap after escalation too, and release pipes even if a caller holds
        # a reference to the old worker.
        with suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=0.5)
        for stream in (proc.stdin, proc.stdout):
            if stream is not None and hasattr(stream, "close"):
                with suppress(OSError):
                    stream.close()

    def _ensure_reaper_locked(self) -> None:
        if self._reaper_running:
            self._lock.notify()  # A new speech worker may have an earlier deadline.
            return
        self._reaper_running = True
        atexit.register(self.close)
        threading.Thread(target=self._reap_loop, daemon=True, name="eva-vosk-idle-reaper").start()

    def _reap_loop(self) -> None:
        while True:
            with self._lock:
                if self._proc is None and self._stt_proc is None:
                    atexit.unregister(self.close)
                    self._reaper_running = False
                    return
                now = time.monotonic()
                delay = self.IDLE_REAP_SECONDS
                stale = None
                speech_idle = False
                if self._proc is not None:
                    delay = self._last_used_mono + self.IDLE_REAP_SECONDS - now
                    if delay <= 0 or self._proc.poll() is not None:
                        stale, self._proc = self._proc, None
                if stale is None and self._stt_proc is not None:
                    if not self._keep_stt_ready:
                        delay = min(delay, self._stt_last_used_mono + self.STT_IDLE_REAP_SECONDS - now)
                    if delay <= 0 or self._stt_proc.poll() is not None:
                        stale, self._stt_proc = self._stt_proc, None
                        speech_idle = True
                        self._wake_uses_stt = False
                if stale is None:
                    self._lock.wait(timeout=delay)
                    continue
            self._terminate_proc(stale)
            if speech_idle:
                # Never load the optional speaker bridge merely to evict it.
                bridge = sys.modules.get("eva.operations.sherpa_speaker_bridge")
                release = getattr(bridge, "release_speech_models", None)
                if release is not None:
                    release()

    def _ensure_model_async_if_missing(self) -> bool:
        if (self.model_dir / "conf").is_dir():
            return True
        if not self._download_started:
            self._download_started = True
            threading.Thread(
                target=self._download_model_background,
                daemon=True,
                name="eva-vosk-nl-download",
            ).start()
        return False

    def _download_model_background(self) -> None:
        try:
            self.wake_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            zip_path = self.wake_dir / f"{self.MODEL_DIR_NAME}.zip"
            urllib.request.urlretrieve(self.MODEL_URL, zip_path)  # noqa: S310 - pinned HTTPS model archive
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(self.wake_dir)
            zip_path.unlink(missing_ok=True)
            self._available = None
        except Exception:
            self._download_started = False

    def _spawn_python_worker_locked(self, *, prepare: bool = False) -> tuple[subprocess.Popen[str] | None, str]:
        import importlib.util

        has_whisper = importlib.util.find_spec("faster_whisper") is not None
        whisper_dir = self.wake_dir / "whisper"
        command = [sys.executable, "-c", _VOSK_WORKER_SCRIPT, str(self.model_dir), str(whisper_dir)]
        env = {**os.environ, "OPENBLAS_NUM_THREADS": "1"}
        if prepare:
            if has_whisper:
                if not whisper_dir.is_dir() and not os.environ.get("EVA_WALL_WHISPER_MODEL"):
                    return None, ""
            elif not (self.model_dir / "conf").is_dir():
                return None, ""
            command.append("prepare")
            env.update(HF_HUB_OFFLINE="1", PYTHONDONTWRITEBYTECODE="1")
        else:
            if not has_whisper and not self._ensure_model_async_if_missing():
                return None, ""
            whisper_dir.mkdir(parents=True, exist_ok=True)
        return self._start_worker(command, "vosk-nl-small", env=env)

    START_TIMEOUT_SECONDS = 120.0
    REPLY_TIMEOUT_SECONDS = 30.0

    def _worker_reply(self, proc: subprocess.Popen[str], payload: dict[str, Any] | None = None) -> dict[str, Any]:
        # A stalled pipe holds the daemon lock, so the idle reaper cannot rescue it.
        # Kill only this process group, then let its caller close and retire the pipes.
        expired = threading.Event()

        def abort() -> None:
            expired.set()
            terminate_process_tree(proc, timeout_s=0.5)

        guard = threading.Timer(self.START_TIMEOUT_SECONDS if payload is None else self.REPLY_TIMEOUT_SECONDS, abort)
        guard.daemon = True
        guard.start()
        try:
            assert proc.stdout is not None
            if payload is not None:
                assert proc.stdin is not None
                proc.stdin.write(json.dumps(payload) + "\n")
                proc.stdin.flush()
            line = proc.stdout.readline()
        finally:
            guard.cancel()
            guard.join()  # A late timeout must never race with the next request.
        if expired.is_set():
            raise TimeoutError("local speech worker")
        return json.loads(line)

    def _start_worker(
        self, command: list[str], fallback: str, *, env: dict[str, str] | None = None,
    ) -> tuple[subprocess.Popen[str] | None, str]:
        proc = None
        try:
            proc = subprocess.Popen(  # noqa: S603 - pinned offline recognizer
                command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, bufsize=1, start_new_session=(os.name != "nt"),
            )
            info = self._worker_reply(proc)
            if info.get("ready"):
                return proc, str(info.get("engine") or fallback)
        except Exception:
            pass
        self._terminate_proc(proc)
        return None, ""

    def _ensure_worker_locked(self) -> subprocess.Popen[str] | None:
        if self._closed:
            return None
        self._last_used_mono = time.monotonic()
        if self._proc is not None:
            if self._proc.poll() is None:
                return self._proc
            self._terminate_proc(self._proc)
            self._proc = None

        # Prefer native Rust/ONNX Silero VAD + 3.3M Zipformer KWS (~50 MB RAM, <2% CPU, #77).
        if not self._wake_uses_stt and self._rust_assets_ready():
            cmd = [str(self.RUST_EDGE_BIN), "wake-worker", "--model-dir", str(self.sherpa_dir / "kws"),
                   "--lib-dir", str(self.sherpa_dir / "lib"), "--threads", "1"]
            vad_path = self.sherpa_dir / "silero_vad.onnx"
            if vad_path.is_file():
                cmd.extend(["--vad-model", str(vad_path)])
            proc, engine = self._start_worker(cmd, "rust-sherpa-kws-3.3m")
            if proc is not None:
                self._proc = proc
                self._last_used_mono = time.monotonic()
                self._available = True
                self._engine_name = engine
                self._ensure_reaper_locked()
                return proc

        # A CPU fallback and ordinary transcription share the same model,
        # regardless of which request arrived first.
        proc = self._ensure_stt_worker_locked()
        self._wake_uses_stt = self._available = proc is not None
        if proc is not None:
            self._engine_name = self._stt_engine
        return proc

    def _ensure_stt_worker_locked(self, *, prepare: bool = False) -> subprocess.Popen[str] | None:
        if self._closed:
            return None
        self._stt_last_used_mono = time.monotonic()
        if self._stt_proc is not None:
            if self._stt_proc.poll() is None:
                return self._stt_proc
            self._terminate_proc(self._stt_proc)
            self._stt_proc = None
            self._wake_uses_stt = False
        proc, self._stt_engine = (
            self._spawn_python_worker_locked(prepare=True) if prepare else self._spawn_python_worker_locked()
        )
        self._stt_proc = proc
        if proc is not None:
            self._stt_last_used_mono = time.monotonic()
            if self._prewarm_stt:
                print(f"Eva local speech ready engine={self._stt_engine}", flush=True)
            self._ensure_reaper_locked()
        return proc

    def _exchange_locked(self, proc: subprocess.Popen[str], payload: dict[str, Any]) -> dict[str, Any] | None:
        try:
            reply = self._worker_reply(proc, payload)
            if isinstance(reply, dict):
                # Start the idle period after loading and inference, never during a long clip.
                if proc is self._stt_proc:
                    self._stt_last_used_mono = time.monotonic()
                else:
                    self._last_used_mono = time.monotonic()
                return reply
        except Exception:
            pass
        if proc is self._stt_proc:
            self._stt_proc = None
            self._wake_uses_stt = False
        else:
            self._proc = None
        self._lock.notify()
        self._terminate_proc(proc)
        return None

    def status(self) -> dict[str, Any]:
        import importlib.util

        rust_ready = self._rust_assets_ready()
        has_whisper = importlib.util.find_spec("faster_whisper") is not None
        model_present = rust_ready or has_whisper or (self.model_dir / "conf").is_dir()
        default_engine = (
            "rust-sherpa-kws-3.3m"
            if rust_ready
            else ("faster-whisper-base" if has_whisper else "vosk-nl-small")
        )
        return {
            "offline_model_ready": model_present,
            "engine": getattr(self, "_engine_name", default_engine),
            "transcriber": self._stt_engine if self._stt_proc is not None else "",
            "wake_phrases": ["Hé Eva", "Hey Eva", "Hoi Eva", "Hallo Eva"],
        }

    @staticmethod
    def _silero_vad_trim_pcm16(raw_pcm: bytes, *, peak: int | None = None) -> tuple[bool, bytes]:
        """Reject quiet frames before invoking the isolated Silero wake worker."""
        if len(raw_pcm) < 3200:
            return False, raw_pcm
        if (native_text().pcm_peak(raw_pcm) if peak is None else peak) < 320:
            return False, b""
        return True, raw_pcm

    def check_pcm16_b64(
        self,
        audio_pcm_b64: str | SpeechClip,
        *,
        language: str = "nl",
        prefix: bool = False,
        initial_prompt: str = "Nederlands gesprek met Eva, niet even.",
    ) -> dict[str, Any]:
        clip = audio_pcm_b64 if isinstance(audio_pcm_b64, SpeechClip) else SpeechClip(audio_pcm_b64)
        t0 = clip.started
        raw_pcm = clip.pcm
        if raw_pcm is None:
            return {"ok": False, "detected": False, "latency_ms": 0}
        if not 4000 <= len(raw_pcm) <= 240_000:
            return {"ok": True, "detected": False, "latency_ms": 0}
        has_speech, _ = self._silero_vad_trim_pcm16(raw_pcm, peak=clip.peak)
        if not has_speech:
            return {
                "ok": True,
                "detected": False,
                "engine": "silero-vad-gate",
                "latency_ms": round((time.monotonic() - t0) * 1000),
            }

        with self._lock:
            proc = self._ensure_worker_locked()
            if proc is None or proc.stdin is None or proc.stdout is None:
                return {
                    "ok": True,
                    "detected": False,
                    "warming_up": not (self.model_dir / "conf").is_dir(),
                    "latency_ms": round((time.monotonic() - t0) * 1000),
                }
            res = self._exchange_locked(proc, {
                "pcm_b64": clip.worker_frame(),
                "language": (language or "nl").split("-", 1)[0].strip().lower()[:4] or "nl",
                "initial_prompt": (initial_prompt or "Nederlands gesprek met Eva, niet even.").strip(),
            })
            if res is None:
                return {"ok": False, "detected": False, "latency_ms": round((time.monotonic() - t0) * 1000)}

        # Decode complete Dutch openings only when required. Never submit the
        # prefix or the words from a pronunciation retry as a command.
        result = native_text().wake_result(
            res, raw_pcm, clip.encoded, self.transcribe_pcm16_b64,
            (language or "nl").split("-", 1)[0].lower() == "nl",
            self._stt_engine == "faster-whisper-cuda", prefix,
            getattr(self, "_engine_name", "rust-sherpa-kws-3.3m" if "detected" in res else "local"),
        )
        result["latency_ms"] = round((time.monotonic() - t0) * 1000)
        return result

    def transcribe_pcm16_b64(self, audio_pcm_b64: str, *, wake_context: bool = False, neutral: bool = False) -> dict[str, Any]:
        return self.transcribe_clip(SpeechClip(audio_pcm_b64), wake_context=wake_context, neutral=neutral)

    def transcribe_clip(
        self, clip: SpeechClip, *, wake_context: bool = False, neutral: bool = False,
    ) -> dict[str, Any]:
        """Run one bounded local request, preserving the original peak and speaker input."""
        t0 = clip.started
        raw = clip.pcm
        if raw is None:
            return {"ok": False, "transcript": "", "latency_ms": 0}
        if not 3200 <= len(raw) <= 640_000 or not (clip.peak or (len(raw) % 2 and raw[-1])):
            return {"ok": True, "transcript": "", "latency_ms": 0}

        waiting = time.monotonic()
        with self._lock:
            acquired = time.monotonic()
            proc = self._ensure_stt_worker_locked()
            ready = time.monotonic()
            engine = self._stt_engine
            if proc is None or proc.stdin is None or proc.stdout is None:
                return {
                    "ok": False,
                    "transcript": "",
                    "warming_up": not (self.model_dir / "conf").is_dir(),
                    "latency_ms": round((time.monotonic() - t0) * 1000),
                }
            request: dict[str, str | bool] = {"mode": "transcribe", "pcm_b64": clip.worker_frame()}
            if neutral:
                request["initial_prompt"] = " "  # stripped inside the offline worker
                request["check_pair"] = True
            elif wake_context:
                request["initial_prompt"] = f"Hé Eva, {_WAKE_CONTEXT_NL}."
            res = self._exchange_locked(proc, request)
            if res is None:
                return {"ok": False, "transcript": "", "latency_ms": round((time.monotonic() - t0) * 1000)}

        transcript = re.sub(r"\s+", " ", str(res.get("full_text") or "")).strip()
        return {
            "ok": bool(res.get("ok", True)),
            "transcript": transcript,
            **({"acoustic_pair": bool(res.get("acoustic_pair")),
                "quiet_wake": res.get("quiet_wake") is True} if neutral else {}),
            "text": transcript,
            "engine": engine,
            "queue_ms": round((acquired - waiting) * 1000),
            "ready_ms": round((ready - acquired) * 1000),
            "decode_ms": round((time.monotonic() - ready) * 1000),
            "latency_ms": round((time.monotonic() - t0) * 1000),
        }


def _ha_response(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8", errors="replace")) if raw else None
    except (ValueError, RecursionError):
        return None


class ApplianceFastPathEngine:
    """Sub-second LAN Home Assistant & Verified Custom Skill Executor."""

    def __init__(self, *, runtime_root: Path, ha_config_loader: Any) -> None:
        self.runtime_root = Path(runtime_root)
        self._load_ha_cfg = ha_config_loader
        self._states_lock = threading.Lock()
        self._states_generation = 0
        self._states_readers: dict[tuple[int, str, bytes], Future[list[dict[str, Any]]]] = {}
        self._states_cache: tuple[float, str, bytes, list[dict[str, Any]]] | None = None
        self._hub_instance: UniversalIntegrationHub | None = None
        self._hub_lock = threading.Lock()

    def _hub(self) -> UniversalIntegrationHub:
        with self._hub_lock:
            if self._hub_instance is None:
                self._hub_instance = UniversalIntegrationHub(self.runtime_root)
            return self._hub_instance

    def _ha_connection_params(self) -> tuple[str, str, bool] | None:
        cfg = self._load_ha_cfg()
        if not cfg.get("enabled"):
            return None
        url = str(cfg.get("url") or "").strip().rstrip("/")
        tok_path = self.runtime_root / "secrets" / "home-assistant-token"
        if not url or not tok_path.is_file():
            return None
        token = tok_path.read_text(encoding="utf-8").strip()
        if not token:
            return None
        return url, token, bool(cfg.get("allow_effects", False))

    def _ha_request(
        self, url: str, token: str, method: str, path: str, body: dict[str, Any] | None = None
    ) -> tuple[int, Any]:
        status, _, raw = ha_http_request(url, token, method, path, body=body, timeout=3.5)
        return status, _ha_response(raw) if 200 <= status < 300 else None

    def _invalidate_states(self) -> None:
        with self._states_lock:
            self._states_generation += 1
            self._states_cache = None

    def _ha_post(self, url: str, token: str, path: str, body: dict[str, Any]) -> int:
        # Fence reads that started before or during a write, even on timeout.
        self._invalidate_states()
        try:
            status, _ = self._ha_request(url, token, "POST", path, body)
            return status
        finally:
            self._invalidate_states()

    def _readback_entity_states(
        self, url: str, token: str, entity_ids: list[str]
    ) -> list[dict[str, Any]]:
        """Read back live Home Assistant states after a write effect to verify actual outcome."""
        if len(entity_ids) == 1:
            eid = entity_ids[0]
            st, row = self._ha_request(url, token, "GET", f"/api/states/{eid}")
            return [row] if st == 200 and isinstance(row, dict) and row.get("entity_id") == eid else []
        wanted = set(entity_ids)
        return [r for r in self._fetch_ha_states(url, token, force_fresh=True) if r["entity_id"] in wanted]

    def _fetch_ha_states(self, url: str, token: str, *, force_fresh: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        # A household or credential change must not reuse another installation's data.
        identity = sha256(token.encode()).digest()
        with self._states_lock:
            generation = self._states_generation
            cache = self._states_cache
            if not force_fresh and cache and now - cache[0] < 15.0 and cache[1:3] == (url, identity):
                return cache[3]
            # Only ordinary simultaneous reads can share a request. Effects and
            # their readbacks always issue a new GET, even during a pending read.
            key = (generation, url, identity)
            pending = None if force_fresh else self._states_readers.get(key)
            leader = pending is None
            if leader and not force_fresh:
                pending = self._states_readers[key] = Future()
        if not leader:
            assert pending is not None
            return pending.result()
        try:
            status, data = self._ha_request(url, token, "GET", "/api/states")
            valid = status == 200 and isinstance(data, list)
            rows = ([r for r in data if isinstance(r, dict) and isinstance(r.get("entity_id"), str)]
                    if valid else [])
            with self._states_lock:
                cache = self._states_cache
                if valid and generation == self._states_generation and (not cache or cache[0] <= now):
                    self._states_cache = (now, url, identity, rows)
            if pending is not None:
                pending.set_result(rows)
            return rows
        except BaseException as error:
            if pending is not None:
                pending.set_exception(error)
            raise
        finally:
            if pending is not None:
                with self._states_lock:
                    self._states_readers.pop(key, None)

    @staticmethod
    def _rank_entities(
        states: list[dict[str, Any]], domain_prefix: str, target: str
    ) -> list[dict[str, Any]]:
        return rank_ha_entities(states, domain_prefix, target, exclude_unavailable=True, exclude_unknown=True)

    # ------------------------------------------------------------------
    # 1. Explicit Fast Tool Executor for Realtime Voice (`<120ms`)
    # ------------------------------------------------------------------

    def execute_fast_tool(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        t0 = time.monotonic()
        tool = str(payload.get("tool") or "").strip()
        args = payload.get("args") if isinstance(payload.get("args"), Mapping) else payload

        if tool == "snel_huis_lezen_of_bedienen":
            out = self._exec_fast_smart_home_tool(args)
        elif tool == "gebruik_eigen_vaardigheid_of_kluis":
            out = self._exec_fast_skill_or_vault_tool(args)
        else:
            return {"ok": False, "fout_nl": f"Onbekende snelle tool: {tool}"}
        out["latency_ms"] = round((time.monotonic() - t0) * 1000)
        return out

    def _exec_fast_smart_home_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        ha = self._ha_connection_params()
        if ha is None:
            return {"ok": False, "fout_nl": "Home Assistant is nog niet gekoppeld."}
        url, token, allow_effects = ha
        actie = str(args.get("actie") or "lees_status").strip().lower()
        target = str(args.get("kamer_of_apparaat") or "").strip()
        waarde = str(args.get("waarde") or "").strip()

        if actie in {"lees_weer", "lees_klimaat", "lees_status"}:
            states = self._fetch_ha_states(url, token)
            return self._home_read(actie, target, states, None) or {"ok": False, "fout_nl": "Geen meting beschikbaar."}

        if actie in {"lampen_aan", "lampen_uit", "dim_lampen"}:
            if not allow_effects:
                return {"ok": False, "fout_nl": "Bedienen van apparaten staat nog uit in de Home Assistant-koppeling."}
            if "kamer_of_apparaat" not in args or not isinstance(args["kamer_of_apparaat"], str):
                return {"ok": False, "fout_nl": "Voor welke kamer of lamp?"}
            states = self._fetch_ha_states(url, token, force_fresh=True)
            lights = self._resolve_ha_light_targets(states, target)
            if not lights:
                return {"ok": False, "fout_nl": "Ik kon niet alle gevraagde lampen vinden of bereiken. Ik heb niets gewijzigd."}
            request = native_text().voice_light_body(actie, list(lights), waarde)
            if request is None:
                return {"ok": False, "fout_nl": "Welke helderheid tussen 1 en 100 procent bedoel je?"}
            svc, body = request
            eids = body["entity_id"]
            uncertain = "Ik kan de stand van de lampen niet bevestigen. Controleer die eerst, ik herhaal de opdracht niet."
            try:
                status = self._ha_post(url, token, f"/api/services/light/{svc}", body)
                if not 200 <= status < 300:
                    return {"ok": False, "verified": False, "fout_nl": uncertain}
                rows = self._readback_entity_states(url, token, eids)
            except (OSError, ValueError):
                return {"ok": False, "verified": False, "fout_nl": uncertain}
            return native_text().voice_light_proof(lights, svc, body, rows, uncertain)

        if actie not in {"stel_thermostaat_in", "activeer_scene"}:
            return {"ok": False, "fout_nl": f"Onbekende huisactie: {actie}"}
        climate = actie == "stel_thermostaat_in"
        if not allow_effects:
            device = "thermostaten" if climate else "scènes"
            return {"ok": False, "fout_nl": f"Bedienen van {device} staat uit."}
        if climate:
            m_num = re.search(r"\d+(?:[.,]\d+)?", waarde)
            if not m_num:
                return {"ok": False, "fout_nl": "Geef een geldige temperatuur tussen 10 en 26 graden op."}
            temp_c = float(m_num.group(0).replace(",", "."))
            if not (10.0 <= temp_c <= 26.5):
                return {"ok": False, "fout_nl": "Temperatuur moet veilig tussen 10 en 26,5 °C liggen."}
        states = self._fetch_ha_states(url, token, force_fresh=True)
        try:
            matches = rank_ha_entities(
                states, "climate." if climate else "scene.", target if climate else target or waarde,
                exclude_unavailable=True, exclude_unknown=True, unique=True,
            )
        except AmbiguousHomeTarget:
            return {"ok": False, "fout_nl": "Meerdere apparaten passen. Welk doel bedoel je?"}
        if not matches:
            device = "thermostaat" if climate else "scène"
            where = target or ("huis" if climate else waarde)
            return {"ok": False, "fout_nl": f"Geen {device} gevonden voor '{where}'."}
        eid = str(matches[0]["entity_id"])
        name = (matches[0].get("attributes") or {}).get("friendly_name") or eid
        if not climate:
            code = self._ha_post(url, token, "/api/services/scene/turn_on", {"entity_id": eid})
            return {"ok": 200 <= code < 300, "scene": name}
        from eva.application.task_runtime import engine

        native = engine()
        source = matches[0].get("attributes", {})
        wire = native.ha_climate_target(source, temp_c)
        if wire is None:
            return {"ok": False, "verified": False, "fout_nl": "De temperatuureenheid van de thermostaat is onduidelijk."}
        code = self._ha_post(
            url, token, "/api/services/climate/set_temperature", {"entity_id": eid, "temperature": wire}
        )
        if not 200 <= code < 300:
            return {"ok": False, "fout_nl": f"Home Assistant weigerde thermostaatactie (HTTP {code})."}
        rb = self._readback_entity_states(url, token, [eid])
        fresh = rb[0] if rb and rb[0].get("state") not in ("unknown", "unavailable") else {}
        verified, readback_c = native.ha_climate_readback(source, fresh.get("attributes"), wire)
        return {
            "ok": True, "thermostaat": name, "ingesteld_op_c": temp_c,
            "verified": verified, "readback_target_c": readback_c,
        }

    def _exec_fast_skill_or_vault_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        hub = self._hub()
        soort = str(args.get("soort") or "run_capability").strip().lower()
        naam = str(args.get("naam_of_id") or "").strip()
        raw_params = str(args.get("parameters_json") or "{}").strip() or "{}"

        if soort == "list_capabilities":
            caps = hub.list_capabilities()
            return {
                "ok": True,
                "vaardigheden": caps,
                "kluis_diensten": hub.list_services(),
                "kennisbank_items": hub.list_knowledge_bank_items(),
            }

        if soort not in {"knowledge_bank", "vault_service", "family_board", "spatial_card"}:
            return hub.handle_capability_tool({"action": "run", "capability_id": naam, "params_json": raw_params})

        try:
            parsed = json.loads(raw_params)
        except ValueError:
            parsed = None
        p_dict = parsed if isinstance(parsed, dict) else {}
        if soort == "knowledge_bank":
            op = str(args.get("operatie") or "zoeken").strip().lower()
            if op not in {"opslaan", "zoeken", "overzicht", "verwijder"}:
                op = "zoeken"
            return hub.handle_knowledge_bank_tool(
                {
                    "action": op,
                    "titel": str(p_dict.get("titel") or naam),
                    "inhoud_of_zoekterm": str(
                        p_dict.get("inhoud")
                        or p_dict.get("inhoud_of_zoekterm")
                        or p_dict.get("zoekterm")
                        or naam
                    ),
                    "categorie": str(p_dict.get("categorie") or "overig"),
                }
            )

        if soort == "vault_service":
            op = str(args.get("operatie") or "summary").strip()
            return hub.execute_service(naam, op, p_dict)

        if soort == "family_board":
            return hub.handle_family_board_tool(
                {
                    "actie": str(args.get("operatie") or p_dict.get("actie") or "overzicht"),
                    "tekst": str(p_dict.get("tekst") or naam),
                    "voor_wie": str(p_dict.get("voor_wie") or "Gezin"),
                    "detail": str(p_dict.get("detail") or ""),
                }
            )

        return hub.handle_spatial_card_tool(p_dict)

    # ------------------------------------------------------------------
    # 2. Conversational Stage Fast-Path (`<250ms` for unambiguous turns)
    # ------------------------------------------------------------------

    def _active_speaker(self, name: str, member_id: str) -> dict[str, Any] | None:
        """A shared display name never selects a personal destination or an elevated role."""
        from eva.application.household_head_settings import HouseholdHeadSettings

        settings = HouseholdHeadSettings(self.runtime_root / "work" / "model-providers")
        matches = [
            m for m in settings.status().get("members", [])
            if isinstance(m, dict) and m.get("status") == "active" and m.get("member_id")
            and str(m.get("display_name") or "").strip().casefold() == name.strip().casefold()
            and (not member_id or m["member_id"] == member_id)
        ]
        return matches[0] if len(matches) == 1 else None

    def try_fast_conversational_turn(
        self,
        raw_text: str,
        *,
        owner_name: str = "Jaap",
        speaker_member_id: str = "",
        guest_mode: bool = False,
        allow_home_assistant: bool = True,
        current_task_id: str = "",
    ) -> dict[str, Any] | None:
        """Attempt sub-second verified execution for unambiguous HA or saved-skill turns.

        Returns `None` whenever the turn involves open-ended reasoning, memory recall,
        creating new skills, or multi-part questions so Living Core handles those deeply.
        """
        text = (raw_text or "").split("\n[Eerder in dit lopende spraakgesprek:", 1)[0].strip()
        if not text or len(text) > 280:
            return None
        low = text.lower()

        # Reuse the public, side-effect-free calculator before loading tools.
        from eva.operations.spoken_numbers import dashboard_number
        started = time.monotonic()
        if answer := dashboard_number(text):
            return {"reply_text": answer, "fastpath_kind": "local_number",
                    "latency_ms": round((time.monotonic() - started) * 1000)}

        route = native_text().fast_voice_route(low, owner_name, guest_mode)
        if "reply_text" in route:
            return {**route, "latency_ms": round((time.monotonic() - started) * 1000)}
        if not route or guest_mode:
            return None
        if b_kind := route.get("briefing"):
            from eva.operations.personal_briefing_daemon import PersonalBriefingService

            t0_b = time.monotonic()
            wants_tg = route["telegram"]
            c_mem = self._active_speaker(owner_name, speaker_member_id)
            if c_mem is None or str(c_mem.get("role") or "") not in {"gezinshoofd", "gezin", "familie_extern"}:
                return None
            c_mid = str(c_mem["member_id"])
            c_role = str(c_mem["role"])
            b_res = PersonalBriefingService(self.runtime_root, hub=self._hub()).build_and_deliver_briefing(
                kind=b_kind,
                target_person=c_mid,
                caller_member_id=c_mid,
                caller_role=c_role,
                deliver_telegram=wants_tg,
            )
            if b_res.get("ok"):
                tg_note = ""
                if wants_tg:
                    tg_note = (" Ook naar Telegram gestuurd." if b_res.get("telegram_delivered")
                               else " De bezorging via Telegram is niet bevestigd.")
                return {
                    "reply_text": f"{b_res['text_nl']}{tg_note}",
                    **({"verified": bool(b_res.get("telegram_delivered"))} if wants_tg else {}),
                    "fastpath_kind": f"personal_briefing_{b_kind}",
                    "latency_ms": max(1, round((time.monotonic() - t0_b) * 1000)),
                }

        if not route.get("continue"):
            return None
        if route["skill"] and (hit := self._try_fast_saved_capability(text, low)) is not None:
            return hit
        if (hit := self._try_fast_family_board_turn(text, low, owner_name=owner_name)) is not None:
            return hit
        if allow_home_assistant:
            hit = self._try_fast_headless_ha_pairing_turn(
                low, owner_name=owner_name, speaker_member_id=speaker_member_id,
            )
            if hit is not None:
                return hit
        hit = self._try_fast_system_and_status_turn(text, low, owner_name=owner_name, current_task_id=current_task_id)
        if hit is not None:
            return hit
        if allow_home_assistant:
            hit = self._try_fast_home_assistant_turn(text, low, owner_name=owner_name)
            if hit is not None and not hit.get("needs_model"):
                return hit
        return None

    def _try_fast_headless_ha_pairing_turn(
        self, low: str, *, owner_name: str, speaker_member_id: str = ""
    ) -> dict[str, Any] | None:
        """Drive Zero-UI Home Assistant Config Flow discovery & pairing locally (<150ms, gezinshoofd only)."""
        is_btn = bool(
            re.search(r"\b(?:op\s+de\s+(?:ronde\s+)?(?:hue[- ]?)?knop\s+gedrukt|knop\s+(?:is\s+)?ingedrukt)\b", low)
        )
        m_pair = re.search(
            r"\b(?:koppel|verbind|installeer)\s+(?:mijn\s+|de\s+|het\s+|onze\s+)?("
            r"philips\s+hue|hue(?:\s+bridge|\s+lamp\w*)?|p1[- ]?meter|slimme\s+meter|dsmr|homewizard(?:\s+p1)?|"
            r"sonos(?:\s+speaker\w*)?|chromecast|google\s+cast|nest\s+hub|shelly|esphome|reolink|tradfri|ikea\s+lamp\w*|matter"
            r")\b",
            low,
        )
        is_disc = bool(
            re.search(
                r"\b(?:welke\s+nieuwe\s+(?:slimme\s+)?apparaten\s+zie\s+je|zoek\s+nieuwe\s+(?:slimme\s+)?apparaten|"
                r"ontdek\s+nieuwe\s+apparaten|scan\s+(?:naar\s+)?nieuwe\s+slimme\s+apparaten)\b",
                low,
            )
        )
        if not (is_btn or m_pair or is_disc):
            return None
        from eva.operations.ha_headless_pairing import HeadlessHaPairingService

        c_mem = self._active_speaker(owner_name, speaker_member_id)
        if c_mem is None or str(c_mem.get("role") or "") != "gezinshoofd":
            return None
        t0 = time.monotonic()
        svc = HeadlessHaPairingService(self.runtime_root, hub=self._hub())
        try:
            if is_disc:
                res = svc.discover_flows()
                flows = list(res.get("flows") or [])
                reply = str(flows[0]["spoken_offer_nl"]) if len(flows) == 1 else str(res.get("summary_nl") or "")
                return {
                    "reply_text": reply,
                    "fastpath_kind": "ha_headless_discover",
                    "latency_ms": max(1, round((time.monotonic() - t0) * 1000)),
                }
            target_q = "knop" if is_btn else str(m_pair.group(1) if m_pair else "")
            res_p = svc.start_or_advance_pairing(target_q)
            return {
                "reply_text": str(res_p.get("summary_nl") or "Koppelstap uitgevoerd."),
                "fastpath_kind": f"ha_headless_pair_{res_p.get('status') or 'step'}",
                "latency_ms": max(1, round((time.monotonic() - t0) * 1000)),
            }
        except (PermissionError, ValueError) as exc:
            return {
                "reply_text": str(exc),
                "fastpath_kind": "ha_headless_pair_blocked",
                "latency_ms": max(1, round((time.monotonic() - t0) * 1000)),
            }

    def _try_fast_system_and_status_turn(
        self, text: str, low: str, *, owner_name: str, current_task_id: str = "",
    ) -> dict[str, Any] | None:
        """Load the hub only for a matching, read-only status request."""
        t0 = time.monotonic()
        native = native_text()
        query = native.voice_status_query(low)
        if not query:
            return None
        kind, expanded = query
        hub = self._hub()
        tab = ""
        if kind in {"tasks", "screen"}:
            items = hub.get_task_ledger(stage_only=True, exclude_task_id=current_task_id).get("items") or []
            screen = kind == "screen"
            count = len(hub.list_creations(include_hidden=False)) if screen else 0
            reply, tab = native.voice_screen_reply(items, screen, expanded, count)
            tag = "screen_ui_open" if screen else "tasks_status_check"
            ms = max(1, round((time.monotonic() - t0) * 1000))
        elif kind == "health":
            diag = hub.aide2.diagnose_and_self_heal(auto_repair=False)
            ms = max(1, round((time.monotonic() - t0) * 1000))
            reply = native.voice_health(diag, expanded, ms, _fmt_nl_num)
            tag = "system_health_check"
        else:
            overview = hub.discover_overview(scan_lan=expanded)
            creations = hub.list_creations(include_hidden=True)
            ms = max(1, round((time.monotonic() - t0) * 1000))
            reply = native.voice_overview(overview, creations, low, expanded, ms)
            tag = "overview_fast_check"
        return {
            "reply_text": reply, "fastpath_kind": tag, "stage_refresh": bool(tab), "latency_ms": ms,
            **({"open_spatial_tab": tab} if tab else {}),
        }

    def _try_fast_family_board_turn(
        self, text: str, low: str, *, owner_name: str
    ) -> dict[str, Any] | None:
        plan = native_text().voice_groceries(text, low)
        if not plan:
            return None
        t0 = time.monotonic()
        hub = self._hub()
        action, items = plan
        labels = []
        error = ""
        if action == "read":
            board = hub.get_family_board()
            labels = [str(g["label"]) for g in board.get("groceries") or [] if not g.get("done") and g.get("label")]
            error = str(board.get("grocery_error") or "")
        else:
            who = owner_name if owner_name in {"Jaap", "Lola"} else "Gezin"
            for item in items:
                label = item[0].upper() + item[1:] if action == "add" else item
                result = hub.handle_family_board_tool({
                    "actie": "boodschap_toevoegen" if action == "add" else "boodschap_afvinken",
                    "tekst": label, "voor_wie": who, "detail": "",
                })
                if not result.get("ok"):
                    if action == "check":
                        return {"reply_text": result.get("message_nl") or "Boodschap niet afgevinkt.", "stage_refresh": False}
                    done = f"{', '.join(labels)} staat al op de lijst. " if labels else ""
                    rest = ", ".join(items[len(labels):])
                    return {"reply_text": f"{done}Voor {rest} heb ik geen bevestiging.", "stage_refresh": bool(labels)}
                labels.append(label)
        result = native_text().grocery_reply(action, labels, error)
        result["latency_ms"] = max(1, round((time.monotonic() - t0) * 1000))
        return result

    @staticmethod
    def _extract_expected_param_keys(python_code: str) -> list[str]:
        try:
            tree = ast.parse(python_code)
        except SyntaxError:
            return []
        keys = {}
        for node in ast.walk(tree):
            match node:
                case ast.Call(func=ast.Attribute(value=ast.Name(id="params"), attr="get"),
                              args=[ast.Constant(value=str(key)), *_]):
                    pass
                case ast.Subscript(value=ast.Name(id="params"), slice=ast.Constant(value=str(key))):
                    pass
                case _:
                    continue
            if key != "self_test":
                keys[key] = None
        return list(keys)

    def _try_fast_saved_capability(self, text: str, low: str) -> dict[str, Any] | None:
        hub = self._hub()
        matched_cap = native_text().voice_skill(hub.list_capabilities() or (), low)
        if matched_cap is None:
            return None

        cid = str(matched_cap["capability_id"])
        cap_file = hub.capabilities_dir / f"{cid}.json"
        if not cap_file.is_file():
            return None
        try:
            rec = json.loads(cap_file.read_text(encoding="utf-8"))
        except Exception:
            return None
        code = str(rec.get("python_code") or "")
        param_keys = self._extract_expected_param_keys(code)

        params = native_text().voice_skill_inputs(text, low, param_keys)
        if params is None:
            return None

        t0 = time.monotonic()
        res = hub.handle_capability_tool(
            {
                "action": "run",
                "capability_id": cid,
                "params_json": json.dumps(params),
            }
        )
        if not res.get("ok") or not isinstance(res.get("output"), dict):
            return None

        out = res["output"]
        elapsed_ms = round((time.monotonic() - t0) * 1000)

        # Emit a live Generative Spatial Card for the verified skill execution!
        try:
            card_metrics = native_text().voice_metrics(out, _fmt_nl_num)
            if card_metrics:
                hub.handle_spatial_card_tool(
                    {
                        "kaart_type": "metrics_overzicht",
                        "titel": str(matched_cap.get("title") or cid.replace("_", " ").capitalize())[:90],
                        "ondertitel": f"Live berekend via Python-skill '{cid}' ({elapsed_ms} ms)",
                        "accent": "emerald",
                        "metrics_json": json.dumps(card_metrics, ensure_ascii=False),
                        "items_json": "[]",
                        "acties_json": "[]",
                    }
                )
        except Exception:
            pass

        # Natural spoken Dutch formatting of verified skill output
        reply_nl = self._format_capability_output_nl(cid, params, out)
        return {
            "reply_text": reply_nl,
            "fastpath_kind": "saved_capability",
            "capability_id": cid,
            "stage_refresh": True,
            "latency_ms": elapsed_ms,
        }

    @staticmethod
    def _format_capability_output_nl(cid: str, params: Mapping[str, Any], out: Mapping[str, Any]) -> str:
        return native_text().voice_skill_reply(cid, dict(params), dict(out), _fmt_nl_num)

    def _home_read(
        self, action: str, room: str, states: list[dict[str, Any]], owner_name: str | None,
    ) -> dict[str, Any] | None:
        return native_text().voice_home_read(
            action, room, states, self._rank_entities, _fmt_nl_num, _WEATHER_STATE_NL, owner_name,
        )

    def verified_home_read(self, text: str) -> str | None:
        """Only for an independently verified owner and a complete, single read.

        Use the existing whole-turn recognizers for measurements. A room name
        requires a registry lookup and stays on the normal Core path.
        """
        from datetime import date
        from eva.operations.spoken_fact_request import indoor_measurement, parse_fact

        low = " ".join(text.casefold().split()).rstrip("?.!")
        low = re.sub(r"^eva[,]? ", "", low)
        indoor = indoor_measurement(low)
        weather = parse_fact(low, date.today())
        if indoor and indoor["room"] in {"huis", "thuis", "binnen"} and not indoor["humidity"]:
            action = "lees_klimaat"
        elif weather and weather.kind == "weather" and weather.day is None and weather.focus == "summary":
            action = "lees_weer"
        elif re.fullmatch(r"welke lampen staan (?:er )?aan(?: (?:in huis|thuis|binnen))?", low):
            action = "lees_status"
        else:
            return None

        try:
            ha = self._ha_connection_params()
            if not ha:
                return None
            url, token, _ = ha
            with self._states_lock:
                generation = self._states_generation
            states = self._fetch_ha_states(url, token, force_fresh=True)
            with self._states_lock:
                if generation != self._states_generation:
                    return None
            if action == "lees_status":
                from eva.providers.house_lights import is_individual_light

                rows = [
                    row for row in states if row["entity_id"].startswith("light.")
                    and is_individual_light(row["entity_id"], row.get("attributes", {}))
                ]
                known = [row for row in rows if row.get("state") in {"on", "off"}]
                if not known:
                    return None
                result = self._home_read(action, "", known, "")
                if not result:
                    return None
                missing = len(rows) - len(known)
                if missing:
                    count = sum(row["state"] == "on" for row in known)
                    return f"Home Assistant meldt {count} lampen aan. Van {missing} lampen is de stand onbekend."
                return result.get("reply_text")

            outside = action == "lees_weer"
            rows = rank_ha_entities(states, "weather." if outside else "climate.", "")
            if not rows or (outside and len(rows) != 1):
                return None
            values = []
            for row in rows:
                if row.get("state") in {None, "", "unknown", "unavailable"}:
                    return None
                if outside and row["state"] not in _WEATHER_STATE_NL:
                    return None
                attrs = row.get("attributes")
                if not isinstance(attrs, dict) or attrs.get("temperature_unit", "°C") != "°C":
                    return None
                current = attrs.get("temperature" if outside else "current_temperature")
                if not isinstance(current, (float, int)) or isinstance(current, bool) or not -50 <= current <= 60:
                    return None
                values.append(float(current))
            if len(values) > 1:
                from eva.operations.spoken_facts import _fmt

                low_temp, high_temp = _fmt(min(values)), _fmt(max(values))
                if low_temp == high_temp:
                    return f"De thermostaten meten allemaal {low_temp} graden."
                return f"De thermostaten meten tussen {low_temp} en {high_temp} graden."
            result = self._home_read(action, "", rows, None if outside else "")
            return result.get("samenvatting_nl" if outside else "reply_text") if result else None
        except (OSError, ValueError, TypeError, OverflowError):
            return None

    def _try_fast_home_assistant_turn(
        self, text: str, low: str, *, owner_name: str
    ) -> dict[str, Any] | None:
        ha = self._ha_connection_params()
        if ha is None:
            return None
        url, token, allow_effects = ha
        t0 = time.monotonic()

        room = detect_room_in_text(low) or ""
        native = native_text()
        plan = native.voice_read_plan(low, room)
        if plan:
            states = self._fetch_ha_states(url, token)
            for action in plan:
                reply = self._home_read(action, room, states, owner_name)
                if reply is not None:
                    reply["latency_ms"] = round((time.monotonic() - t0) * 1000)
                    return reply

        # Let Core bind the current principal and resolve the exact registered
        # room before acting. A name match here could include other rooms.
        from eva.providers.house_lights import light_request
        if light_request(text) is not None:
            return None
        parsed = self._parse_natural_light_command(low) if allow_effects else None
        if not parsed:
            return None
        actie, target, dim_val = parsed
        if not target or target in {"huis", "alles", "all", "thuis"}:
            return None
        result = self._exec_fast_smart_home_tool({"actie": actie, "kamer_of_apparaat": target, "waarde": dim_val})
        reply = native.voice_light_reply(actie, dim_val, result)
        reply["latency_ms"] = round((time.monotonic() - t0) * 1000)
        return reply

    @staticmethod
    def _parse_natural_light_command(low: str) -> tuple[str, str, str] | None:
        return native_text().voice_light(low or "", detect_room_in_text)

    @staticmethod
    def _resolve_ha_light_targets(states: list[dict[str, Any]], target: str) -> dict[str, str]:
        """Resolve the entire request before any effect. Never expand a partial device name to a room."""
        from eva.providers.house_lights import is_individual_light

        def admitted():
            for row in states:
                eid = row["entity_id"]
                if not eid.startswith("light.") or is_forbidden_ha_domain(eid):
                    continue
                attrs = row.get("attributes", {})
                if is_individual_light(eid, attrs):
                    yield eid, str(attrs.get("friendly_name") or eid), row.get("state") in {"on", "off"}

        parts = re.split(r"\s+(?:en|and)\s+|\s*,\s*", target.casefold())
        return native_text().voice_light_targets(admitted(), parts, _ROOM_SYNONYMS)


def ha_daily_forecast(url: str, token: str, entity: str) -> dict[str, Any] | None:
    """Read the selected weather station without allowing arbitrary service calls."""
    if not re.fullmatch(r"weather\.[a-z0-9_]+", entity):
        return None
    status, _, raw = ha_http_request(
        url, token, "POST", "/api/services/weather/get_forecasts?return_response",
        body={"entity_id": entity, "type": "daily"}, timeout=0.8, max_bytes=128*1024,
    )
    if status != 200:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError):
        return None
    return data if isinstance(data, dict) else None


def ha_list_all_states(base_url: str, token: str, *, timeout: float = 4.0) -> list[dict[str, Any]]:
    """Read current Home Assistant entity states via shared pooled LAN HTTP client."""
    st, _, raw = ha_http_request(base_url, token, "GET", "/api/states", timeout=timeout)
    parsed = _ha_response(raw) if st == 200 else None
    return [r for r in parsed if isinstance(r, dict)] if isinstance(parsed, list) else []


def ha_invoke_service(
    base_url: str,
    token: str,
    domain: str,
    service: str,
    payload: Mapping[str, Any],
    *,
    timeout: float = 6.0,
) -> bool:
    """Invoke a Home Assistant domain service via shared pooled LAN HTTP client."""
    clean_dom = re.sub(r"[^a-z0-9_]+", "", (domain or "").lower())
    clean_svc = re.sub(r"[^a-z0-9_]+", "", (service or "").lower())
    if not clean_dom or not clean_svc or is_forbidden_ha_domain(clean_dom):
        return False
    st, _, _ = ha_http_request(
        base_url,
        token,
        "POST",
        f"/api/services/{clean_dom}/{clean_svc}",
        body=payload,
        timeout=timeout,
    )
    return 200 <= st < 300


__all__ = [
    "ApplianceFastPathEngine",
    "LocalDutchWakeWordDaemon",
    "ha_invoke_service",
    "ha_list_all_states",
]

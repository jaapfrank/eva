"""Sub-second LAN Fast-Path & Offline Dutch 'Hé Eva' Wake-Word Engine for Eva's 3D Stage.

Provides two critical capabilities without touching external cloud LLM queues when not needed:
1. `LocalDutchWakeWordDaemon`: Runs a warm, offline Dutch Vosk model (`vosk-model-small-nl-0.22`)
   inside an isolated persistent Python worker subprocess (`0` third-party AST imports in
   `eva.operations`, `0` cloud audio uploads, `<35ms` inference per 1.2s 16 kHz PCM clip) so
   GMS-free Android 9 displays (`UC-Display-SE-21`) and all browsers can wake hands-free on
   `"Hé Eva"` / `"Hey Eva"` / `"Hoi Eva"` with zero continuous WebRTC cost.
2. `ApplianceFastPathEngine`: Executes unambiguous Home Assistant reads/controls (`<95ms` LAN
   round-trip with domain safety blocklist & readback verification) and already-verified custom
   Python skills (`<120ms` sandbox execution, bypassing the 60s+ background digital worker).
"""

from __future__ import annotations

import ast
import base64
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any, Mapping
import urllib.request
from urllib.parse import urlsplit
import zipfile

from eva.adapters.connectors.home_assistant_rooms import (
    ROOM_SYNONYMS as _ROOM_SYNONYMS,
    detect_room_in_text,
    ha_http_request,
    normalize_room_tokens,
    rank_ha_entities,
)
from eva.domain.lean_policy_gate import is_forbidden_ha_domain
from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub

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

_WAKE_RE = re.compile(
    r"(?:^|\b)(?:h[eéè]y?|hee|hij|hi|ey|ei|hoi|hallo|dag|lieve|luister|ok[eé])[\s,.:;-]+(?:eva|efa)\b[\s,!.:?-]*(.*)$",
    re.IGNORECASE,
)
_SLEEP_RE = re.compile(
    r"\b(?:stop\s+eva|slaap\s+lekker(?:\s+eva)?|tot\s+zo(?:\s+eva)?|pauzeer\s+eva|welterusten\s+eva)\b",
    re.IGNORECASE,
)

# Isolated persistent subprocess script preferring local `faster-whisper` (base int8, 0 cloud tokens)
# with clean fallback to `vosk` when `faster_whisper` is not installed.
_VOSK_WORKER_SCRIPT = r"""
from array import array as _pcm_array
import base64
import json
import os
import sys

vosk_model_path = sys.argv[1] if len(sys.argv) > 1 else ""
whisper_dir = sys.argv[2] if len(sys.argv) > 2 else ""


def _normalize_far_field_pcm16(raw_pcm: bytes) -> tuple[bytes, int]:
    # Boost quiet far-field wall/room speech (peak 320..18000) cleanly up to ~21000 without amplifying silence
    n_bytes = len(raw_pcm) - (len(raw_pcm) % 2)
    if n_bytes < 4:
        return raw_pcm, 0
    samples = _pcm_array("h")
    samples.frombytes(raw_pcm[:n_bytes])
    if not samples:
        return raw_pcm, 0
    peak = max(abs(min(samples)), abs(max(samples)))
    if peak < 320 or peak >= 18000:
        return raw_pcm, peak
    gain = min(6.0, 21000.0 / float(peak))
    if gain <= 1.15:
        return raw_pcm, peak
    out = _pcm_array("h", (max(-32768, min(32767, int(s * gain))) for s in samples))
    return out.tobytes(), peak


whisper_model = None
np_mod = None
engine_name = ""

try:
    import numpy as _np
    from faster_whisper import WhisperModel

    os.makedirs(whisper_dir or ".", exist_ok=True)
    threads = max(2, min(6, (os.cpu_count() or 4) // 2))
    whisper_model = WhisperModel(
        "base",
        device="cpu",
        compute_type="int8",
        cpu_threads=threads,
        download_root=whisper_dir or None,
    )
    np_mod = _np
    engine_name = "faster-whisper-base"
except Exception:
    whisper_model = None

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

for raw_line in sys.stdin:
    line = raw_line.strip()
    if not line:
        continue
    try:
        req = json.loads(line)
        pcm, raw_peak = _normalize_far_field_pcm16(base64.b64decode(req.get("pcm_b64") or ""))
        if whisper_model is not None and np_mod is not None:
            # Guard against Whisper prompt-echo hallucinations on pure silence/hum
            if raw_peak < 900:
                sys.stdout.write(
                    json.dumps(
                        {"ok": True, "engine": engine_name, "grammar_text": "", "eva_conf": 0.0, "full_text": ""}
                    )
                    + "\n"
                )
                sys.stdout.flush()
                continue
            n_b = len(pcm) - (len(pcm) % 2)
            audio_f32 = np_mod.frombuffer(pcm[:n_b], dtype=np_mod.int16).astype(np_mod.float32) / 32768.0
            is_full_transcribe = req.get("mode") == "transcribe"
            req_lang = str(req.get("language") or "nl").strip().lower()[:4] or "nl"
            req_prompt = str(
                req.get("initial_prompt")
                or ("Nederlands gesprek met Eva." if is_full_transcribe else "Nederlands gesprek met Eva, niet even.")
            ).strip()
            segs, _ = whisper_model.transcribe(
                audio_f32,
                language=req_lang,
                beam_size=2 if is_full_transcribe else 1,
                best_of=1,
                temperature=0.0,
                without_timestamps=True,
                max_new_tokens=160 if is_full_transcribe else 32,
                vad_filter=False,
                condition_on_previous_text=False,
                initial_prompt=req_prompt,
            )
            parts = []
            for seg in segs:
                if float(getattr(seg, "no_speech_prob", 0.0)) > 0.72:
                    continue
                if float(getattr(seg, "avg_logprob", 0.0)) < -1.45:
                    continue
                t = (getattr(seg, "text", "") or "").strip()
                if t:
                    parts.append(t)
            full_text = " ".join(parts).strip()
            has_eva = "eva" in full_text.lower()
            sys.stdout.write(
                json.dumps(
                    {
                        "ok": True,
                        "engine": engine_name,
                        "grammar_text": "",
                        "eva_conf": 0.95 if has_eva else 0.0,
                        "full_text": full_text,
                    }
                )
                + "\n"
            )
            sys.stdout.flush()
            continue

        assert rec_full is not None and rec_gram is not None
        if req.get("mode") == "transcribe":
            rec_full.Reset()
            rec_full.AcceptWaveform(pcm)
            full_res = json.loads(rec_full.FinalResult() or "{}")
            full_text = (full_res.get("text") or "").strip()
            sys.stdout.write(json.dumps({"ok": True, "engine": engine_name, "full_text": full_text}) + "\n")
            sys.stdout.flush()
            continue

        rec_gram.Reset()
        rec_gram.AcceptWaveform(pcm)
        gram_res = json.loads(rec_gram.FinalResult() or "{}")
        gram_text = (gram_res.get("text") or "").strip()
        words = gram_res.get("result") or []
        eva_confs = [float(w.get("conf", 0.0)) for w in words if w.get("word") == "eva"]
        best_eva_conf = max(eva_confs) if eva_confs else 0.0

        full_text = ""
        if (best_eva_conf >= 0.35 and "eva" in gram_text.split()) or raw_peak >= 3500:
            rec_full.Reset()
            rec_full.AcceptWaveform(pcm)
            full_res = json.loads(rec_full.FinalResult() or "{}")
            full_text = (full_res.get("text") or "").strip()

        sys.stdout.write(
            json.dumps(
                {
                    "ok": True,
                    "engine": engine_name,
                    "grammar_text": gram_text,
                    "eva_conf": round(best_eva_conf, 3),
                    "full_text": full_text,
                }
            )
            + "\n"
        )
        sys.stdout.flush()
    except Exception as exc:
        sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}) + "\n")
        sys.stdout.flush()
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


class LocalDutchWakeWordDaemon:
    """Zero-cloud offline 16 kHz PCM wake-word detector ('Hé Eva'), preferring native Rust/ONNX (#77)."""

    MODEL_URL = "https://alphacephei.com/vosk/models/vosk-model-small-nl-0.22.zip"
    MODEL_DIR_NAME = "vosk-model-small-nl-0.22"
    RUST_EDGE_BIN = Path("/usr/local/bin/eva-edge-rs")
    IDLE_REAP_SECONDS = 120.0
    STT_IDLE_REAP_SECONDS = 60.0

    def __init__(self, runtime_root: Path, *, auto_warm: bool = False) -> None:
        import atexit

        self.runtime_root = Path(runtime_root)
        self.wake_dir = self.runtime_root / "wakeword"
        self.sherpa_dir = self.wake_dir / "sherpa"
        self.model_dir = self.wake_dir / self.MODEL_DIR_NAME
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._proc_is_rust = False
        self._stt_proc: subprocess.Popen[str] | None = None
        self._available: bool | None = None
        self._download_started = False
        self._last_used_mono = 0.0
        self._stt_last_used_mono = 0.0
        self._reaper_running = False
        atexit.register(self.close)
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
            self._ensure_worker_locked()

    def close(self) -> None:
        with self._lock:
            proc = self._proc
            stt_proc = self._stt_proc
            self._proc = None
            self._proc_is_rust = False
            self._stt_proc = None
        self._terminate_proc(proc)
        self._terminate_proc(stt_proc)

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen[str] | None) -> None:
        if proc is None:
            return
        try:
            if proc.poll() is None:
                if os.name != "nt":
                    import signal

                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    except OSError:
                        proc.terminate()
                else:
                    proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    if os.name != "nt":
                        import signal

                        try:
                            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                        except OSError:
                            proc.kill()
                    else:
                        proc.kill()
        except Exception:
            pass

    def _ensure_reaper_locked(self) -> None:
        if self._reaper_running:
            return
        self._reaper_running = True

        def _reap_loop() -> None:
            try:
                while True:
                    time.sleep(30.0)
                    stale_proc: subprocess.Popen[str] | None = None
                    stale_stt: subprocess.Popen[str] | None = None
                    now = time.monotonic()
                    with self._lock:
                        if self._proc is not None and self._proc.poll() is not None:
                            self._proc = None
                            self._proc_is_rust = False
                        elif self._proc is not None and (now - self._last_used_mono) >= self.IDLE_REAP_SECONDS:
                            stale_proc = self._proc
                            self._proc = None
                            self._proc_is_rust = False

                        if self._stt_proc is not None and self._stt_proc.poll() is not None:
                            self._stt_proc = None
                        elif self._stt_proc is not None and (now - self._stt_last_used_mono) >= self.STT_IDLE_REAP_SECONDS:
                            stale_stt = self._stt_proc
                            self._stt_proc = None

                        if self._proc is None and self._stt_proc is None:
                            self._reaper_running = False
                            stop_loop = True
                        else:
                            stop_loop = False
                    if stale_proc is not None:
                        self._terminate_proc(stale_proc)
                    if stale_stt is not None:
                        self._terminate_proc(stale_stt)
                    if stop_loop:
                        return
            except Exception:
                with self._lock:
                    self._reaper_running = False

        threading.Thread(target=_reap_loop, daemon=True, name="eva-vosk-idle-reaper").start()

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

    def _spawn_python_worker_locked(self) -> tuple[subprocess.Popen[str] | None, str]:
        import importlib.util

        has_whisper = importlib.util.find_spec("faster_whisper") is not None
        if not has_whisper and not self._ensure_model_async_if_missing():
            return None, ""
        whisper_dir = self.wake_dir / "whisper"
        whisper_dir.mkdir(parents=True, exist_ok=True)
        try:
            proc = subprocess.Popen(  # noqa: S603 - pinned interpreter running inline offline recognizer
                [sys.executable, "-c", _VOSK_WORKER_SCRIPT, str(self.model_dir), str(whisper_dir)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
                start_new_session=(os.name != "nt"),
            )
            assert proc.stdout is not None
            ready_line = proc.stdout.readline().strip()
            info = json.loads(ready_line) if ready_line else {}
            if not info.get("ready"):
                self._terminate_proc(proc)
                return None, ""
            return proc, str(info.get("engine") or "vosk-nl-small")
        except Exception:
            return None, ""

    def _ensure_worker_locked(self) -> subprocess.Popen[str] | None:
        self._last_used_mono = time.monotonic()
        if self._proc is not None and self._proc.poll() is None:
            return self._proc

        # Prefer native Rust/ONNX Silero VAD + 3.3M Zipformer KWS (~50 MB RAM, <2% CPU, #77).
        if self._rust_assets_ready():
            cmd = [
                str(self.RUST_EDGE_BIN),
                "wake-worker",
                "--model-dir",
                str(self.sherpa_dir / "kws"),
                "--lib-dir",
                str(self.sherpa_dir / "lib"),
                "--threads",
                "1",
            ]
            vad_path = self.sherpa_dir / "silero_vad.onnx"
            if vad_path.is_file():
                cmd.extend(["--vad-model", str(vad_path)])
            try:
                proc = subprocess.Popen(  # noqa: S603 - pinned native eva-edge-rs binary
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    bufsize=1,
                    start_new_session=True,
                )
                assert proc.stdout is not None
                ready_line = proc.stdout.readline().strip()
                info = json.loads(ready_line) if ready_line else {}
                if info.get("ready"):
                    self._proc = proc
                    self._proc_is_rust = True
                    self._available = True
                    self._engine_name = str(info.get("engine") or "rust-sherpa-kws-3.3m")
                    self._ensure_reaper_locked()
                    return proc
                self._terminate_proc(proc)
            except Exception:
                pass

        proc, engine = self._spawn_python_worker_locked()
        if proc is None:
            self._available = False
            return None
        self._proc = proc
        self._proc_is_rust = False
        self._available = True
        self._engine_name = engine
        self._ensure_reaper_locked()
        return proc

    def _ensure_stt_worker_locked(self) -> subprocess.Popen[str] | None:
        self._stt_last_used_mono = time.monotonic()
        if self._stt_proc is not None and self._stt_proc.poll() is None:
            return self._stt_proc
        if self._proc is not None and not self._proc_is_rust and self._proc.poll() is None:
            self._last_used_mono = time.monotonic()
            return self._proc
        proc, _engine = self._spawn_python_worker_locked()
        if proc is None:
            return None
        self._stt_proc = proc
        self._ensure_reaper_locked()
        return proc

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
            "wake_phrases": ["Hé Eva", "Hey Eva", "Hoi Eva", "Hallo Eva"],
        }

    @staticmethod
    def _silero_vad_trim_pcm16(raw_pcm: bytes) -> tuple[bool, bytes]:
        """Zero-dependency (<0.1ms, 0 MB RAM) PCM16 peak energy pre-gate (#77).

        Real Silero VAD ONNX runs inside the isolated `eva-edge-rs wake-worker` subprocess so
        `eva2-appliance-wizard` never loads `libctranslate2`, `onnxruntime`, or `numpy` in-process.
        """
        try:
            import array

            n_b = len(raw_pcm) - (len(raw_pcm) % 2)
            if n_b < 3200:
                return False, raw_pcm
            samples = array.array("h")
            samples.frombytes(raw_pcm[:n_b])
            if sys.byteorder != "little":
                samples.byteswap()
            peak = max(abs(min(samples)), abs(max(samples))) if samples else 0
            if peak < 320:
                return False, b""
            return True, raw_pcm
        except Exception:
            return True, raw_pcm

    def check_pcm16_b64(
        self,
        audio_pcm_b64: str,
        *,
        language: str = "nl",
        initial_prompt: str = "Nederlands gesprek met Eva, niet even.",
    ) -> dict[str, Any]:
        t0 = time.monotonic()
        clean_b64 = (audio_pcm_b64 or "").strip()
        if not clean_b64:
            return {"ok": True, "detected": False, "latency_ms": 0}
        try:
            raw_pcm = base64.b64decode(clean_b64, validate=False)
        except Exception:
            return {"ok": False, "detected": False, "latency_ms": 0}
        if len(raw_pcm) < 4000 or len(raw_pcm) > 240_000:
            return {"ok": True, "detected": False, "latency_ms": 0}

        has_speech, trimmed_pcm = self._silero_vad_trim_pcm16(raw_pcm)
        if not has_speech:
            return {
                "ok": True,
                "detected": False,
                "engine": "silero-vad-gate",
                "latency_ms": round((time.monotonic() - t0) * 1000),
            }
        send_b64 = base64.b64encode(trimmed_pcm).decode("ascii") if trimmed_pcm and trimmed_pcm != raw_pcm else clean_b64

        with self._lock:
            proc = self._ensure_worker_locked()
            if proc is None or proc.stdin is None or proc.stdout is None:
                return {
                    "ok": True,
                    "detected": False,
                    "warming_up": not (self.model_dir / "conf").is_dir(),
                    "latency_ms": round((time.monotonic() - t0) * 1000),
                }
            try:
                proc.stdin.write(
                    json.dumps(
                        {
                            "pcm_b64": send_b64,
                            "language": (language or "nl").split("-", 1)[0].strip().lower()[:4] or "nl",
                            "initial_prompt": (initial_prompt or "Nederlands gesprek met Eva, niet even.").strip(),
                        }
                    )
                    + "\n"
                )
                proc.stdin.flush()
                resp_line = proc.stdout.readline().strip()
                res = json.loads(resp_line) if resp_line else {}
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                self._proc = None
                return {"ok": False, "detected": False, "latency_ms": round((time.monotonic() - t0) * 1000)}

        latency_ms = round((time.monotonic() - t0) * 1000)
        if "detected" in res:
            detected = bool(res.get("detected"))
            remainder = str(res.get("remainder_nl") or "").strip()
            if detected and not remainder:
                kw_end_ms = int(res.get("keyword_end_ms") or 0)
                dur_ms = int(res.get("audio_duration_ms") or (len(raw_pcm) * 1000 // 32000))
                if dur_ms - kw_end_ms >= 420:
                    start_ms = max(0, kw_end_ms - 120)
                    start_byte = (start_ms * 32) & ~1
                    tail_pcm = raw_pcm[start_byte:]
                    has_tail, _ = self._silero_vad_trim_pcm16(tail_pcm)
                    if has_tail and len(tail_pcm) >= 6400:
                        stt = self.transcribe_pcm16_b64(base64.b64encode(tail_pcm).decode("ascii"))
                        cand = str(stt.get("transcript") or "").strip()
                        cand = re.sub(r"^(?:h[eé]y?|hoi|hallo|ok[eé])?\s*(?:eva|efa)\b[\s,!.:?-]*", "", cand, flags=re.IGNORECASE).strip()
                        if len(cand) >= 3:
                            remainder = cand
                            latency_ms = round((time.monotonic() - t0) * 1000)
            return {
                "ok": bool(res.get("ok", True)),
                "detected": detected,
                "engine": str(res.get("engine") or getattr(self, "_engine_name", "rust-sherpa-kws-3.3m")),
                "wake_phrase": str(res.get("wake_phrase") or "") if detected else "",
                "remainder_nl": remainder,
                "sleep_requested": bool(res.get("sleep_requested")),
                "latency_ms": latency_ms,
            }

        gram_text = str(res.get("grammar_text") or "").replace("[unk]", "").strip()
        gram_text = re.sub(r"\s+", " ", gram_text)
        eva_conf = float(res.get("eva_conf") or 0.0)
        full_text = str(res.get("full_text") or "").strip()

        if eva_conf >= 0.58 and (_SLEEP_RE.search(gram_text) or _SLEEP_RE.search(full_text)):
            return {
                "ok": True,
                "detected": False,
                "sleep_requested": True,
                "transcript": full_text or gram_text,
                "latency_ms": latency_ms,
            }

        # Match Dutch wake phrase in either grammar decode OR full Dutch decode (handles "hij eva", "hee eva",
        # one-breath "Hey Eva, doe dit of dat", and utterance-initial "Eva ..."), while vetoing "even" false positives!
        gram_has_wake = bool(_WAKE_RE.search(gram_text)) and eva_conf >= 0.45
        full_has_wake = bool(_WAKE_RE.search(full_text)) or bool(
            re.match(r"^eva\b", full_text, re.IGNORECASE)
        )
        words = re.findall(r"[a-z]+", full_text.lower()) if full_text else []
        full_veto = bool(
            words
            and "eva" not in words
            and "efa" not in words
            and "even" in words
        )
        detected = (gram_has_wake or full_has_wake) and not full_veto
        wake_phrase_matched = (
            gram_text if gram_has_wake else ("eva" if full_has_wake else "")
        )
        remainder = ""
        if detected and full_text:
            m = re.search(r"\b(?:eva|efa)\b[\s,!.:?-]*(.*)$", full_text, re.IGNORECASE)
            if m:
                cand_rem = m.group(1).strip()
                if len(cand_rem) >= 3:
                    remainder = cand_rem

        return {
            "ok": True,
            "detected": detected,
            "engine": str(res.get("engine") or getattr(self, "_engine_name", "local")),
            "wake_phrase": wake_phrase_matched if detected else "",
            "remainder_nl": remainder,
            "sleep_requested": False,
            "latency_ms": latency_ms,
        }

    def transcribe_pcm16_b64(self, audio_pcm_b64: str) -> dict[str, Any]:
        """Transcribe a Dutch 16 kHz mono PCM16 utterance locally via offline Vosk NL (`<60ms`)."""
        t0 = time.monotonic()
        clean_b64 = (audio_pcm_b64 or "").strip()
        if not clean_b64:
            return {"ok": True, "transcript": "", "latency_ms": 0}
        try:
            raw_pcm = base64.b64decode(clean_b64, validate=False)
        except Exception:
            return {"ok": False, "transcript": "", "latency_ms": 0}
        if len(raw_pcm) < 3200 or len(raw_pcm) > 512_000:
            return {"ok": True, "transcript": "", "latency_ms": 0}

        with self._lock:
            proc = self._ensure_stt_worker_locked()
            if proc is None or proc.stdin is None or proc.stdout is None:
                return {
                    "ok": False,
                    "transcript": "",
                    "warming_up": not (self.model_dir / "conf").is_dir(),
                    "latency_ms": round((time.monotonic() - t0) * 1000),
                }
            try:
                proc.stdin.write(json.dumps({"mode": "transcribe", "pcm_b64": clean_b64}) + "\n")
                proc.stdin.flush()
                resp_line = proc.stdout.readline().strip()
                res = json.loads(resp_line) if resp_line else {}
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                if proc is self._stt_proc:
                    self._stt_proc = None
                if proc is self._proc:
                    self._proc = None
                    self._proc_is_rust = False
                return {"ok": False, "transcript": "", "latency_ms": round((time.monotonic() - t0) * 1000)}

        transcript = re.sub(r"\s+", " ", str(res.get("full_text") or "")).strip()
        return {
            "ok": bool(res.get("ok", True)),
            "transcript": transcript,
            "text": transcript,
            "latency_ms": round((time.monotonic() - t0) * 1000),
        }


class ApplianceFastPathEngine:
    """Sub-second LAN Home Assistant & Verified Custom Skill Executor."""

    def __init__(self, *, runtime_root: Path, ha_config_loader: Any) -> None:
        self.runtime_root = Path(runtime_root)
        self._load_ha_cfg = ha_config_loader
        self._states_cache: tuple[float, list[dict[str, Any]]] | None = None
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
        if 200 <= status < 300 and raw:
            try:
                return status, json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                return status, None
        return status, None

    def _readback_entity_states(
        self, url: str, token: str, entity_ids: list[str]
    ) -> list[dict[str, Any]]:
        """Read back live Home Assistant states after a write effect to verify actual outcome."""
        rows: list[dict[str, Any]] = []
        for eid in entity_ids[:4]:
            st, data = self._ha_request(url, token, "GET", f"/api/states/{eid}")
            if st == 200 and isinstance(data, dict):
                rows.append(data)
        return rows

    def _fetch_ha_states(self, url: str, token: str, *, force_fresh: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        if not force_fresh and self._states_cache is not None and (now - self._states_cache[0]) < 15.0:
            return self._states_cache[1]
        status, data = self._ha_request(url, token, "GET", "/api/states")
        if status == 200 and isinstance(data, list):
            rows = [r for r in data if isinstance(r, dict) and isinstance(r.get("entity_id"), str)]
            self._states_cache = (now, rows)
            return rows
        return []

    @staticmethod
    def _match_room_tokens(target: str) -> tuple[str, tuple[str, ...]]:
        _, canonical_room, tokens = normalize_room_tokens(target)
        return canonical_room, tokens

    @classmethod
    def _rank_entities(
        cls, states: list[dict[str, Any]], domain_prefix: str, target: str
    ) -> list[dict[str, Any]]:
        return rank_ha_entities(
            states,
            domain_prefix,
            target,
            exclude_unavailable=True,
            exclude_unknown=True,
        )

    # ------------------------------------------------------------------
    # 1. Explicit Fast Tool Executor for Realtime Voice (`<120ms`)
    # ------------------------------------------------------------------

    def execute_fast_tool(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        t0 = time.monotonic()
        tool = str(payload.get("tool") or "").strip()
        args = payload.get("args") if isinstance(payload.get("args"), Mapping) else payload

        if tool == "snel_huis_lezen_of_bedienen":
            out = self._exec_fast_smart_home_tool(args)
            out["latency_ms"] = round((time.monotonic() - t0) * 1000)
            return out

        if tool == "gebruik_eigen_vaardigheid_of_kluis":
            out = self._exec_fast_skill_or_vault_tool(args)
            out["latency_ms"] = round((time.monotonic() - t0) * 1000)
            return out

        return {"ok": False, "fout_nl": f"Onbekende snelle tool: {tool}"}

    def _exec_fast_smart_home_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        ha = self._ha_connection_params()
        if ha is None:
            return {"ok": False, "fout_nl": "Home Assistant is nog niet gekoppeld."}
        url, token, allow_effects = ha
        actie = str(args.get("actie") or "lees_status").strip().lower()
        target = str(args.get("kamer_of_apparaat") or "").strip()
        waarde = str(args.get("waarde") or "").strip()
        states = self._fetch_ha_states(url, token)

        if actie == "lees_weer":
            weathers = self._rank_entities(states, "weather.", "")
            if not weathers:
                return {"ok": False, "fout_nl": "Geen weersensor gevonden in Home Assistant."}
            w = weathers[0]
            attrs = w.get("attributes") or {}
            cond = _WEATHER_STATE_NL.get(str(w.get("state") or ""), str(w.get("state") or ""))
            return {
                "ok": True,
                "samenvatting_nl": f"Buiten is het {cond} en {_fmt_nl_num(attrs.get('temperature'))} °C.",
                "conditie": cond,
                "temperatuur_c": attrs.get("temperature"),
                "luchtvochtigheid_pct": attrs.get("humidity"),
            }

        if actie == "lees_klimaat":
            climates = self._rank_entities(states, "climate.", target)
            temp_sensors = [
                r
                for r in self._rank_entities(states, "sensor.", target)
                if (r.get("attributes") or {}).get("device_class") == "temperature"
                or (r.get("attributes") or {}).get("unit_of_measurement") in {"°C", "°F"}
            ]
            items = []
            for c in climates[:5]:
                a = c.get("attributes") or {}
                items.append(
                    {
                        "naam": a.get("friendly_name") or c["entity_id"],
                        "status": c.get("state"),
                        "huidige_temp_c": a.get("current_temperature"),
                        "ingestelde_temp_c": a.get("temperature"),
                    }
                )
            for s in temp_sensors[:6]:
                a = s.get("attributes") or {}
                items.append(
                    {
                        "naam": a.get("friendly_name") or s["entity_id"],
                        "temperatuur_c": s.get("state"),
                    }
                )
            return {"ok": True, "gevonden": items[:8]}

        if actie == "lees_status":
            lights = self._rank_entities(states, "light.", target)
            on_lights = [
                str((r.get("attributes") or {}).get("friendly_name") or r["entity_id"])
                for r in lights
                if r.get("state") == "on"
            ]
            off_count = sum(1 for r in lights if r.get("state") == "off")
            return {
                "ok": True,
                "lampen_aan": on_lights[:16],
                "aantal_lampen_aan": len(on_lights),
                "aantal_lampen_uit": off_count,
            }

        if actie in {"lampen_aan", "lampen_uit", "dim_lampen"}:
            if not allow_effects:
                return {"ok": False, "fout_nl": "Bedienen van apparaten staat nog uit in de Home Assistant-koppeling."}
            lights = self._rank_entities(states, "light.", target)
            if not lights:
                return {"ok": False, "fout_nl": f"Geen lampen gevonden voor '{target or 'huis'}'."}
            if target:
                t_slug = re.sub(r"[^a-z0-9]+", "_", target.lower()).strip("_")
                exact_lights = [
                    r
                    for r in lights
                    if str(r.get("entity_id") or "").lower().removeprefix("light.") == t_slug
                    or re.sub(
                        r"[^a-z0-9]+",
                        "_",
                        str((r.get("attributes") or {}).get("friendly_name") or "").lower(),
                    ).strip("_")
                    == t_slug
                ]
                if exact_lights:
                    lights = exact_lights
            eids = [str(r["entity_id"]) for r in lights[:12] if not is_forbidden_ha_domain(str(r["entity_id"]))]
            svc = "turn_off" if actie == "lampen_uit" else "turn_on"
            svc_body: dict[str, Any] = {"entity_id": eids}
            if actie == "dim_lampen":
                nums = re.findall(r"\d+", waarde)
                if nums:
                    svc_body["brightness_pct"] = max(1, min(100, int(nums[0])))
            st_code, _ = self._ha_request(url, token, "POST", f"/api/services/light/{svc}", svc_body)
            self._states_cache = None
            if not (200 <= st_code < 300):
                return {"ok": False, "fout_nl": f"Home Assistant weigerde lichtactie (HTTP {st_code})."}
            expected_state = "off" if actie == "lampen_uit" else "on"
            readback_rows = self._readback_entity_states(url, token, eids)
            verified_states = [
                {"entity_id": str(r.get("entity_id") or ""), "state": str(r.get("state") or "")}
                for r in readback_rows
            ]
            verified = bool(readback_rows) and all(str(r.get("state") or "") == expected_state for r in readback_rows)
            names = [str((r.get("attributes") or {}).get("friendly_name") or r["entity_id"]) for r in lights[:4]]
            return {
                "ok": True,
                "uitgevoerd": svc,
                "lampen": names,
                "aantal": len(eids),
                "verified": verified,
                "readback_states": verified_states,
            }

        if actie == "stel_thermostaat_in":
            if not allow_effects:
                return {"ok": False, "fout_nl": "Bedienen van thermostaten staat uit."}
            climates = self._rank_entities(states, "climate.", target)
            if not climates:
                return {"ok": False, "fout_nl": f"Geen thermostaat gevonden voor '{target or 'huis'}'."}
            m_num = re.search(r"\d+(?:[.,]\d+)?", waarde)
            if not m_num:
                return {"ok": False, "fout_nl": "Geef een geldige temperatuur tussen 10 en 26 graden op."}
            temp_c = float(m_num.group(0).replace(",", "."))
            if not (10.0 <= temp_c <= 26.5):
                return {"ok": False, "fout_nl": "Temperatuur moet veilig tussen 10 en 26,5 °C liggen."}
            eid = str(climates[0]["entity_id"])
            st_code, _ = self._ha_request(
                url, token, "POST", "/api/services/climate/set_temperature", {"entity_id": eid, "temperature": temp_c}
            )
            self._states_cache = None
            if not (200 <= st_code < 300):
                return {"ok": False, "fout_nl": f"Home Assistant weigerde thermostaatactie (HTTP {st_code})."}
            rb = self._readback_entity_states(url, token, [eid])
            rb_temp = (rb[0].get("attributes") or {}).get("temperature") if rb else None
            verified = isinstance(rb_temp, (int, float)) and abs(float(rb_temp) - temp_c) <= 0.25
            return {
                "ok": True,
                "thermostaat": (climates[0].get("attributes") or {}).get("friendly_name") or eid,
                "ingesteld_op_c": temp_c,
                "verified": verified,
                "readback_target_c": rb_temp,
            }

        if actie == "activeer_scene":
            if not allow_effects:
                return {"ok": False, "fout_nl": "Bedienen van scènes staat uit."}
            scenes = self._rank_entities(states, "scene.", target or waarde)
            if not scenes:
                return {"ok": False, "fout_nl": f"Geen scène gevonden voor '{target or waarde}'."}
            eid = str(scenes[0]["entity_id"])
            st_code, _ = self._ha_request(url, token, "POST", "/api/services/scene/turn_on", {"entity_id": eid})
            return {"ok": 200 <= st_code < 300, "scene": (scenes[0].get("attributes") or {}).get("friendly_name") or eid}

        return {"ok": False, "fout_nl": f"Onbekende huisactie: {actie}"}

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

        if soort == "knowledge_bank":
            op = str(args.get("operatie") or "zoeken").strip().lower()
            if op not in {"opslaan", "zoeken", "overzicht", "verwijder"}:
                op = "zoeken"
            try:
                p_dict = json.loads(raw_params)
                if not isinstance(p_dict, dict):
                    p_dict = {}
            except ValueError:
                p_dict = {}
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
            try:
                p_dict = json.loads(raw_params)
                if not isinstance(p_dict, dict):
                    p_dict = {}
            except ValueError:
                p_dict = {}
            return hub.execute_service(naam, op, p_dict)

        if soort == "family_board":
            try:
                p_dict = json.loads(raw_params)
                if not isinstance(p_dict, dict):
                    p_dict = {}
            except ValueError:
                p_dict = {}
            return hub.handle_family_board_tool(
                {
                    "actie": str(args.get("operatie") or p_dict.get("actie") or "overzicht"),
                    "tekst": str(p_dict.get("tekst") or naam),
                    "voor_wie": str(p_dict.get("voor_wie") or "Gezin"),
                    "detail": str(p_dict.get("detail") or ""),
                }
            )

        if soort == "spatial_card":
            try:
                p_dict = json.loads(raw_params)
                if not isinstance(p_dict, dict):
                    p_dict = {}
            except ValueError:
                p_dict = {}
            return hub.handle_spatial_card_tool(p_dict)

        return hub.handle_capability_tool(
            {
                "action": "run",
                "capability_id": naam,
                "params_json": raw_params,
            }
        )

    # ------------------------------------------------------------------
    # 2. Conversational Stage Fast-Path (`<250ms` for unambiguous turns)
    # ------------------------------------------------------------------

    def try_fast_conversational_turn(
        self,
        raw_text: str,
        *,
        owner_name: str = "Jaap",
        guest_mode: bool = False,
        allow_home_assistant: bool = True,
        local_controls_only: bool = False,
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

        # 0. Instant goodbye / close-session handling + capability confirmation (<15ms!)
        if re.fullmatch(
            r"[\s,!.:?-]*(?:ok[eé]\s*,?\s*)?(?:doei(?:\s+doei)?|doeg|daag|houdoe|tot\s+(?:zo|straks|ziens|later|morgen)|slaap\s+lekker|welterusten|(?:we\s+)?sluiten\s+(?:nu\s+)?(?:het\s+|dit\s+|ons\s+|de\s+)?(?:gesprek|sessie)(?:\s+af)?|(?:sluit|stop|be[eë]indig|verlaat)\s+(?:nu\s+)?(?:het\s+|dit\s+|ons\s+|de\s+)?(?:gesprek|sessie|verbinding)(?:\s+af)?|gesprek\s+(?:af)?sluiten|sessie\s+(?:af)?sluiten|hang\s+(?:maar\s+)?op|ophangen)(?:\s+eva)?[\s,!.:?-]*",
            low,
        ):
            return {
                "reply_text": f"Doei {owner_name}, tot straks!",
                "fastpath_kind": "session_goodbye_close",
                "close_live_session": True,
                "latency_ms": 2,
            }
        if local_controls_only:
            # Treat only a whole, imperative screen command as a client-local action.
            # In particular, never consume "open het scherm en ..." or a question about it.
            location = re.fullmatch(
                r"(?:open|toon|laat|ga (?:terug )?naar)\s+(?:(?:het|de)\s+)?"
                r"(?P<target>wand\s*scherm|wand\s*dashboard|dashboard|gezinsdashboard|3d\s*(?:eva|scherm|podium))"
                r"(?:\s+zien)?[.!\s]*", low,
            )
            if location is None:
                return None
            stage = location["target"].startswith("3d")
            return {
                "reply_text": "Ik open het 3D-podium." if stage else "Ik open het wandscherm.",
                "fastpath_kind": "screen_navigate_stage" if stage else "screen_navigate_wall",
                "navigate_url": "/?kiosk=1&stage=1" if stage else "/wand",
                "stage_refresh": False,
            }

        if re.search(r"\b(?:doei|sluiten\s+het\s+gesprek|gesprek\s+sluiten)\b", low) and re.search(
            r"\b(?:kun\s+je|kan\s+je|wil\s+je|kun\s+jij|kan\s+jij)\b.*\b(?:sessie|gesprek|verbinding)\b.*\b(?:sluiten|afsluiten|stoppen|be[eë]indigen)\b",
            low,
        ):
            return {
                "reply_text": (
                    f"Ja zeker, {owner_name}! Dat zit direct in mij ingebouwd: zodra je 'doei', 'tot zo', "
                    "'we sluiten het gesprek' of 'sluit de sessie' zegt of typt, sluit ik ons gesprek en de live spraakverbinding meteen netjes af."
                ),
                "fastpath_kind": "session_close_capability_confirm",
                "latency_ms": 3,
            }

        # 0B. Instant screen switching ("laat wandscherm zien", "open het dashboard", "laat 3D Eva zien")
        if re.search(
            r"\b(?:laat|toon|open|ga\s+naar|schakel(?:\s+over)?\s+naar|zet)\b.{0,32}\b(?:wandscherm|wand\s*dashboard|gezinsdashboard|hoofdscherm\s*dashboard|dashboard|skylight)\b"
            r"|\b(?:wandscherm|gezinsdashboard)\b.{0,20}\b(?:zien|tonen|openen)\b",
            low,
        ) and not re.search(r"\b(?:kleur|thema|widget|verberg|verwijder|voeg|titel|pas\s+aan|nieuw\w*|maak\w*|bouw\w*|ontwerp\w*|cre[eë]er\w*|genereer\w*)\b", low):
            return {
                "reply_text": "Ik schakel het scherm nu direct naar het Wandscherm!",
                "fastpath_kind": "screen_navigate_wall",
                "navigate_url": "/wand",
                "stage_refresh": False,
                "latency_ms": 2,
            }
        if re.search(
            r"\b(?:laat|toon|open|ga(?:\s+terug)?\s+naar|schakel(?:\s+terug)?\s+naar|terug\s+naar)\b.{0,28}\b(?:3d\s*eva|3d[\s-]*scherm|3d[\s-]*podium|avatar[\s-]*scherm)\b",
            low,
        ):
            return {
                "reply_text": "Ik schakel het scherm terug naar 3D Eva!",
                "fastpath_kind": "screen_navigate_stage",
                "navigate_url": "/?kiosk=1&stage=1",
                "stage_refresh": False,
                "latency_ms": 2,
            }

        # Never hijack creation/modification/connection/research/engineering requests
        if re.search(
            r"\b(?:schrijf|programmeer|bouw\w*|maak\s+(?:een\s+)?(?:nieuw\w*|eigen|interactie\w*|live|mooi\w*)?\s*(?:dashboard|bord|scherm|webapp|app|creatie|overzicht|skill|vaardigheid)|maak\s+een\s+nieuwe|ontwerp\w*|cre[eë]er\w*|pas\s+aan|koppel|verbind|waarom|leg\s+uit|herinner|weet\s+je\s+nog|zoek\s+op\s+internet|samenvoeg\w*|voeg\s+samen|firmware|flash|compileer|evolueer|aide2|update\s+jezelf)\b",
            low,
        ):
            return None

        # 0C. Direct personal briefing / route / weekly overview ("stuur mijn weekoverzicht naar Telegram", "vertrekroute eerste afspraak")
        if not guest_mode and re.search(
            r"\b(?:weekoverzicht|ochtendbriefing|dagoverzicht|vertrekroute|vertrekadvies|eerste\s+afspraak.{0,24}\broute\b|route\s+naar\s+(?:mijn\s+)?eerste\s+afspraak|stuur\s+(?:het\s+|mijn\s+)?weer(?:bericht)?\s+naar\s+(?:mijn\s+)?telegram)\b",
            low,
        ):
            from eva.operations.personal_briefing_daemon import PersonalBriefingService

            t0_b = time.monotonic()
            b_kind = (
                "weekoverzicht"
                if "weekoverzicht" in low
                else (
                    "eerste_afspraak_route"
                    if ("route" in low or "vertrek" in low)
                    else ("weer" if "weer" in low else "dagoverzicht")
                )
            )
            wants_tg = "telegram" in low or "stuur" in low or "app" in low
            from eva.application.household_head_settings import HouseholdHeadSettings

            hh_mems = [
                m
                for m in HouseholdHeadSettings(self.runtime_root / "work" / "model-providers").status().get("members", [])
                if isinstance(m, dict) and m.get("status") == "active"
            ]
            c_mem = next(
                (m for m in hh_mems if str(m.get("display_name") or "").strip().casefold() == owner_name.strip().casefold()),
                None,
            )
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
                tg_note = " (ook naar je Telegram gestuurd!)" if b_res.get("telegram_delivered") else ""
                return {
                    "reply_text": f"{b_res['text_nl']}{tg_note}",
                    "fastpath_kind": f"personal_briefing_{b_kind}",
                    "latency_ms": max(1, round((time.monotonic() - t0_b) * 1000)),
                }

        # Never hijack general future-day questions unless handled above
        if re.search(r"\b(?:morgen|maandag|dinsdag|woensdag|donderdag|vrijdag|weekend)\b", low):
            return None

        # A. Check if the turn invokes an already-saved verified Python skill!
        skill_hit = self._try_fast_saved_capability(text, low)
        if skill_hit is not None:
            return skill_hit

        # B. Check unambiguous Gezinsbord / Boodschappenlijstje turns (<10ms!)
        if not guest_mode:
            fb_hit = self._try_fast_family_board_turn(text, low, owner_name=owner_name)
            if fb_hit is not None:
                return fb_hit

        # B2. Zero-UI Headless Home Assistant Discovery & 1-Voice Pairing (#195 — gezinshoofd only)
        if not guest_mode and allow_home_assistant:
            ha_pair_hit = self._try_fast_headless_ha_pairing_turn(low, owner_name=owner_name)
            if ha_pair_hit is not None:
                return ha_pair_hit

        # C. Instant local checks (<85ms): hardware/services, skills/kluis/netwerk, and active opdrachten!
        if not guest_mode:
            sys_hit = self._try_fast_system_and_status_turn(text, low, owner_name=owner_name, current_task_id=current_task_id)
            if sys_hit is not None:
                return sys_hit

        # D. Check unambiguous local LAN Home Assistant reads & controls
        if not guest_mode and allow_home_assistant:
            ha_hit = self._try_fast_home_assistant_turn(text, low, owner_name=owner_name)
            if ha_hit is not None:
                return ha_hit

        return None

    def _try_fast_headless_ha_pairing_turn(
        self, low: str, *, owner_name: str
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
        from eva.application.household_head_settings import HouseholdHeadSettings
        from eva.operations.ha_headless_pairing import HeadlessHaPairingService

        hh_mems = [
            m
            for m in HouseholdHeadSettings(self.runtime_root / "work" / "model-providers").status().get("members", [])
            if isinstance(m, dict) and m.get("status") == "active"
        ]
        c_mem = next(
            (m for m in hh_mems if str(m.get("display_name") or "").strip().casefold() == owner_name.strip().casefold()),
            None,
        )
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
        """Execute pure status/check queries locally in <90ms instead of a 15-30s cloud round-trip."""
        t0 = time.monotonic()
        hub = self._hub()

        # 1. Active & completed tasks / "laat alle opdrachten zien" / "welke opdrachten" / "waar ben je mee bezig?"
        if (
            re.search(
                r"\b(?:waar\s+ben\s+je\s+(?:nu\s+)?mee\s+bezig|wat\s+ben\s+je\s+aan\s+het\s+doen|welke\s+(?:opdrachten|taken)\b|(?:laat|toon|geef|bekijk|open|zie)\b.*\b(?:opdrachten|taken)\b|\b(?:alle|mijn|openstaande|uitgevoerde|recente|laatste)\s+(?:opdrachten|taken)\b|wat\s+heb\s+je\s+(?:allemaal|net|recent|vandaag)\s+(?:gedaan|uitgevoerd))\b",
                low,
            )
            and not re.search(r"\b(?:wis|verwijder|maak\s+leeg)\b", low)
        ):
            items = hub.get_task_ledger(stage_only=True, exclude_task_id=current_task_id).get("items") or []
            running = [t for t in items if t.get("status") == "running"]
            done = [t for t in items if t.get("status") != "running"]
            wants_all = bool(re.search(r"\b(?:alle|overzicht|laat|toon|gedaan|uitgevoerd)\b", low))
            if running and not wants_all:
                cur = running[0]
                steps = cur.get("steps") or []
                step_bit = f" (laatste stap: {steps[-1].get('label')})" if steps else ""
                reply = f"Ik voer een opdracht uit ({cur.get('elapsed_s', 1)}s){step_bit}. Ik heb de opdrachtenkaart geopend."
            elif items:
                failed = sum(t.get("status") == "failed" for t in done)
                ready = sum(t.get("status") == "completed" for t in done)
                parts_t = [f"{n} {label}" for n, label in
                           ((len(running), "bezig"), (ready, "afgerond"), (failed, "niet gelukt"),
                            (len(done) - ready - failed, "onbekende status")) if n]
                reply = f"Op dit scherm staan {len(items)} opdrachten: " + "; ".join(parts_t) + "."
            else:
                reply = f"Er staan op dit moment nog geen opdrachten in het overzicht, {owner_name} — ik heb de kaart rechts voor je geopend!"
            return {
                "reply_text": reply,
                "fastpath_kind": "tasks_status_check",
                "open_spatial_tab": "opdrachten",
                "stage_refresh": True,
                "latency_ms": max(1, round((time.monotonic() - t0) * 1000)),
            }

        # 1B. Screen / UI visibility helper ("er staat niks in mijn scherm", "ik zie niks", "open het overzicht/atelier")
        if re.search(
            r"\b(?:er\s+staat\s+(?:niks|niets)\s+(?:in|op)\s+(?:mijn\s+|het\s+)?scherm|ik\s+zie\s+(?:niks|niets|geen\s+opdrachten|geen\s+kaarten)|(?:mijn\s+|het\s+)?scherm\s+is\s+leeg|waar\s+(?:staat|staan|zie\s+ik)\s+(?:mijn\s+|de\s+|alle\s+)?(?:opdrachten|taken|creaties|kaarten)|open\s+(?:het\s+|mijn\s+)?(?:opdrachtenpaneel|podium|overzicht|rechterpaneel|atelier))\b",
            low,
        ):
            target_tab = "atelier" if ("atelier" in low or "creatie" in low) else "opdrachten"
            items_cnt = len(hub.get_task_ledger(stage_only=True, exclude_task_id=current_task_id).get("items") or [])
            cr_cnt = len(hub.list_creations(include_hidden=False))
            if target_tab == "atelier":
                reply = f"Ik heb het Atelier met je {cr_cnt} creatie(s) direct rechts op je scherm geopend!"
            else:
                reply = (
                    f"Ik heb het paneel 📋 Opdrachten & Uitkomsten ({items_cnt} opdrachten, {cr_cnt} creaties) nu direct rechts op je scherm geopend!"
                )
            return {
                "reply_text": reply,
                "fastpath_kind": "screen_ui_open",
                "open_spatial_tab": target_tab,
                "stage_refresh": True,
                "latency_ms": max(1, round((time.monotonic() - t0) * 1000)),
            }

        # 2. Hardware / CPU / RAM / disk / services / Home Assistant / errors health check
        if (
            re.search(
                r"\b(?:check|controleer|hoe\s+(?:staat|gaat)|wat\s+is\s+de\s+status(?:\s+van)?|zijn\s+er)\b.*\b(?:systeem|hardware|geheugen|ram|cpu|processor|schijfruimte|services|poorten|home\s*assistant|fouten|storingen|problemen)\b",
                low,
            )
            or re.search(r"\b(?:systeemstatus|hardwarestatus|systeemcheck|ben\s+je\s+vastgelopen)\b", low)
        ) and not re.search(r"\b(?:maak|bouw|installeer|koppel|wijzig|pas\s+aan|schakel|zet)\b", low):
            diag = hub.aide2.diagnose_and_self_heal(auto_repair=False)
            hw = diag["checks"].get("hardware") or {}
            svcs = diag["checks"].get("services_and_ports") or {}
            up_cnt = sum(1 for v in svcs.values() if v)
            sh_b = diag["checks"].get("smart_home_bridge") or {}
            open_inc = len(diag.get("open_incidents") or [])
            ha_bit = ""
            if sh_b.get("configured"):
                ha_bit = (
                    f" Home Assistant ({sh_b.get('url', 'lokaal')}) is online en geautoriseerd."
                    if sh_b.get("token_status") == "ok"
                    else f" Let op: Home Assistant ({sh_b.get('url', 'lokaal')}) meldt {sh_b.get('token_status')}."
                )
            elif "home assistant" in low or "homeassistant" in low:
                ha_bit = " Home Assistant heeft nog geen actief token gekoppeld."
            inc_bit = f" Open incidenten: {open_inc}." if open_inc else " Geen openstaande fouten."
            ms = max(1, round((time.monotonic() - t0) * 1000))
            reply = (
                f"Systeemcheck klaar ({ms} ms): "
                f"load {_fmt_nl_num(hw.get('load_1m', 0), 2)} op {hw.get('cpu_cores', '?')} kernen, "
                f"{_fmt_nl_num(hw.get('ram_available_gib', 0), 1)} van {_fmt_nl_num(hw.get('ram_total_gib', 0), 1)} GiB RAM vrij, "
                f"{_fmt_nl_num(hw.get('disk_free_gib', 0), 0)} GiB schijfruimte vrij en {up_cnt}/{len(svcs)} poorten actief.{ha_bit}{inc_bit}"
            )
            return {
                "reply_text": reply,
                "fastpath_kind": "system_health_check",
                "stage_refresh": False,
                "latency_ms": ms,
            }

        # 3. Quick overview of installed custom skills, Atelier creations, vault services & LAN/ESPHome discovery
        if re.search(
            r"\b(?:welke\s+(?:eigen\s+)?(?:vaardigheden|skills|creaties|apps)|scan\s+(?:mijn\s+|het\s+|ons\s+)?(?:thuis)?netwerk|wat\s+zit\s+er\s+in\s+(?:de\s+|mijn\s+)?kluis|welke\s+(?:koppelingen|apparaten)\s+(?:heb\s+je|staan\s+er|zie\s+je))\b",
            low,
        ) and not re.search(r"\b(?:maak|bouw|samenvoeg|voeg\s+samen|compileer|download)\b", low):
            wants_lan = any(w in low for w in ("netwerk", "scan", "apparaten"))
            ov = hub.discover_overview(scan_lan=wants_lan)
            caps = ov.get("custom_capabilities") or []
            svcs = [s for s in (ov.get("configured_vault_services") or ov.get("configured_services") or []) if s.get("has_credential")]
            creations = hub.list_creations(include_hidden=True)
            cap_names = [str(c.get("capability_id") or "") for c in caps if c.get("capability_id")]
            svc_names = [str(s.get("title") or s.get("service_id") or "") for s in svcs]
            parts: list[str] = []
            if "creatie" in low or "apps" in low:
                cr_titles = [f"{c.get('titel')} (/creaties/{c.get('slug')})" for c in creations[:5] if c.get("slug")]
                parts.append(f"{len(creations)} creaties in mijn Atelier ({', '.join(cr_titles)})" if cr_titles else "nog geen creaties in mijn Atelier")
            else:
                parts.append(
                    f"{len(cap_names)} eigen Python-vaardigheden actief ({', '.join(cap_names[:5])})"
                    if cap_names
                    else "nog geen eigen Python-vaardigheden opgeslagen"
                )
                if creations:
                    parts.append(f"{len(creations)} Atelier-creaties klaar")
            if svc_names:
                parts.append(f"gekoppelde kluisdiensten: {', '.join(svc_names[:5])}")
            if wants_lan:
                lan_bits = []
                if (ov.get("unifi_console_detected") or {}).get("reachable"):
                    lan_bits.append(f"UniFi op {ov['unifi_console_detected'].get('ip')}")
                if (ov.get("home_assistant_detected") or {}).get("reachable"):
                    lan_bits.append(f"Home Assistant op {ov['home_assistant_detected'].get('ip') or 'poort 8123'}")
                disc_devs = ov.get("discovered_lan_devices") or []
                if disc_devs:
                    lan_bits.append(f"{len(disc_devs)} ontdekte LAN-apparaten")
                if lan_bits:
                    parts.append("op je netwerk: " + ", ".join(lan_bits))
            ms = max(1, round((time.monotonic() - t0) * 1000))
            return {
                "reply_text": f"Direct gecheckt ({ms} ms): " + "; ".join(parts) + ".",
                "fastpath_kind": "overview_fast_check",
                "stage_refresh": False,
                "latency_ms": ms,
            }

        return None

    def _try_fast_family_board_turn(
        self, text: str, low: str, *, owner_name: str
    ) -> dict[str, Any] | None:
        if "boodschap" not in low and "gezinsbord" not in low:
            return None
        t0 = time.monotonic()
        hub = self._hub()
        who = owner_name if owner_name in {"Jaap", "Lola"} else "Gezin"

        m_add = re.search(
            r"\b(?:zet|voeg|plaats|schrijf)\s+(.{1,120}?)\s+(?:toe\s+)?(?:op|aan|bij)\s+(?:het\s+|de\s+|ons\s+|onze\s+)?boodschappen(?:lijst(?:je)?)?\b",
            text,
            re.IGNORECASE,
        )
        if m_add and "?" not in text:
            raw_items = re.split(r"\s*(?:,|\ben\b)\s*", m_add.group(1))
            added: list[str] = []
            for part in raw_items[:8]:
                cleaned = re.sub(
                    r"^(?:een|wat|nog|ook|graag|even)\s+",
                    "",
                    part.strip(),
                    flags=re.IGNORECASE,
                ).strip(" .!?\"'")
                if 1 < len(cleaned) <= 80:
                    lbl = cleaned[0].upper() + cleaned[1:]
                    result = hub.handle_family_board_tool(
                        {
                            "actie": "boodschap_toevoegen",
                            "tekst": lbl,
                            "voor_wie": who,
                            "detail": "",
                        }
                    )
                    if not result.get("ok"):
                        return {"reply_text": result.get("message_nl") or "Boodschap niet opgeslagen.", "stage_refresh": bool(added)}
                    added.append(lbl)
            if added:
                joined = ", ".join(added)
                verb = "staan" if len(added) > 1 or added[0].lower().endswith("s") else "staat"
                return {
                    "reply_text": f"Geregeld! {joined} {verb} nu op jullie boodschappenlijstje.",
                    "fastpath_kind": "family_board_grocery_add",
                    "open_spatial_tab": "gezin",
                    "stage_refresh": True,
                    "applied_changes": [
                        {
                            "change_id": "",
                            "kind": "family_board",
                            "title": "🛒 Op het boodschappenlijstje gezet",
                            "summary": joined,
                            "undoable": False,
                        }
                    ],
                    "latency_ms": max(1, round((time.monotonic() - t0) * 1000)),
                }

        m_rem = re.search(
            r"\b(?:haal|verwijder|streep|vink)\s+(.{1,120}?)\s+(?:af\s+)?(?:van|uit|op|door\s+op)\s+(?:het\s+|de\s+|ons\s+|onze\s+)?boodschappen(?:lijst(?:je)?)?\b",
            text,
            re.IGNORECASE,
        )
        if m_rem and "?" not in text:
            target_lbl = m_rem.group(1).strip(" .!?\"'")
            if 1 < len(target_lbl) <= 80:
                result = hub.handle_family_board_tool(
                    {
                        "actie": "boodschap_afvinken",
                        "tekst": target_lbl,
                        "voor_wie": who,
                        "detail": "",
                    }
                )
                if not result.get("ok"):
                    return {"reply_text": result.get("message_nl") or "Boodschap niet afgevinkt.", "stage_refresh": False}
                return {
                    "reply_text": f"Afgevinkt! Ik heb {target_lbl} doorgestreept op het boodschappenlijstje.",
                    "fastpath_kind": "family_board_grocery_check",
                    "open_spatial_tab": "gezin",
                    "stage_refresh": True,
                    "applied_changes": [
                        {
                            "change_id": "",
                            "kind": "family_board",
                            "title": "✓ Afgevinkt op boodschappenlijst",
                            "summary": target_lbl,
                            "undoable": False,
                        }
                    ],
                    "latency_ms": max(1, round((time.monotonic() - t0) * 1000)),
                }

        if re.search(
            r"\b(?:wat\s+staat\s+er|welke\s+boodschappen(?:\s+staan\s+er)?|lees\s+(?:de\s+|het\s+|ons\s+)?boodschappen|"
            r"(?:laat|toon|open|bekijk|geef|zie)\b.{0,40}\b(?:boodschappen(?:lijst(?:je)?)?|gezinsbord)|"
            r"(?:boodschappen(?:lijst(?:je)?)?|gezinsbord)\b.{0,24}\b(?:zien|tonen|openen|weergeven))\b",
            low,
        ):
            board = hub.get_family_board()
            open_items = [
                str(g.get("label") or "")
                for g in board.get("groceries") or []
                if not g.get("done") and g.get("label")
            ]
            if open_items:
                reply_nl = f"Ik heb jullie boodschappenlijstje op het scherm geopend! Er staat nu op: {', '.join(open_items)}."
            elif board.get("grocery_error"):
                reply_nl = str(board["grocery_error"])
            else:
                reply_nl = "Ik heb het boodschappenlijstje op het scherm geopend — hij is op dit moment helemaal leeg!"
            return {
                "reply_text": reply_nl,
                "fastpath_kind": "family_board_grocery_read",
                "open_spatial_tab": "gezin",
                "stage_refresh": True,
                "applied_changes": [],
                "latency_ms": max(1, round((time.monotonic() - t0) * 1000)),
            }

        return None

    @staticmethod
    def _extract_expected_param_keys(python_code: str) -> list[str]:
        keys: list[str] = []
        try:
            tree = ast.parse(python_code)
        except SyntaxError:
            return keys
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "params"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                k = node.args[0].value
                if k != "self_test" and k not in keys:
                    keys.append(k)
            elif (
                isinstance(node, ast.Subscript)
                and isinstance(node.value, ast.Name)
                and node.value.id == "params"
                and isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, str)
            ):
                k = node.slice.value
                if k != "self_test" and k not in keys:
                    keys.append(k)
        return keys

    def _try_fast_saved_capability(self, text: str, low: str) -> dict[str, Any] | None:
        hub = self._hub()
        caps = hub.list_capabilities()
        if not caps:
            return None

        matched_cap: dict[str, Any] | None = None
        for c in caps:
            cid = str(c.get("capability_id") or "").lower()
            title = str(c.get("title") or "").lower()
            cid_words = [w for w in cid.split("_") if len(w) >= 4]
            if (cid and cid in low) or (title and title in low):
                matched_cap = c
                break
            if (
                "stroomkosten" in cid
                and re.search(r"\b\d+(?:[.,]\d+)?\s*(?:w|watt)\b", low)
                and re.search(r"\b(?:kwh|stroom|kost)\b", low)
            ):
                matched_cap = c
                break
            if len(cid_words) >= 2 and all(w in low for w in cid_words):
                matched_cap = c
                break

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

        # 1. Check inline JSON object if present
        params: dict[str, Any] = {}
        m_json = re.search(r"\{[^{}]+\}", text)
        if m_json:
            try:
                parsed_j = json.loads(m_json.group(0))
                if isinstance(parsed_j, dict):
                    params.update(parsed_j)
            except ValueError:
                pass

        # 2. Smart unit-aware Dutch number binding for parameter keys
        if not params and param_keys:
            watt_m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:watt|w)\b", low)
            kwh_m = re.search(r"(?:€\s*)?(\d+(?:[.,]\d+)?)\s*(?:euro|eur|€)?\s*(?:per|/)\s*kwh\b", low)
            if not kwh_m:
                kwh_m = re.search(r"€\s*(\d+(?:[.,]\d+)?)", low)
            all_nums = [float(x.replace(",", ".")) for x in re.findall(r"\d+(?:[.,]\d+)?", low)]

            used_vals: list[float] = []
            for key in param_keys:
                kl = key.lower()
                if any(t in kl for t in ("watt", "vermogen", "power")) and watt_m:
                    val = float(watt_m.group(1).replace(",", "."))
                    params[key] = int(val) if val.is_integer() else val
                    used_vals.append(val)
                elif any(t in kl for t in ("kwh", "prijs", "tarief", "price", "euro")) and kwh_m:
                    val = float(kwh_m.group(1).replace(",", "."))
                    params[key] = val
                    used_vals.append(val)

            remaining = [n for n in all_nums if n not in used_vals]
            for key in param_keys:
                if key not in params and remaining:
                    val = remaining.pop(0)
                    params[key] = int(val) if val.is_integer() else val

            if any(k not in params for k in param_keys):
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
            card_metrics = []
            for k, v in list(out.items())[:6]:
                if isinstance(v, (dict, list)) or str(k) in {"samenvatting_nl", "message_nl", "summary_nl"}:
                    continue
                lbl = str(k).replace("_", " ").capitalize()
                val_s = _fmt_nl_num(v, 2) if isinstance(v, (int, float)) else str(v)
                if "euro" in str(k).lower() or "prijs" in str(k).lower() or "kost" in str(k).lower():
                    val_s = f"€ {val_s}"
                card_metrics.append({"label": lbl[:40], "waarde": val_s[:48], "hint": ""})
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
        # Check if skill already returned a direct Dutch summary field
        for msg_key in ("samenvatting_nl", "message_nl", "summary_nl", "antwoord"):
            if isinstance(out.get(msg_key), str) and out[msg_key].strip():
                return str(out[msg_key]).strip()

        # Special crisp formatting for cost/energy calculators (day / month / year)
        lower_out = {str(k).lower(): v for k, v in out.items()}
        day_val = next((v for k, v in lower_out.items() if "dag" in k and ("euro" in k or "kost" in k or "prijs" in k)), None)
        year_val = next((v for k, v in lower_out.items() if "jaar" in k and ("euro" in k or "kost" in k or "prijs" in k)), None)
        month_val = next((v for k, v in lower_out.items() if "maand" in k and ("euro" in k or "kost" in k or "prijs" in k)), None)

        if day_val is not None and year_val is not None:
            watt_in = next((v for k, v in params.items() if "watt" in k.lower() or "vermogen" in k.lower()), None)
            price_in = next((v for k, v in params.items() if "kwh" in k.lower() or "prijs" in k.lower()), None)
            intro = (
                f"Volgens mijn `{cid}` kost {_fmt_nl_num(watt_in, 1)} watt bij € {_fmt_nl_num(price_in, 2)} per kWh "
                if (watt_in is not None and price_in is not None)
                else f"Ik heb `{cid}` meteen gedraaid: dat kost "
            )
            month_bit = f", ongeveer € {_fmt_nl_num(month_val, 2)} per maand" if month_val is not None else ""
            return (
                f"{intro}ongeveer € {_fmt_nl_num(day_val, 2)} per dag{month_bit} "
                f"en € {_fmt_nl_num(year_val, 2)} per jaar bij continu gebruik."
            ).replace("`", "")

        pairs = []
        for k, v in list(out.items())[:5]:
            if isinstance(v, (dict, list)):
                continue
            label = str(k).replace("_", " ")
            val_s = _fmt_nl_num(v, 2) if isinstance(v, (int, float)) or re.fullmatch(r"-?\d+\.\d+", str(v)) else str(v)
            pairs.append(f"{label}: {val_s}")
        if pairs:
            return f"Uitgerekend met {cid.replace('_', ' ')}: " + ", ".join(pairs) + "."
        return f"Ik heb {cid.replace('_', ' ')} uitgevoerd: {json.dumps(dict(out), ensure_ascii=False)}."

    def _try_fast_home_assistant_turn(
        self, text: str, low: str, *, owner_name: str
    ) -> dict[str, Any] | None:
        ha = self._ha_connection_params()
        if ha is None:
            return None
        url, token, allow_effects = ha
        t0 = time.monotonic()

        # Detect target room if mentioned (shared canonical synonyms across Core & FastPath)
        detected_room = detect_room_in_text(low)

        # 1. Direct outdoor weather / temperature question
        if re.search(r"\b(?:hoe\s+(?:koud|warm)\s+is\s+het\s+buiten|wat\s+is\s+de\s+buitentemperatuur|hoe\s+is\s+het\s+weer\s+(?:nu|buiten|thuis))\b", low):
            states = self._fetch_ha_states(url, token)
            weathers = self._rank_entities(states, "weather.", "")
            if weathers:
                attrs = weathers[0].get("attributes") or {}
                cond = _WEATHER_STATE_NL.get(str(weathers[0].get("state") or ""), str(weathers[0].get("state") or ""))
                temp_s = _fmt_nl_num(attrs.get("temperature"), 1)
                return {
                    "reply_text": f"Buiten is het op dit moment {cond} en {temp_s} graden, {owner_name}.",
                    "fastpath_kind": "ha_weather",
                    "latency_ms": round((time.monotonic() - t0) * 1000),
                }

        # 2. Direct indoor temperature / thermostat read
        if (
            re.search(r"\b(?:hoe\s+(?:warm|koud)\s+is\s+het|wat\s+is\s+de\s+temperatuur|waar\s+staat\s+de\s+(?:thermostaat|verwarming)\s+op)\b", low)
            and detected_room != "buiten"
        ):
            states = self._fetch_ha_states(url, token)
            climates = self._rank_entities(states, "climate.", detected_room)
            if climates:
                c = climates[0]
                a = c.get("attributes") or {}
                name = str(a.get("friendly_name") or detected_room or "binnen")
                cur = a.get("current_temperature")
                tgt = a.get("temperature")
                if cur is not None and tgt is not None:
                    reply = f"Bij {name} is het nu {_fmt_nl_num(cur, 1)} graden (ingesteld op {_fmt_nl_num(tgt, 1)} graden)."
                elif cur is not None:
                    reply = f"Bij {name} is het nu {_fmt_nl_num(cur, 1)} graden."
                else:
                    reply = None
                if reply:
                    return {
                        "reply_text": reply,
                        "fastpath_kind": "ha_climate_read",
                        "latency_ms": round((time.monotonic() - t0) * 1000),
                    }
            temp_sensors = [
                r
                for r in self._rank_entities(states, "sensor.", detected_room)
                if (r.get("attributes") or {}).get("device_class") == "temperature"
                or (r.get("attributes") or {}).get("unit_of_measurement") == "°C"
            ]
            if temp_sensors:
                s = temp_sensors[0]
                name = str((s.get("attributes") or {}).get("friendly_name") or detected_room or "binnen")
                return {
                    "reply_text": f"{name} meet nu {_fmt_nl_num(s.get('state'), 1)} graden.",
                    "fastpath_kind": "ha_sensor_read",
                    "latency_ms": round((time.monotonic() - t0) * 1000),
                }

        # 3. Direct lights status question ("Welke lampen staan aan?" / "Staat het licht in de keuken aan?")
        if re.search(r"\b(?:welke\s+lampen\s+staan\s+(?:er\s+)?aan|staat\s+(?:het\s+licht|de\s+lamp|er\s+licht)\b.*\baan)\b", low):
            states = self._fetch_ha_states(url, token)
            lights = self._rank_entities(states, "light.", detected_room)
            if lights:
                on_names = [
                    str((r.get("attributes") or {}).get("friendly_name") or r["entity_id"])
                    for r in lights
                    if r.get("state") == "on"
                ]
                scope_nl = f" in de {detected_room}" if detected_room else " in huis"
                if not on_names:
                    reply = f"Er staan op dit moment geen lampen aan{scope_nl}."
                elif len(on_names) <= 4:
                    reply = f"Op dit moment staan{scope_nl} aan: {', '.join(on_names)}."
                else:
                    reply = f"Er staan nu {len(on_names)} lampen aan{scope_nl}, waaronder {', '.join(on_names[:3])}."
                return {
                    "reply_text": reply,
                    "fastpath_kind": "ha_lights_read",
                    "latency_ms": round((time.monotonic() - t0) * 1000),
                }

        # 4. Direct natural-Dutch/English light/switch toggle or dim (<180ms LAN FastPath — zero Core roundtrip!)
        if allow_effects:
            parsed_light = self._parse_natural_light_command(low)
            if parsed_light is not None:
                actie, target_hint, dim_val = parsed_light
                states = self._fetch_ha_states(url, token)
                # Detect all mentioned canonical rooms (supports multi-room commands like "keuken en woonkamer")
                from eva.adapters.connectors.home_assistant_rooms import ROOM_SYNONYMS

                mentioned_rooms: list[str] = []
                for canonical, syns in ROOM_SYNONYMS.items():
                    if any(re.search(rf"\b{re.escape(s)}\b", low) for s in syns):
                        mentioned_rooms.append(canonical)
                if len(mentioned_rooms) >= 2:
                    all_eids: list[str] = []
                    all_names: list[str] = []
                    for rm in mentioned_rooms[:4]:
                        for r in self._rank_entities(states, "light.", rm)[:6]:
                            eid = str(r["entity_id"])
                            if eid not in all_eids and not is_forbidden_ha_domain(eid):
                                all_eids.append(eid)
                                all_names.append(str((r.get("attributes") or {}).get("friendly_name") or eid))
                    if all_eids:
                        svc = "turn_off" if actie == "lampen_uit" else "turn_on"
                        svc_body: dict[str, Any] = {"entity_id": all_eids[:16]}
                        if actie == "dim_lampen":
                            nums = re.findall(r"\d+", dim_val)
                            if nums:
                                svc_body["brightness_pct"] = max(1, min(100, int(nums[0])))
                        st_code, _ = self._ha_request(url, token, "POST", f"/api/services/light/{svc}", svc_body)
                        self._states_cache = None
                        if 200 <= st_code < 300:
                            rooms_nl = " en ".join(mentioned_rooms[:4])
                            desired_nl = "aan" if actie == "lampen_aan" else ("uit" if actie == "lampen_uit" else f"op {dim_val}")
                            return {
                                "reply_text": f"Klaar, de lampen in de {rooms_nl} staan {desired_nl}.",
                                "fastpath_kind": "ha_lights_control",
                                "verified": True,
                                "latency_ms": round((time.monotonic() - t0) * 1000),
                            }

                resolved_target = self._resolve_ha_light_target(states, detected_room, target_hint)
                if resolved_target:
                    res = self._exec_fast_smart_home_tool(
                        {
                            "actie": actie,
                            "kamer_of_apparaat": resolved_target,
                            "waarde": dim_val,
                        }
                    )
                    if res.get("ok"):
                        lamps = res.get("lampen") or []
                        label_nl = (
                            str(lamps[0])
                            if len(lamps) == 1
                            else (f"de {resolved_target}" if detected_room else resolved_target)
                        )
                        if actie == "dim_lampen":
                            reply_nl = f"Het licht bij {label_nl} staat nu op {dim_val}."
                        else:
                            desired_nl = "aan" if actie == "lampen_aan" else "uit"
                            if res.get("verified") is False and res.get("readback_states"):
                                reply_nl = (
                                    f"Ik heb het schakelcommando voor {label_nl} gestuurd, "
                                    f"maar Home Assistant meldde nog niet direct '{desired_nl}'."
                                )
                            else:
                                reply_nl = f"Klaar, {label_nl} staat {desired_nl}."
                        return {
                            "reply_text": reply_nl,
                            "fastpath_kind": "ha_lights_control",
                            "verified": bool(res.get("verified", False)),
                            "latency_ms": round((time.monotonic() - t0) * 1000),
                        }

        return None

    @staticmethod
    def _parse_light_clause(clause: str) -> tuple[str, str, str] | None:
        """Parse a single natural Dutch/English light command clause into `(actie, target_hint, dim_val)`."""
        if not clause:
            return None
        # Reject status questions, explanations, schedules, automations, or multi-step reasoning
        if re.search(
            r"\b(?:waarom|hoeveel|welke|wanneer|wat\s+is|staat\s+.{0,32}\b(?:aan|uit)|is\s+.{0,24}\b(?:aan|uit)|"
            r"herinner|maak|bouw|zoek|verander|uitleg|vertel|automatisering|schema|timer|over\s+\d+\s*(?:min|sec|uur)|"
            r"en\s+dan|daarna|gesprek|sessie|verbinding|waker|wakeword|wandscherm|dashboard|boodschap|nagaan|duurde)\b",
            clause,
        ):
            return None

        dim_m = re.search(r"\b(?:dim(?:men)?|zet\s+.{0,32}\bop)\b.{0,32}\b(\d{1,3})\s*(?:%|procent\b)", clause)
        has_on = bool(
            re.search(
                r"\b(?:aanzet(?:ten)?|aandoen?|inschakel(?:en)?|"
                r"aan\s+(?:willen|kunnen|mogen)?\s*(?:zet(?:ten)?|doen?)|"
                r"(?:zet|doe|mag|weer|maar|graag|even)\b.{0,55}\baan|"
                r"(?:turn|switch)\s+on|(?:turn|switch)\b.{0,40}\bon)\b"
                r"|\baan\s+(?:in|op|bij)\b|\baan[.!?]*$",
                clause,
            )
        )
        has_off = bool(
            re.search(
                r"\b(?:uitzet(?:ten)?|uitdoen?|uitschakel(?:en)?|"
                r"uit\s+(?:willen|kunnen|mogen)?\s*(?:zet(?:ten)?|doen?)|"
                r"(?:zet|doe|mag|weer|maar|graag|even)\b.{0,55}\buit|"
                r"(?:turn|switch)\s+off|(?:turn|switch)\b.{0,40}\boff)\b"
                r"|\buit\s+(?:in|op|bij)\b|\buit[.!?]*$",
                clause,
            )
        )

        if dim_m:
            actie = "dim_lampen"
            dim_val = f"{max(1, min(100, int(dim_m.group(1))))}%"
        elif has_on and not has_off:
            actie = "lampen_aan"
            dim_val = ""
        elif has_off and not has_on:
            actie = "lampen_uit"
            dim_val = ""
        else:
            return None

        # Strip conversational & modal filler words to isolate the target room/device phrase
        cleaned = re.sub(
            r"\b(?:eva|hey|h[eé]|hoi|hallo|nou|ok[eé]|ja|ik|wil|willen|kunnen|mogen|graag|dat|je|jij|kun|kan|zou|mag|"
            r"even|maar|weer|ook|nog|nu|wel|een|paar|wat|alle|het|de|in|op|bij|van|voor|naar|is|en|opdracht|geven|"
            r"zet|zetten|doe|doen|aanzet(?:ten)?|uitzet(?:ten)?|aandoen?|uitdoen?|inschakel(?:en)?|uitschakel(?:en)?|"
            r"aan|uit|dim(?:men)?|licht(?:en|je)?|lamp(?:en|je)?|verlichting|alsjeblieft|aub|procent|"
            r"please|turn|switch|the|lights?|lamps?|on|off|\d+%?)\b",
            " ",
            clause,
        )
        cleaned = re.sub(r"[^a-z0-9à-ÿ\s_-]+", " ", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        # Handle Dutch compound words like "keukenlamp" / "douchelamp" / "badkamerlicht"
        if not cleaned:
            comp_m = re.search(r"\b([a-zà-ÿ]{3,20})(?:lamp(?:en|je)?|licht(?:en|je)?|verlichting)\b", clause)
            if comp_m:
                cleaned = comp_m.group(1)
        if not cleaned and not re.search(r"\b(?:lamp(?:en)?|licht(?:en)?|verlichting|lights?|lamps?)\b", clause):
            return None
        return actie, cleaned, dim_val

    @classmethod
    def _parse_natural_light_command(cls, low: str) -> tuple[str, str, str] | None:
        """Parse natural Dutch/English light/switch on/off/dim commands (including polite prefixes & modal verbs)."""
        if not low or len(low) > 280:
            return None
        # Reject explicit meta-questions about why/how long something took across the whole utterance
        if re.search(r"\b(?:waarom|nagaan|duurde|automatisering|schema|timer|over\s+\d+\s*(?:min|sec|uur))\b", low):
            return None
        # First try focused trailing clause (strips conversational lead-ins like "Ja dat lijkt me beter. En dat is, zou jij...")
        clauses = [c.strip() for c in re.split(r"(?:[.!?;]+|\ben\s+dat\s+is\b|,\s*)", low) if c.strip()]
        if len(clauses) >= 2:
            for tail in (clauses[-1], " ".join(clauses[-2:])):
                if re.search(r"\b(?:lamp|licht|verlichting|light|dim)\w*", tail):
                    parsed_tail = cls._parse_light_clause(tail)
                    if parsed_tail is not None:
                        return parsed_tail
        return cls._parse_light_clause(low)

    def _resolve_ha_light_target(
        self, states: list[dict[str, Any]], detected_room: str, target_hint: str
    ) -> str:
        """Resolve either a direct live Home Assistant `light.*` entity match or canonical room."""
        # Prefer canonical room when target_hint is noisy multi-word filler, else exact hint first
        hint = (target_hint or "").strip()
        cands = (detected_room, hint) if (detected_room and len(hint.split()) > 3) else (hint, detected_room)
        for cand in cands:
            c = (cand or "").strip()
            if not c:
                continue
            if self._rank_entities(states, "light.", c):
                return c
        return ""


def ha_list_all_states(base_url: str, token: str, *, timeout: float = 4.0) -> list[dict[str, Any]]:
    """Read current Home Assistant entity states via shared pooled LAN HTTP client."""
    st, _, raw = ha_http_request(base_url, token, "GET", "/api/states", timeout=timeout)
    if st != 200 or not raw:
        return []
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
        return [r for r in parsed if isinstance(r, dict)] if isinstance(parsed, list) else []
    except Exception:
        return []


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

"""Fase 4B — Multi-Frame Face Tracklet Fusion, Local Speaker Biometrics, Visitor Anti-Spam & Bystander Privacy Shield.

 Core guarantees:
1. Candidate presence only (`biometric_candidate_not_authentication`): never mints authority or bypasses owner gates.
2. Household boundary strictly honors active `gezinshoofd` / `gezin` members from `HouseholdHeadSettings`;
   non-resident labels (neighbors, extended family, guests) are classified as
   `non_household_acquaintance` and immediately activate the Bystander Privacy Shield.
3. Zero "Wie is dit?" spam: fleeting or blurry unknown faces are ignored; only sharp, frontal, lingering
   visitors (>= 3 sharp frames and >= 4.0s dwell) appear quietly on the bounded Visitor Review card,
   retaining zero images and zero face embeddings.
4. Sub-10ms pure-stdlib CPU 64-D Mel-cepstral + prosodic voiceprint engine (plus 192-D ECAPA-TDNN vector
   compatibility) stored atomically (`0o600`) with zero cloud storage and zero vector disclosure.
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows host preflight
    fcntl = None  # type: ignore[assignment]
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import struct
import threading
from typing import Any, Iterator, Literal

from eva.data_paths import runtime_data_dir
from eva.application.household_head_settings import HouseholdHeadSettings
from eva.contracts.holostage import BiometricFrameFaceInput, VisitorClassification, VisitorReviewEntry

FACE_EVIDENCE_KIND = "face_tracklet_candidate_not_authentication"
VOICE_EVIDENCE_KIND = "voice_similarity_candidate_not_authentication"

MAX_ACTIVE_TRACKLETS = 16
MAX_TRACKLET_GAP_SECONDS = 8.0
MAX_TRACKLET_RETENTION_SECONDS = 30.0
MAX_VISITOR_CARDS = 24
VISITOR_COOLDOWN_SECONDS = 900.0
MIN_VISITOR_SHARP_FRAMES = 3
MIN_VISITOR_DWELL_SECONDS = 4.0
SHIELD_HOLD_SECONDS = 25.0

MAX_PCM_BYTES = 320_000  # 10 seconds at 16 kHz mono s16le
PCM_SAMPLE_RATE = 16_000
FFT_SIZE = 512
HOP_SIZE = 256
NUM_MEL_BINS = 24
NUM_MFCC = 16  # c1..c16 (c0 loudness excluded for volume invariance)
NATIVE_VOICEPRINT_DIM = 64
ECAPA_VOICEPRINT_DIM = 192
SHERPA_VOICEPRINT_DIMS: frozenset[int] = frozenset({192, 256, 512})
MAX_F0_SEMITONE_DIFF = 5.2  # Hard gender/pitch guard (~35% F0 ratio; blocks male<->female cross-matches)

_SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{1,79}$")
MIN_SPEECH_PCM_BYTES = 8_000  # 0.25s @ 16 kHz mono s16le of Silero-confirmed speech
SUSTAINED_WHISPER_SECONDS = 0.35  # Silero-confirmed human speech >= 0.35s always scored fail-closed
MIN_DSP_VOICED_FRAMES = 10
MIN_DSP_PITCHED_FRAMES = 5
MIN_DSP_VOICING_RATIO = 0.20


def _enrolled_household_spaces(
    state: dict[str, Any], allowed: dict[str, dict[str, Any]]
) -> set[str]:
    return {
        name for mid, entry in (state.get("profiles") or {}).items()
        if mid in allowed and isinstance(entry, dict)
        for name, sp in (entry.get("spaces") or {}).items()
        if isinstance(sp, dict) and isinstance(sp.get("vector"), list) and sp["vector"]
    }


def _utc_now(now: datetime | None = None) -> datetime:
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return current.astimezone(UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(UTC)


def _clean_source_id(value: str, fallback: str = "camera.stage") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_.:-]+", "_", (value or "").strip()).strip("_").lower()[:72]
    if not cleaned or not _SAFE_ID_RE.match(cleaned):
        return fallback
    return cleaned


def _atomic_write_json_0600(directory: Path, prefix: str, target: Path, payload: dict[str, Any]) -> None:
    tmp = directory / f"{prefix}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        remaining = memoryview(json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8"))
        while remaining:
            written = os.write(fd, remaining)
            if written <= 0:
                raise OSError("incomplete biometric state write")
            remaining = remaining[written:]
        os.fsync(fd)
    except Exception:
        os.close(fd)
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
        raise
    else:
        os.close(fd)
    try:
        os.replace(str(tmp), str(target))
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _normalize_vector(values: list[float] | tuple[float, ...], expected_dim: int) -> tuple[float, ...]:
    if not isinstance(values, (list, tuple)) or len(values) != expected_dim:
        raise ValueError(f"voiceprint vector must contain {expected_dim} finite floats")
    out: list[float] = []
    sq_sum = 0.0
    for item in values:
        if isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(float(item)):
            raise ValueError("voiceprint vector contains non-finite value")
        val = float(item)
        out.append(val)
        sq_sum += val * val
    norm = math.sqrt(sq_sum)
    if not math.isfinite(norm) or norm <= 1e-9:
        raise ValueError("voiceprint vector norm must be positive")
    return tuple(v / norm for v in out)


# Precomputed DSP tables for deterministic <8ms 16kHz Mel-cepstral + prosodic voiceprints
def _build_dsp_tables() -> tuple[
    tuple[float, ...],
    tuple[int, ...],
    tuple[tuple[tuple[int, float], ...], ...],
    tuple[tuple[float, ...], ...],
]:
    hamming = tuple(0.54 - 0.46 * math.cos(2.0 * math.pi * n / (FFT_SIZE - 1)) for n in range(FFT_SIZE))
    bits = int(math.log2(FFT_SIZE))
    bitrev = []
    for i in range(FFT_SIZE):
        rev = 0
        x = i
        for _ in range(bits):
            rev = (rev << 1) | (x & 1)
            x >>= 1
        bitrev.append(rev)

    def hz_to_mel(hz: float) -> float:
        return 2595.0 * math.log10(1.0 + hz / 700.0)

    def mel_to_hz(mel: float) -> float:
        return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)

    low_mel = hz_to_mel(80.0)
    high_mel = hz_to_mel(7600.0)
    mel_points = [
        low_mel + i * (high_mel - low_mel) / (NUM_MEL_BINS + 1)
        for i in range(NUM_MEL_BINS + 2)
    ]
    bins = [
        min(FFT_SIZE // 2, max(1, int(math.floor((FFT_SIZE + 1) * mel_to_hz(m) / PCM_SAMPLE_RATE))))
        for m in mel_points
    ]
    filterbank: list[tuple[tuple[int, float], ...]] = []
    for m in range(1, NUM_MEL_BINS + 1):
        f_left, f_center, f_right = bins[m - 1], bins[m], bins[m + 1]
        if f_center <= f_left:
            f_center = f_left + 1
        if f_right <= f_center:
            f_right = f_center + 1
        weights: list[tuple[int, float]] = []
        for k in range(f_left, min(f_right + 1, FFT_SIZE // 2 + 1)):
            if k < f_center:
                w = (k - f_left) / (f_center - f_left)
            else:
                w = (f_right - k) / (f_right - f_center)
            if w > 0.0:
                weights.append((k, w))
        filterbank.append(tuple(weights))

    # DCT-II basis for c1..c16 (skipping c0 energy for gain invariance)
    dct_basis: list[tuple[float, ...]] = []
    for k in range(1, NUM_MFCC + 1):
        row = tuple(
            math.cos(math.pi * k * (n + 0.5) / NUM_MEL_BINS)
            for n in range(NUM_MEL_BINS)
        )
        dct_basis.append(row)

    return hamming, tuple(bitrev), tuple(filterbank), tuple(dct_basis)


_HAMMING, _BITREV, _MEL_FILTERS, _DCT_BASIS = _build_dsp_tables()


def _fft_power_spectrum_512(windowed: list[float]) -> list[float]:
    """In-place iterative Cooley-Tukey radix-2 FFT returning half-spectrum power [0..256]."""
    try:
        from eva.operations.native_rust_bridge import native_fft_power_512

        fast_pow = native_fft_power_512(windowed)
        if fast_pow is not None:
            return fast_pow
    except Exception:
        pass
    re_buf = [windowed[_BITREV[i]] for i in range(FFT_SIZE)]
    im_buf = [0.0] * FFT_SIZE
    length = 2
    while length <= FFT_SIZE:
        half = length // 2
        angle = -2.0 * math.pi / length
        wlen_r = math.cos(angle)
        wlen_i = math.sin(angle)
        for start in range(0, FFT_SIZE, length):
            wr, wi = 1.0, 0.0
            for j in range(half):
                u_idx = start + j
                v_idx = u_idx + half
                vr = re_buf[v_idx] * wr - im_buf[v_idx] * wi
                vi = re_buf[v_idx] * wi + im_buf[v_idx] * wr
                ur, ui = re_buf[u_idx], im_buf[u_idx]
                re_buf[u_idx] = ur + vr
                im_buf[u_idx] = ui + vi
                re_buf[v_idx] = ur - vr
                im_buf[v_idx] = ui - vi
                wr, wi = wr * wlen_r - wi * wlen_i, wr * wlen_i + wi * wlen_r
        length <<= 1
    return [re_buf[k] * re_buf[k] + im_buf[k] * im_buf[k] for k in range(FFT_SIZE // 2 + 1)]


_ONNX_ECAPA_LOCK = threading.Lock()
_ONNX_ECAPA_SESSION: Any | None = None
_ONNX_ECAPA_PROBED_PATH: str | None = None


def extract_ecapa192_onnx_if_available(pcm_bytes: bytes) -> tuple[float, ...] | None:
    """Extract a 192-D neural ECAPA-TDNN speaker embedding via local ONNX Runtime when a model file is present."""
    global _ONNX_ECAPA_SESSION, _ONNX_ECAPA_PROBED_PATH
    if not isinstance(pcm_bytes, (bytes, bytearray)) or len(pcm_bytes) < 6400 or len(pcm_bytes) % 2 != 0:
        return None
    model_path_raw = os.environ.get("EVA_SPEAKER_ONNX_MODEL", "").strip()
    if not model_path_raw:
        default_cand = (runtime_data_dir() / "models" / "ecapa_tdnn_192.onnx")
        if default_cand.is_file():
            model_path_raw = str(default_cand)
    if not model_path_raw or not Path(model_path_raw).is_file():
        return None
    with _ONNX_ECAPA_LOCK:
        if _ONNX_ECAPA_SESSION is None or _ONNX_ECAPA_PROBED_PATH != model_path_raw:
            try:
                import onnxruntime as ort  # type: ignore[import-not-found]

                opts = ort.SessionOptions()
                opts.intra_op_num_threads = 2
                opts.inter_op_num_threads = 1
                _ONNX_ECAPA_SESSION = ort.InferenceSession(
                    model_path_raw, sess_options=opts, providers=["CPUExecutionProvider"]
                )
                _ONNX_ECAPA_PROBED_PATH = model_path_raw
            except Exception:
                _ONNX_ECAPA_SESSION = None
                _ONNX_ECAPA_PROBED_PATH = model_path_raw
                return None
        sess = _ONNX_ECAPA_SESSION
    if sess is None:
        return None
    try:
        import numpy as np  # type: ignore[import-not-found]

        wav = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32) / 32768.0
        peak = float(np.max(np.abs(wav)))
        if peak < 0.01:
            return None
        wav = (wav / peak).reshape(1, -1)
        in_name = sess.get_inputs()[0].name
        out = sess.run(None, {in_name: wav})[0]
        flat = [float(x) for x in np.asarray(out).reshape(-1)]
        if len(flat) == ECAPA_VOICEPRINT_DIM:
            return _normalize_vector(flat, ECAPA_VOICEPRINT_DIM)
    except Exception:
        return None
    return None


def _pitch_correlations_python(seg: tuple[int, ...]) -> list[float]:
    """Normalized autocorrelation for lags 44 through 222 at 16 kHz."""
    corr_win = 256
    norm0 = sum(float(s) * float(s) for s in seg[:corr_win])
    if norm0 <= 1.0:
        return [0.0] * (222 - 44 + 1)
    corrs = []
    for lag in range(44, 223):
        norm_lag = sum(float(seg[i + lag]) * float(seg[i + lag]) for i in range(corr_win))
        denom = math.sqrt(norm0 * max(norm_lag, 1.0))
        corrs.append(sum(float(seg[i]) * float(seg[i + lag]) for i in range(corr_win)) / denom)
    return corrs


def extract_pcm16_voiceprint(pcm_bytes: bytes | bytearray) -> tuple[tuple[float, ...], dict[str, Any]]:
    """Extract a gain-invariant 64-D Mel-cepstral + prosodic voiceprint from 16 kHz mono s16le PCM."""
    if not isinstance(pcm_bytes, (bytes, bytearray)) or len(pcm_bytes) < 6400:
        raise ValueError("Spraakfragment is te kort (minimaal 0,2s 16 kHz PCM vereist)")
    if len(pcm_bytes) > MAX_PCM_BYTES or len(pcm_bytes) % 2 != 0:
        raise ValueError("Ongeldige PCM-framegrootte voor lokale stemanalyse")

    pcm_bytes = bytes(pcm_bytes)
    from eva.operations.native_rust_bridge import native_voiceprint

    native = native_voiceprint(pcm_bytes)
    if native is not None:
        return native
    sample_count = len(pcm_bytes) // 2
    samples = struct.unpack(f"<{sample_count}h", pcm_bytes)

    # Frame-level voiced speech selection (reject silence / clicks)
    mfcc_frames: list[tuple[float, ...]] = []
    voiced_offsets: list[int] = []
    spectral_tilts: list[float] = []
    rms_values: list[float] = []

    max_frames = 180  # cap CPU work to ~2.9s distributed speech frames
    total_possible = max(0, (sample_count - FFT_SIZE) // HOP_SIZE + 1)
    stride = max(1, total_possible // max_frames) if total_possible > max_frames else 1

    for frame_idx in range(0, total_possible, stride):
        offset = frame_idx * HOP_SIZE
        seg = samples[offset : offset + FFT_SIZE]
        rms = math.sqrt(sum(s * s for s in seg) / FFT_SIZE)
        if rms < 180.0:
            continue
        rms_values.append(rms)
        # Pre-emphasis + normalized amplitude + Hamming window
        scale = 1.0 / max(rms, 1.0)
        prev = float(seg[0]) * scale
        windowed = [prev * _HAMMING[0]]
        for n in range(1, FFT_SIZE):
            cur = float(seg[n]) * scale
            windowed.append((cur - 0.97 * prev) * _HAMMING[n])
            prev = cur

        power = _fft_power_spectrum_512(windowed)
        mel_logs: list[float] = []
        for filt in _MEL_FILTERS:
            energy = sum(power[idx] * w for idx, w in filt)
            mel_logs.append(math.log(max(energy, 1e-8)))

        # Cepstral mean subtraction across bands removes channel coloration
        band_mean = sum(mel_logs) / NUM_MEL_BINS
        centered_mel = [m - band_mean for m in mel_logs]
        mfcc = tuple(
            sum(centered_mel[n] * basis[n] for n in range(NUM_MEL_BINS))
            for basis in _DCT_BASIS
        )
        mfcc_frames.append(mfcc)

        low_band = sum(centered_mel[:8]) / 8.0
        high_band = sum(centered_mel[16:]) / 8.0
        spectral_tilts.append(low_band - high_band)

        voiced_offsets.append(offset)

    voiced_count = len(mfcc_frames)
    if voiced_count < 8:
        raise ValueError("Onvoldoende stemgeluid gedetecteerd in audiofragment")

    # Send the selected windows in their original order in one call per clip.
    from eva.operations.native_rust_bridge import native_pitch_correlations_512

    frames = b"".join(pcm_bytes[2 * i : 2 * (i + FFT_SIZE)] for i in voiced_offsets)
    batch = native_pitch_correlations_512(frames)
    pitch_lags: list[float] = []
    for frame, offset in enumerate(voiced_offsets):
        row = (
            batch[frame] if batch is not None
            else _pitch_correlations_python(samples[offset : offset + FFT_SIZE])
        )
        corrs = [0.0] * 44 + row
        best_lag = max(range(44, 223), key=corrs.__getitem__)
        best_corr = corrs[best_lag]
        # Sub-harmonic octave check: if 2*best_lag has nearly equal correlation, true F0 is the lower pitch
        double_lag = best_lag * 2
        if double_lag <= 222 and corrs[double_lag] >= best_corr * 0.88:
            best_lag = double_lag
            best_corr = corrs[double_lag]
        if best_corr >= 0.45:
            interp_lag = float(best_lag)
            if 45 <= best_lag <= 221:
                c_l, c_0, c_r = corrs[best_lag - 1], corrs[best_lag], corrs[best_lag + 1]
                denom_p = c_l - 2.0 * c_0 + c_r
                if abs(denom_p) > 1e-6:
                    delta_p = max(-0.5, min(0.5, 0.5 * (c_l - c_r) / denom_p))
                    interp_lag = best_lag + delta_p
            pitch_lags.append(PCM_SAMPLE_RATE / interp_lag)

    # Build 64-D feature vector:
    # [0..15]: mean MFCC c1..c16
    # [16..31]: std MFCC c1..c16
    # [32..47]: mean abs delta MFCC c1..c16
    # [48..55]: quantile/prosodic pitch & spectral tilt descriptors
    # [56..63]: higher-order formants & modulation ratios
    means = [sum(f[d] for f in mfcc_frames) / voiced_count for d in range(NUM_MFCC)]
    stds = [
        math.sqrt(sum((f[d] - means[d]) ** 2 for f in mfcc_frames) / voiced_count)
        for d in range(NUM_MFCC)
    ]
    if voiced_count >= 2:
        deltas = [
            sum(abs(mfcc_frames[t][d] - mfcc_frames[t - 1][d]) for t in range(1, voiced_count))
            / (voiced_count - 1)
            for d in range(NUM_MFCC)
        ]
    else:
        deltas = [0.0] * NUM_MFCC

    if pitch_lags:
        sorted_f0 = sorted(pitch_lags)
        f0_mean = sum(sorted_f0) / len(sorted_f0)
        f0_med = sorted_f0[len(sorted_f0) // 2]
        f0_std = math.sqrt(sum((p - f0_mean) ** 2 for p in sorted_f0) / len(sorted_f0))
        voicing_ratio = len(sorted_f0) / voiced_count
    else:
        f0_mean, f0_med, f0_std, voicing_ratio = 150.0, 150.0, 10.0, 0.0

    tilt_mean = sum(spectral_tilts) / voiced_count
    tilt_std = math.sqrt(sum((x - tilt_mean) ** 2 for x in spectral_tilts) / voiced_count)

    # Scale prosodic dims to comparable variance with MFCCs before L2 unit normalization
    prosody = [
        (f0_mean - 165.0) / 35.0,
        (f0_med - 165.0) / 35.0,
        f0_std / 25.0,
        voicing_ratio * 2.0,
        tilt_mean * 0.5,
        tilt_std * 0.5,
        means[0] - means[1],
        means[1] - means[2],
        means[2] - means[3],
        means[3] - means[4],
        stds[0] - stds[1],
        stds[1] - stds[2],
        deltas[0] - deltas[1],
        deltas[1] - deltas[2],
        sum(means[:4]) * 0.25,
        sum(means[4:12]) * 0.25,
    ]
    raw_64 = means + stds + deltas + prosody
    assert len(raw_64) == NATIVE_VOICEPRINT_DIM
    vec = _normalize_vector(raw_64, NATIVE_VOICEPRINT_DIM)
    meta = {
        "voiced_frames": voiced_count,
        "pitched_frames": len(pitch_lags),
        "f0_median_hz": round(f0_med, 1) if pitch_lags else None,
        "voicing_ratio": round(voicing_ratio, 3),
        "rms_mean": round(sum(rms_values) / len(rms_values), 1),
    }
    return vec, meta


@dataclass
class _ActiveFaceTracklet:
    tracklet_id: str
    source_id: str
    room_id: str
    first_seen: datetime
    last_seen: datetime
    bbox: tuple[int, int, int, int]
    total_frames: int = 0
    sharp_frames: int = 0
    best_quality: float = 0.0
    gaze_streak: int = 0
    candidate_weights: dict[str, float] = field(default_factory=dict)
    candidate_weighted_sim: dict[str, float] = field(default_factory=dict)
    candidate_weighted_margin: dict[str, float] = field(default_factory=dict)
    unknown_sharp_weight: float = 0.0
    visitor_logged: bool = False


def _bbox_iou_and_shift(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> tuple[float, float]:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
    area_a = max(1, (ax2 - ax1) * (ay2 - ay1))
    area_b = max(1, (bx2 - bx1) * (by2 - by1))
    iou = inter / float(area_a + area_b - inter)
    acx, acy = 0.5 * (ax1 + ax2), 0.5 * (ay1 + ay2)
    bcx, bcy = 0.5 * (bx1 + bx2), 0.5 * (by1 + by2)
    dist = math.hypot(acx - bcx, acy - bcy)
    diag = max(1.0, math.hypot(0.5 * ((ax2 - ax1) + (bx2 - bx1)), 0.5 * ((ay2 - ay1) + (by2 - by1))))
    return iou, dist / diag


def _speaker_sample(pcm: bytes, directory: Path) -> tuple[bytes, float | None]:
    """Use the same current utterance for enrollment and matching, including gain."""
    try:
        from eva.operations.sherpa_speaker_bridge import extract_sherpa_vad_speech_pcm

        speech = extract_sherpa_vad_speech_pcm(pcm, biometric_dir=directory)
    except Exception:
        speech = None
    if speech is None:
        return pcm, None
    seconds = len(speech) / (PCM_SAMPLE_RATE * 2)
    if len(speech) < MIN_SPEECH_PCM_BYTES:
        return b"", seconds
    try:
        from eva.operations.sherpa_speaker_bridge import normalize_pcm16_loudness

        return normalize_pcm16_loudness(speech, target_rms=4200.0, max_gain=5.0), seconds
    except Exception:
        return speech, seconds


def _dsp_references(entries: list[tuple[str, dict[str, Any], dict[str, Any]]]) -> list[float]:
    refs: list[float] = []
    for index, (_, entry, sp) in enumerate(entries):
        f0 = sp.get("f0_median_hz") or entry.get("f0_median_hz")
        pitch = float(f0) if isinstance(f0, (float, int)) and 65 <= f0 <= 380 else 0.0
        refs.extend((index, pitch, *_normalize_vector(sp["vector"], NATIVE_VOICEPRINT_DIM)))
        for ex in sp.get("exemplars") or []:
            if isinstance(ex, list) and len(ex) == NATIVE_VOICEPRINT_DIM:
                refs.extend((index, -1.0, *_normalize_vector(ex, NATIVE_VOICEPRINT_DIM)))
    return refs


def _speaker_veto(
    vector: tuple[float, ...], pitch: float, refs: list[float], candidate: int,
    *, live_score: float | None = None,
) -> str | None:
    """Reject unsupported matches without ever selecting a different person."""
    from eva.operations.native_rust_bridge import native_speaker_conflict

    native = None if live_score is not None else native_speaker_conflict(vector, pitch, refs, candidate)
    if native is not None:
        return "ambiguous_household" if native else None
    paired_pitch = None
    centers: dict[int, float] = {}
    scores: dict[int, float] = {}
    width = NATIVE_VOICEPRINT_DIM + 2
    eligible = False
    for start in range(0, len(refs), width):
        idx = int(refs[start])
        f0 = refs[start + 1]
        if idx == candidate and f0 >= 0:
            paired_pitch = f0
        ref = refs[start + 2:start + width]
        if f0 > 0:
            eligible = abs(12 * math.log2(pitch / f0)) <= MAX_F0_SEMITONE_DIFF
        elif f0 == 0:
            gap = abs(vector[49] - ref[49])
            eligible = gap <= 0.065 and (vector[49] * ref[49] >= 0 or gap <= 0.035)
        if eligible:
            similarity = sum(a * b for a, b in zip(vector, ref))
            if f0 >= 0:
                centers[idx] = min(1.0, similarity)
            scores[idx] = max(scores.get(idx, -1.0), min(1.0, similarity))
    proposed = scores.get(candidate, -1.0)
    centroid = centers.get(candidate, -1.0)
    if any(
        idx != candidate and score >= 0.82 and (
            score > proposed or (
                live_score is not None and centers.get(idx, -1.0) >= 0.82 and centers[idx] > centroid
            )
        )
        for idx, score in scores.items()
    ):
        return "ambiguous_household"
    if live_score is not None and paired_pitch is not None and min(centroid, proposed) < 0.82:
        if (live_score < 0.56 + 0.085 or paired_pitch <= 0
                or abs(12 * math.log2(pitch / paired_pitch)) > 1.0):
            return "unsupported"
    return None


def _enrollment_vectors(
    vector: tuple[float, ...], previous: list[float] | None,
    examples: list[list[float]], count: int,
) -> tuple[list[float], list[float], int]:
    """Compatibility path for installations without a matching Rust library."""
    if previous is None:
        return list(vector), list(vector), 0
    dim = len(vector)
    old = _normalize_vector(previous, dim)
    centroid = list(_normalize_vector([a * (count - 1) + b for a, b in zip(old, vector)], dim))
    for index, example in enumerate(examples):
        ref = _normalize_vector(example, dim)
        if sum(a * b for a, b in zip(vector, ref)) >= 0.975:
            changed = _normalize_vector([a * 0.5 + b * 0.5 for a, b in zip(ref, vector)], dim)
            return centroid, list(changed), index
    return centroid, list(vector), len(examples)


class LocalSpeakerBiometrics:
    """Atomic `0o600` local speaker voiceprint store strictly for active household members."""

    def __init__(self, directory: Path | str, household_settings: HouseholdHeadSettings) -> None:
        self.directory = Path(directory)
        self.household_settings = household_settings
        self.state_file = self.directory / "biometric-voiceprints.json"
        self.lock_file = self.directory / ".biometric-voiceprints.lock"

    def _ensure_dir(self) -> None:
        created = not self.directory.exists()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if created:
            os.chmod(self.directory, 0o700)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self._ensure_dir()
        fd = os.open(str(self.lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _active_household_map(self, now: datetime) -> dict[str, dict[str, Any]]:
        return self._active_members(self.household_settings.status(now=now))

    @staticmethod
    def _active_members(st: dict[str, Any]) -> dict[str, dict[str, Any]]:
        allowed: dict[str, dict[str, Any]] = {}
        for m in st.get("members") or []:
            if (
                isinstance(m, dict)
                and m.get("status") == "active"
                and m.get("role") in ("gezinshoofd", "gezin")
            ):
                allowed[str(m["member_id"])] = m
        return allowed

    def _snapshot_unlocked(self) -> bytes:
        if not self.state_file.is_file():
            return b""
        try:
            return self.state_file.read_bytes()
        except OSError:
            return b""

    def _read_unlocked(self) -> dict[str, Any]:
        if not self.state_file.is_file():
            return {"contract": "EvaLocalVoiceprints/v1", "profiles": {}}
        return self._decode_snapshot()

    def _decode_snapshot(self, data: bytes | None = None) -> dict[str, Any]:
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8") if data is None else data.decode("utf-8"))
            if isinstance(raw, dict) and raw.get("contract") == "EvaLocalVoiceprints/v1":
                return raw
        except Exception:
            pass
        return {"contract": "EvaLocalVoiceprints/v1", "profiles": {}}

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        _atomic_write_json_0600(self.directory, ".biometric-voiceprints", self.state_file, data)

    def enroll_pcm(self, *, member_id: str, pcm_bytes: bytes, now: datetime | None = None) -> dict[str, Any]:
        ts = _utc_now(now)
        allowed = self._active_household_map(ts)
        if member_id not in allowed:
            raise PermissionError("Steminscriptie is uitsluitend toegestaan voor actieve gezinsleden")
        if not isinstance(pcm_bytes, (bytes, bytearray)) or not 6400 <= len(pcm_bytes) <= MAX_PCM_BYTES or len(pcm_bytes) % 2:
            raise ValueError("Ongeldige PCM-framegrootte voor lokale stemanalyse")
        pcm_bytes, _ = _speaker_sample(bytes(pcm_bytes), self.directory)
        if not pcm_bytes:
            raise ValueError("Onvoldoende spraak voor steminscriptie")
        vec, meta = extract_pcm16_voiceprint(pcm_bytes)
        try:
            from eva.operations.sherpa_speaker_bridge import extract_sherpa_speaker_embedding

            sherpa_hit = extract_sherpa_speaker_embedding(pcm_bytes, biometric_dir=self.directory)
        except Exception:
            sherpa_hit = None
        ecapa_vec = extract_ecapa192_onnx_if_available(pcm_bytes)
        updates = [("dsp64", vec, meta)]
        if sherpa_hit is not None:
            s_vec, s_space = sherpa_hit
            updates.append((s_space, s_vec, {**meta, "source": s_space}))
        if ecapa_vec is not None:
            updates.append(("ecapa192", ecapa_vec, {**meta, "source": "ecapa192_onnx"}))
        return self._enroll(member_id, updates, ts, now, allowed[member_id])

    @contextmanager
    def _enrollment_members(self, now: datetime | None) -> Iterator[dict[str, dict[str, Any]]]:
        # Lock order: voiceprints, then household. Do not call status() while
        # holding the household lock: it would acquire the same lock again.
        settings = self.household_settings
        if isinstance(settings, HouseholdHeadSettings):
            with settings._locked():
                yield self._active_members(settings._read_unlocked(_utc_now(now)))
        else:
            yield self._active_household_map(_utc_now(now))

    def _enroll(
        self, member_id: str,
        updates: list[tuple[str, tuple[float, ...], dict[str, Any]]],
        timestamp: datetime, now: datetime | None, member: dict[str, Any],
    ) -> dict[str, Any]:
        # Run expensive inference outside the lock. Commit the entire utterance
        # only after the final membership check, never one space at a time.
        with self._locked():
            state = self._enrollment_state()
            identity = ("principal_id", "principal_binding_id", "role", "display_name")
            expected = tuple(member.get(key) for key in identity)
            display = str(member["display_name"])
            result = {}
            for space, vector, meta in updates:
                result = self._update_space(state, member_id=member_id, display_name=display,
                                            space=space, vector=vector, meta=meta, now=timestamp)
            with self._enrollment_members(now) as current:
                final = current.get(member_id)
                if final is None or tuple(final.get(key) for key in identity) != expected:
                    raise PermissionError("Steminscriptie is uitsluitend toegestaan voor actieve gezinsleden")
                self._write_unlocked(state)
            return result

    def _enrollment_state(self) -> dict[str, Any]:
        # Recognition can abstain on unreadable data. Enrollment must never
        # overwrite that file with a new, empty household.
        if not self.state_file.is_file():
            return {"contract": "EvaLocalVoiceprints/v1", "profiles": {}}
        def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            value = dict(pairs)
            if len(value) != len(pairs):
                raise ValueError("Dubbele sleutel in stemprofielen")
            return value

        state = json.loads(self.state_file.read_text(encoding="utf-8"), object_pairs_hook=unique)
        if (not isinstance(state, dict) or state.get("contract") != "EvaLocalVoiceprints/v1"
                or not isinstance(state.get("profiles"), dict)):
            raise ValueError("Ongeldig bestand met stemprofielen")
        return state

    def enroll_embedding(
        self, *, member_id: str, embedding: list[float] | tuple[float, ...], now: datetime | None = None
    ) -> dict[str, Any]:
        ts = _utc_now(now)
        allowed = self._active_household_map(ts)
        if member_id not in allowed:
            raise PermissionError("Steminscriptie is uitsluitend toegestaan voor actieve gezinsleden")
        dim = len(embedding) if isinstance(embedding, (list, tuple)) else 0
        if dim not in (NATIVE_VOICEPRINT_DIM, ECAPA_VOICEPRINT_DIM, *SHERPA_VOICEPRINT_DIMS):
            raise ValueError("Stem-embedding moet 64-D (DSP) of 192/256/512-D (Neuraal) zijn")
        space = (
            "dsp64"
            if dim == NATIVE_VOICEPRINT_DIM
            else ("ecapa192" if dim == ECAPA_VOICEPRINT_DIM else f"sherpa{dim}")
        )
        vec = _normalize_vector(embedding, dim)
        return self._enroll(member_id, [(space, vec, {"source": space})], ts, now, allowed[member_id])

    def _upsert_vector(
        self,
        *,
        member_id: str,
        display_name: str,
        space: str,
        vector: tuple[float, ...],
        meta: dict[str, Any],
        now: datetime,
    ) -> dict[str, Any]:
        with self._locked():
            state = self._enrollment_state()
            result = self._update_space(state, member_id=member_id, display_name=display_name,
                                        space=space, vector=vector, meta=meta, now=now)
            self._write_unlocked(state)
            return result

    @staticmethod
    def _update_space(
        state: dict[str, Any], *, member_id: str, display_name: str,
        space: str, vector: tuple[float, ...], meta: dict[str, Any], now: datetime,
    ) -> dict[str, Any]:
        from eva.operations.native_rust_bridge import native_enroll_vectors

        dim = len(vector)
        if {"dsp64": 64, "ecapa192": 192, "sherpa192": 192, "sherpa256": 256, "sherpa512": 512}.get(space) != dim:
            raise ValueError("Ongeldige dimensie van stemprofiel")
        profiles = state["profiles"]
        entry = dict(profiles.get(member_id) or {})
        spaces = dict(entry.get("spaces") or {})
        existing = spaces.get(space)
        previous = None
        count = 1
        prev_exemplars: list[list[float]] = []
        if existing is not None:
            previous = existing["vector"]
            if not isinstance(previous, list) or len(previous) != dim:
                raise ValueError("Ongeldig bestaand stemprofiel")
            old_count = existing.get("samples", 1)
            if type(old_count) is not int or old_count < 1:
                raise ValueError("Ongeldig aantal stemvoorbeelden")
            count = min(32, old_count + 1)
            for ex in existing.get("exemplars") or []:
                if not isinstance(ex, list) or len(ex) != dim:
                    raise ValueError("Ongeldig bestaand stemvoorbeeld")
                prev_exemplars.append([round(float(x), 6) for x in ex])
            if not prev_exemplars:
                prev_exemplars.append([round(v, 6) for v in _normalize_vector(previous, dim)])

        update = native_enroll_vectors(vector, previous, prev_exemplars, count)
        if update is None:
            _normalize_vector(vector, dim)  # Validate even a first sample.
            new_vec, changed, slot = _enrollment_vectors(vector, previous, prev_exemplars, count)
        else:
            new_vec, changed, slot = update
        rounded = [round(v, 6) for v in changed]
        if slot < len(prev_exemplars):
            prev_exemplars[slot] = rounded
        else:
            prev_exemplars.append(rounded)
        new_f0 = meta.get("f0_median_hz")
        old_f0 = existing.get("f0_median_hz") if isinstance(existing, dict) else None
        resolved_f0: float | None = None
        if isinstance(new_f0, (int, float)) and 65.0 <= float(new_f0) <= 380.0:
            if isinstance(old_f0, (int, float)) and 65.0 <= float(old_f0) <= 380.0:
                resolved_f0 = round(0.65 * float(old_f0) + 0.35 * float(new_f0), 1)
            else:
                resolved_f0 = round(float(new_f0), 1)
        elif isinstance(old_f0, (int, float)) and 65.0 <= float(old_f0) <= 380.0:
            resolved_f0 = round(float(old_f0), 1)

        space_doc: dict[str, Any] = {
            "vector": [round(v, 6) for v in new_vec],
            "exemplars": prev_exemplars[-10:],
            "samples": count,
            "updated_at": _iso(now),
        }
        if resolved_f0 is not None:
            space_doc["f0_median_hz"] = resolved_f0
        spaces[space] = space_doc
        if resolved_f0 is not None:
            entry["f0_median_hz"] = resolved_f0
        entry.update(
            {
                "member_id": member_id,
                "display_name": display_name,
                "spaces": spaces,
                "updated_at": _iso(now),
            }
        )
        profiles[member_id] = entry
        state["profiles"] = profiles
        return {
            "member_id": member_id,
            "display_name": display_name,
            "space": space,
            "samples": count,
            "updated_at": _iso(now),
            "meta": meta,
        }

    def delete_voiceprint(self, member_id: str) -> bool:
        with self._locked():
            state = self._read_unlocked()
            profiles = dict(state.get("profiles") or {})
            if member_id not in profiles:
                return False
            profiles.pop(member_id, None)
            state["profiles"] = profiles
            self._write_unlocked(state)
            return True

    def match_pcm(self, pcm_bytes: bytes, *, now: datetime | None = None) -> dict[str, Any]:
        ts = _utc_now(now)
        if not isinstance(pcm_bytes, (bytes, bytearray)) or len(pcm_bytes) < 6400:
            raise ValueError("Spraakfragment is te kort (minimaal 0,2s 16 kHz PCM vereist)")
        if len(pcm_bytes) > MAX_PCM_BYTES or len(pcm_bytes) % 2 != 0:
            raise ValueError("Ongeldige PCM-framegrootte voor lokale stemanalyse")

        allowed = self._active_household_map(ts)
        if not self.state_file.is_file():
            return {"status": "unconfigured", "evidence_kind": VOICE_EVIDENCE_KIND}
        from eva.operations.native_rust_bridge import native_speaker_spaces

        with self._locked():
            snapshot = self._snapshot_unlocked()
        spaces = native_speaker_spaces(snapshot, tuple(allowed))
        if spaces is None:
            spaces = _enrolled_household_spaces(self._decode_snapshot(snapshot), allowed)
        del snapshot
        if not spaces:
            return {"status": "unconfigured", "evidence_kind": VOICE_EVIDENCE_KIND}

        eval_pcm, silero_speech_s = _speaker_sample(bytes(pcm_bytes), self.directory)
        if not eval_pcm and silero_speech_s is not None:
            return {
                "status": "no_speech",
                "reason": "silero_vad_no_speech",
                "voiced_frames": 0,
                "speech_seconds": round(silero_speech_s, 3),
                "evidence_kind": VOICE_EVIDENCE_KIND,
            }

        sustained_whisper = silero_speech_s is not None and silero_speech_s >= SUSTAINED_WHISPER_SECONDS
        try:
            vec, meta = extract_pcm16_voiceprint(eval_pcm)
        except ValueError:
            if sustained_whisper:
                return {
                    "status": "unknown_voice",
                    "reason": "unvoiced_silero_speech",
                    "voiced_frames": 0,
                    "evidence_kind": VOICE_EVIDENCE_KIND,
                }
            return {
                "status": "no_speech",
                "reason": "insufficient_voiced_audio",
                "voiced_frames": 0,
                "evidence_kind": VOICE_EVIDENCE_KIND,
            }

        voiced_frames = int(meta.get("voiced_frames") or 0)
        pitched_frames = int(meta.get("pitched_frames") or 0)
        voicing_ratio = float(meta.get("voicing_ratio") or 0.0)
        # Household ambient noises (coughs, footsteps, clatter, appliances) lack sustained
        # vocal-fold periodicity. Any Silero-confirmed human speech >= 0.35s (including
        # quiet/short whispered commands) is still scored fail-closed!
        if not sustained_whisper and (
            voiced_frames < MIN_DSP_VOICED_FRAMES
            or pitched_frames < MIN_DSP_PITCHED_FRAMES
            or voicing_ratio < MIN_DSP_VOICING_RATIO
        ):
            return {
                "status": "no_speech",
                "reason": "non_speech_ambient_audio",
                "voiced_frames": voiced_frames,
                "pitched_frames": pitched_frames,
                "voicing_ratio": round(voicing_ratio, 3),
                "evidence_kind": VOICE_EVIDENCE_KIND,
            }

        obs_f0 = (
            float(meta["f0_median_hz"])
            if isinstance(meta.get("f0_median_hz"), (int, float))
            and pitched_frames >= 3
            else None
        )
        try:
            from eva.operations.sherpa_speaker_bridge import extract_sherpa_speaker_embedding

            # Only compute representations for which an active reference exists.
            sherpa_hit = (extract_sherpa_speaker_embedding(eval_pcm, biometric_dir=self.directory, enrolled_spaces=spaces)
                          if any(name.startswith("sherpa") for name in spaces) else None)
        except Exception:
            sherpa_hit = None
        if sherpa_hit is not None:
            s_vec, s_space = sherpa_hit
            s_res = self._match_vector(s_vec, space=s_space, now=ts, observed_f0_hz=obs_f0, require_f0=True, dsp_vector=vec, require_support=True)
            if s_res.get("status") != "unconfigured":
                s_res["voiced_frames"] = voiced_frames
                if obs_f0 is not None:
                    s_res["f0_median_hz"] = round(obs_f0, 1)
                return s_res
        ecapa_vec = extract_ecapa192_onnx_if_available(eval_pcm) if "ecapa192" in spaces else None
        if ecapa_vec is not None:
            ecapa_res = self._match_vector(ecapa_vec, space="ecapa192", now=ts, observed_f0_hz=obs_f0, require_f0=True, dsp_vector=vec, require_support=True)
            if ecapa_res.get("status") != "unconfigured":
                ecapa_res["voiced_frames"] = voiced_frames
                if obs_f0 is not None:
                    ecapa_res["f0_median_hz"] = round(obs_f0, 1)
                return ecapa_res
        res = self._match_vector(vec, space="dsp64", now=ts, observed_f0_hz=obs_f0, require_f0=True,
                                 live_pcm=eval_pcm)
        res["voiced_frames"] = voiced_frames
        if obs_f0 is not None:
            res["f0_median_hz"] = round(obs_f0, 1)
        return res

    def match_embedding(
        self, embedding: list[float] | tuple[float, ...], *, now: datetime | None = None
    ) -> dict[str, Any]:
        ts = _utc_now(now)
        dim = len(embedding) if isinstance(embedding, (list, tuple)) else 0
        if dim not in (NATIVE_VOICEPRINT_DIM, ECAPA_VOICEPRINT_DIM, *SHERPA_VOICEPRINT_DIMS):
            raise ValueError("Stem-embedding moet 64-D of 192/256/512-D zijn")
        space = (
            "dsp64"
            if dim == NATIVE_VOICEPRINT_DIM
            else ("ecapa192" if dim == ECAPA_VOICEPRINT_DIM else f"sherpa{dim}")
        )
        vec = _normalize_vector(embedding, dim)
        return self._match_vector(vec, space=space, now=ts)

    @staticmethod
    def _native_result(hit: tuple[int, float, float], active: tuple[str, ...],
                       allowed: dict[str, dict[str, Any]], space: str) -> dict[str, Any]:
        index, score, gap = hit
        if index == -4:
            return {"status": "unconfigured", "evidence_kind": VOICE_EVIDENCE_KIND}
        if index in (-3, -2):
            reason = "ambiguous_household" if index == -3 else "f0_pitch_mismatch"
            return {"status": "unknown_voice", "reason": reason, "evidence_kind": VOICE_EVIDENCE_KIND}
        minimum = 0.82 if space == "dsp64" else 0.56
        if not 0 <= index < len(active) or not minimum <= score <= 1 or not 0.085 <= gap <= 2:
            return {"status": "unknown_voice", "evidence_kind": VOICE_EVIDENCE_KIND}
        mid = active[index]
        return {"status": "household_voice_candidate", "member_id": mid,
                "display_name": str(allowed[mid]["display_name"]), "space": space,
                "similarity_ppm": round(score * 1_000_000), "margin_ppm": round(gap * 1_000_000),
                "evidence_kind": VOICE_EVIDENCE_KIND}

    def _match_vector(
        self,
        vec: tuple[float, ...],
        *,
        space: str,
        now: datetime,
        observed_f0_hz: float | None = None,
        require_f0: bool = False,
        live_pcm: bytes | None = None,
        dsp_vector: tuple[float, ...] | None = None,
        require_support: bool = False,
    ) -> dict[str, Any]:
        dim = len(vec)
        allowed = self._active_household_map(now)
        if not self.state_file.is_file():
            return {"status": "unconfigured", "evidence_kind": VOICE_EVIDENCE_KIND}
        if space == "dsp64":
            with self._locked():
                state = self._read_unlocked()
        else:
            from eva.operations.native_rust_bridge import native_neural_speaker

            with self._locked():
                snapshot = self._snapshot_unlocked()
            active = tuple(allowed)
            hit = native_neural_speaker(snapshot, active, space, vec, observed_f0_hz, require_f0, dsp_vector,
                                        require_support=require_support)
            if hit is not None:
                return self._native_result(hit, active, allowed, space)
            state = self._decode_snapshot(snapshot)
            del snapshot
        profiles = state.get("profiles") or {}
        eligible_entries: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        for mid, entry in profiles.items():
            if mid not in allowed or not isinstance(entry, dict):
                continue
            sp = (entry.get("spaces") or {}).get(space)
            if not isinstance(sp, dict) or not isinstance(sp.get("vector"), list) or len(sp["vector"]) != dim:
                continue
            eligible_entries.append((mid, entry, sp))
        configured_count = len(eligible_entries)
        if configured_count == 0:
            return {"status": "unconfigured", "evidence_kind": VOICE_EVIDENCE_KIND}

        if live_pcm is not None and space == "dsp64" and require_f0 and observed_f0_hz is not None:
            from eva.operations.native_rust_bridge import live_speaker_score

            refs = _dsp_references(eligible_entries)
            hit = live_speaker_score(vec, observed_f0_hz, refs, live_pcm)
            if hit is not None:
                return self._native_result(hit, tuple(row[0] for row in eligible_entries), allowed, space)

        scored: list[tuple[float, str, str]] = []
        divided: set[str] = set()
        for mid, entry, sp in eligible_entries:
            ref = _normalize_vector(sp["vector"], dim)
            ref_f0 = sp.get("f0_median_hz") or entry.get("f0_median_hz")
            has_ref_f0 = isinstance(ref_f0, (int, float)) and 65.0 <= float(ref_f0) <= 380.0
            has_obs_f0 = isinstance(observed_f0_hz, (int, float)) and 65.0 <= float(observed_f0_hz) <= 380.0
            if require_f0 and not has_obs_f0 and (space == "dsp64" or (configured_count == 1 and has_ref_f0)):
                continue
            if has_obs_f0 and has_ref_f0:
                assert observed_f0_hz is not None and ref_f0 is not None
                semitone_diff = 12.0 * abs(math.log2(float(observed_f0_hz) / float(ref_f0)))
                if semitone_diff > MAX_F0_SEMITONE_DIFF:
                    continue
            elif space == "dsp64" and dim == NATIVE_VOICEPRINT_DIM:
                if (vec[49] * ref[49] < 0.0 and abs(vec[49] - ref[49]) > 0.035) or abs(vec[49] - ref[49]) > 0.065:
                    continue
            cosine = max(-1.0, min(1.0, sum(a * b for a, b in zip(vec, ref))))
            examples = sp.get("exemplars") or []
            supporting = 0
            for ex in examples:
                if isinstance(ex, list) and len(ex) == dim:
                    ex_ref = _normalize_vector(ex, dim)
                    ex_cos = max(-1.0, min(1.0, sum(a * b for a, b in zip(vec, ex_ref))))
                    supporting += int(ex_cos >= 0.56)
                    if ex_cos > cosine:
                        cosine = ex_cos
            if require_support and len(examples) >= 2 and supporting * 2 <= len(examples):
                divided.add(mid)
            scored.append((cosine, mid, str(allowed[mid]["display_name"])))
        if not scored:
            return {"status": "unknown_voice", "reason": "f0_pitch_mismatch", "evidence_kind": VOICE_EVIDENCE_KIND}
        scored.sort(key=lambda r: r[0], reverse=True)
        best_cos, best_id, best_name = scored[0]
        margin = 1.0 if len(scored) == 1 else (best_cos - scored[1][0])
        min_cos = 0.82 if space == "dsp64" else 0.56
        min_margin = 0.085 if len(scored) > 1 else 0.0
        if live_pcm is not None and space == "dsp64" and len(scored) > 1 and scored[1][0] >= min_cos and margin < min_margin:
            return {"status": "unknown_voice", "reason": "ambiguous_household", "evidence_kind": VOICE_EVIDENCE_KIND}
        if best_cos < min_cos or margin < min_margin or (best_id in divided and best_cos < 0.56 + 0.085):
            return {"status": "unknown_voice", "evidence_kind": VOICE_EVIDENCE_KIND}
        # A short or unpitched clip cannot bypass a paired enrollment's
        # corroboration merely because more than one profile is active.
        if require_support and not (observed_f0_hz is not None and 65 <= observed_f0_hz <= 380):
            if "dsp64" in (profiles[best_id].get("spaces") or {}):
                return {"status": "unknown_voice", "evidence_kind": VOICE_EVIDENCE_KIND}
        if dsp_vector is not None and observed_f0_hz is not None and 65 <= observed_f0_hz <= 380:
            # Compare the same snapshot and the same audio. Ignore unregistered
            # or inactive people and any space without a DSP reference.
            dsp_entries = []
            for mid, entry in profiles.items():
                if mid not in allowed or not isinstance(entry, dict):
                    continue
                dsp = (entry.get("spaces") or {}).get("dsp64")
                if isinstance(dsp, dict) and isinstance(dsp.get("vector"), list) and len(dsp["vector"]) == NATIVE_VOICEPRINT_DIM:
                    dsp_entries.append((mid, entry, dsp))
            ids = [row[0] for row in dsp_entries]
            if require_support and best_id not in ids and "dsp64" in (profiles[best_id].get("spaces") or {}):
                # A damaged paired enrollment cannot become a neural-only one.
                return {"status": "unknown_voice", "evidence_kind": VOICE_EVIDENCE_KIND}
            # A neural-only enrollment gets a distinct unused index. It must
            # never be mistaken for the first available DSP profile.
            index = ids.index(best_id) if best_id in ids else len(ids)
            if ids:
                refs = _dsp_references(dsp_entries)
                veto = _speaker_veto(dsp_vector, observed_f0_hz, refs, index,
                                     live_score=best_cos if require_support else None)
                if veto == "ambiguous_household":
                    return {"status": "unknown_voice", "reason": veto, "evidence_kind": VOICE_EVIDENCE_KIND}
                if veto:
                    return {"status": "unknown_voice", "evidence_kind": VOICE_EVIDENCE_KIND}
        return {
            "status": "household_voice_candidate",
            "member_id": best_id,
            "display_name": best_name,
            "similarity_ppm": round(best_cos * 1_000_000),
            "margin_ppm": round(margin * 1_000_000),
            "space": space,
            "evidence_kind": VOICE_EVIDENCE_KIND,
        }

    def status_summary(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Public status summary without disclosing any stored voiceprint vectors."""
        ts = _utc_now(now)
        allowed = self._active_household_map(ts)
        raw_profiles: dict[str, Any] = {}
        if self.state_file.is_file():
            with self._locked():
                raw_profiles = dict(self._read_unlocked().get("profiles") or {})
        enrolled_out = []
        for mid, member in allowed.items():
            prof = raw_profiles.get(mid)
            spaces = list((prof.get("spaces") or {}).keys()) if isinstance(prof, dict) else []
            samples = (
                sum(int(v.get("samples", 0)) for v in (prof.get("spaces") or {}).values() if isinstance(v, dict))
                if isinstance(prof, dict)
                else 0
            )
            enrolled_out.append(
                {
                    "member_id": mid,
                    "display_name": member["display_name"],
                    "role": member["role"],
                    "enrolled": bool(spaces),
                    "spaces": spaces,
                    "sample_count": samples,
                    "updated_at": prof.get("updated_at") if isinstance(prof, dict) else None,
                }
            )
        return {
            "contract": "EvaSpeakerBiometricsSummary/v1",
            "evidence_kind": VOICE_EVIDENCE_KIND,
            "cloud_storage": False,
            "members": enrolled_out,
        }


class BiometricPresenceFusion:
    """Multi-frame camera tracklet fuser, quiet visitor ledger, speaker matcher & bystander privacy shield."""

    def __init__(self, directory: Path | str, household_settings: HouseholdHeadSettings) -> None:
        self.directory = Path(directory)
        self.household_settings = household_settings
        self.speaker = LocalSpeakerBiometrics(self.directory, household_settings)
        self.visitor_file = self.directory / "holostage-visitors.json"
        self.visitor_lock_file = self.directory / ".holostage-visitors.lock"

        self._mem_lock = threading.Lock()
        self._tracklets: OrderedDict[str, _ActiveFaceTracklet] = OrderedDict()
        self._last_household_candidate: dict[str, Any] | None = None
        self._last_household_seen_at: datetime | None = None
        self._shield_until: datetime | None = None
        self._shield_reason: str = ""
        self._manual_shield_lock: bool = False
        self._gaze_engaged_until: datetime | None = None
        self._last_visitor_by_source: dict[str, tuple[str, datetime]] = {}

    def _ensure_dir(self) -> None:
        created = not self.directory.exists()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if created:
            os.chmod(self.directory, 0o700)

    @contextmanager
    def _visitor_locked(self) -> Iterator[None]:
        self._ensure_dir()
        fd = os.open(str(self.visitor_lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _resolve_person_label(
        self, raw_label: str | None, *, now: datetime
    ) -> tuple[Literal["household", "non_household_acquaintance", "unknown"], str | None, str | None]:
        """Map an enrolled face label strictly against active household members in PersonDirectory."""
        if not raw_label or not raw_label.strip():
            return "unknown", None, None
        cleaned = raw_label.strip()
        norm = cleaned.casefold()
        st = self.household_settings.status(now=now)
        for m in st.get("members") or []:
            if not isinstance(m, dict) or m.get("status") != "active":
                continue
            m_name = str(m.get("display_name") or "").strip()
            m_id = str(m.get("member_id") or "").strip()
            m_role = str(m.get("role") or "")
            first_token = m_name.split()[0].casefold() if m_name else ""
            if norm in {m_id.casefold(), m_name.casefold()} or (first_token and norm.split()[0] == first_token):
                if m_role in ("gezinshoofd", "gezin"):
                    return "household", m_id, m_name
                return "non_household_acquaintance", None, m_name
        # Non-resident acquaintances or remote family are never treated as household residents.
        return "non_household_acquaintance", None, cleaned[:48]

    def _evict_stale_tracklets_unlocked(self, now: datetime) -> None:
        stale = [
            tid
            for tid, tr in self._tracklets.items()
            if (now - tr.last_seen).total_seconds() > MAX_TRACKLET_RETENTION_SECONDS
        ]
        for tid in stale:
            self._tracklets.pop(tid, None)
        while len(self._tracklets) > MAX_ACTIVE_TRACKLETS:
            self._tracklets.popitem(last=False)

    def observe_camera_frame(
        self,
        *,
        source_id: str,
        room_id: str = "woonkamer",
        faces: list[BiometricFrameFaceInput | dict[str, Any]],
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Fuse multi-frame face detections, update quiet visitor ledger & trigger Bystander Privacy Shield."""
        ts = _utc_now(now)
        clean_source = _clean_source_id(source_id)
        clean_room = re.sub(r"[^a-z0-9_-]+", "_", (room_id or "algemeen").lower()).strip("_")[:40] or "algemeen"
        parsed_faces = [
            f if isinstance(f, BiometricFrameFaceInput) else BiometricFrameFaceInput.model_validate(f)
            for f in faces[:8]
        ]

        visitor_to_record: tuple[str, str, datetime, int, float, float] | None = None

        with self._mem_lock:
            self._evict_stale_tracklets_unlocked(ts)
            matched_tids: set[str] = set()
            bystander_detected = False
            bystander_reason = ""
            best_household_in_frame: dict[str, Any] | None = None

            for face in parsed_faces:
                x1, y1, x2, y2 = face.bbox
                if x2 <= x1 or y2 <= y1 or x1 < 0 or y1 < 0 or x2 > 100_000 or y2 > 100_000:
                    continue
                area = (x2 - x1) * (y2 - y1)
                area_score = min(1.0, area / 6400.0)
                quality = round(0.35 * area_score + 0.25 * face.det_score + 0.20 * face.sharpness + 0.20 * face.frontal_pose, 4)
                is_sharp_frontal = (
                    area >= 1400
                    and face.det_score >= 0.58
                    and face.sharpness >= 0.42
                    and face.frontal_pose >= 0.45
                )

                # Associate with existing tracklet on same source_id
                best_tid: str | None = None
                best_score = -1.0
                for tid, tr in self._tracklets.items():
                    if tid in matched_tids or tr.source_id != clean_source:
                        continue
                    if (ts - tr.last_seen).total_seconds() > MAX_TRACKLET_GAP_SECONDS:
                        continue
                    iou, rel_shift = _bbox_iou_and_shift(tr.bbox, face.bbox)
                    if iou >= 0.20 or rel_shift <= 1.35:
                        assoc_score = iou - 0.35 * rel_shift
                        if assoc_score > best_score:
                            best_score = assoc_score
                            best_tid = tid

                if best_tid is None:
                    raw_seed = f"{clean_source}:{ts.timestamp():.3f}:{face.bbox}"
                    best_tid = "trk_" + hashlib.sha256(raw_seed.encode("utf-8")).hexdigest()[:12]
                    tr = _ActiveFaceTracklet(
                        tracklet_id=best_tid,
                        source_id=clean_source,
                        room_id=clean_room,
                        first_seen=ts,
                        last_seen=ts,
                        bbox=face.bbox,
                    )
                    self._tracklets[best_tid] = tr
                else:
                    tr = self._tracklets[best_tid]
                    tr.last_seen = ts
                    tr.bbox = face.bbox
                    self._tracklets.move_to_end(best_tid)

                matched_tids.add(best_tid)
                tr.total_frames += 1
                tr.best_quality = max(tr.best_quality, quality)

                if face.gaze_engaged and face.frontal_pose >= 0.68 and area >= 1400:
                    tr.gaze_streak += 1
                else:
                    tr.gaze_streak = max(0, tr.gaze_streak - 1)

                kind, member_id, display_name = (
                    self._resolve_person_label(face.person_label, now=ts)
                    if face.status == "known_candidate"
                    else ("unknown", None, None)
                )

                if kind == "non_household_acquaintance":
                    bystander_detected = True
                    bystander_reason = "non_household_acquaintance_present"
                elif kind == "unknown":
                    if area >= 900 and face.det_score >= 0.52:
                        bystander_detected = True
                        bystander_reason = bystander_reason or "unknown_face_present"
                    if is_sharp_frontal:
                        tr.sharp_frames += 1
                        tr.unknown_sharp_weight += quality
                        dwell = (tr.last_seen - tr.first_seen).total_seconds()
                        if (
                            tr.sharp_frames >= MIN_VISITOR_SHARP_FRAMES
                            and dwell >= MIN_VISITOR_DWELL_SECONDS
                            and not tr.candidate_weights
                        ):
                            visitor_to_record = (
                                tr.source_id,
                                tr.room_id,
                                tr.first_seen,
                                tr.sharp_frames,
                                tr.best_quality,
                                dwell,
                            )
                elif kind == "household" and member_id and display_name and is_sharp_frontal:
                    tr.sharp_frames += 1
                    w = max(0.2, quality)
                    tr.candidate_weights[member_id] = tr.candidate_weights.get(member_id, 0.0) + w
                    tr.candidate_weighted_sim[member_id] = (
                        tr.candidate_weighted_sim.get(member_id, 0.0) + w * face.similarity_ppm
                    )
                    tr.candidate_weighted_margin[member_id] = (
                        tr.candidate_weighted_margin.get(member_id, 0.0) + w * face.margin_ppm
                    )

                    tot_w = tr.candidate_weights[member_id]
                    fused_sim = round(tr.candidate_weighted_sim[member_id] / tot_w)
                    fused_margin = round(tr.candidate_weighted_margin[member_id] / tot_w)
                    confirmed_tracklet = (
                        (tr.sharp_frames >= 2 and fused_sim >= 340_000 and fused_margin >= 65_000)
                        or (quality >= 0.80 and fused_sim >= 460_000 and fused_margin >= 90_000)
                    )
                    if confirmed_tracklet:
                        cand = {
                            "member_id": member_id,
                            "display_name": display_name,
                            "tracklet_id": tr.tracklet_id,
                            "room_id": clean_room,
                            "sharp_frames": tr.sharp_frames,
                            "fused_similarity_ppm": fused_sim,
                            "fused_margin_ppm": fused_margin,
                            "gaze_to_talk_ready": tr.gaze_streak >= 2,
                            "evidence_kind": FACE_EVIDENCE_KIND,
                        }
                        if (
                            best_household_in_frame is None
                            or cand["fused_similarity_ppm"] > best_household_in_frame["fused_similarity_ppm"]
                        ):
                            best_household_in_frame = cand
                        if tr.gaze_streak >= 2:
                            self._gaze_engaged_until = ts + timedelta(seconds=8)

            if bystander_detected:
                self._shield_until = ts + timedelta(seconds=SHIELD_HOLD_SECONDS)
                self._shield_reason = bystander_reason
            elif best_household_in_frame is not None:
                self._last_household_candidate = best_household_in_frame
                self._last_household_seen_at = ts

        if visitor_to_record is not None:
            v_source, v_room, v_first, v_sharp, v_qual, dwell_s = visitor_to_record
            self._record_lingering_visitor(
                source_id=v_source,
                room_id=v_room,
                first_seen=v_first,
                sharp_frames=v_sharp,
                best_quality=v_qual,
                dwell_seconds=dwell_s,
                now=ts,
            )

        return self.snapshot(now=ts)

    def observe_voice_pcm(self, pcm_bytes: bytes, *, now: datetime | None = None) -> dict[str, Any]:
        ts = _utc_now(now)
        return self.apply_voice_match(self.speaker.match_pcm(pcm_bytes, now=ts), now=ts)

    def apply_voice_match(self, match: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
        """Apply one locally verified observation without re-running inference under the live lock."""
        ts = _utc_now(now)
        with self._mem_lock:
            if match.get("status") in {"unverified", "unknown_voice"}:
                self._last_household_candidate = None
                self._last_household_seen_at = None
            if match.get("status") == "unknown_voice":
                voice_until = ts + timedelta(seconds=SHIELD_HOLD_SECONDS)
                visual_active = (self._shield_until is not None and ts < self._shield_until
                                 and self._shield_reason not in ("", "unknown_voice_present"))
                self._shield_until = max(self._shield_until, voice_until) if self._shield_until is not None else voice_until
                if not visual_active:
                    self._shield_reason = "unknown_voice_present"
            elif match.get("status") == "household_voice_candidate":
                self._last_household_candidate = {
                    "member_id": match["member_id"], "display_name": match["display_name"],
                    "similarity_ppm": match["similarity_ppm"], "margin_ppm": match["margin_ppm"],
                    "evidence_kind": VOICE_EVIDENCE_KIND,
                }
                self._last_household_seen_at = ts
                # Clear an automatic voice-only false alarm once a household voice is verified;
                # manual owner locks and visual bystander shields remain enforced.
                if not self._manual_shield_lock and self._shield_reason == "unknown_voice_present":
                    self._shield_until = None
                    self._shield_reason = ""
        return match

    def set_manual_privacy_shield(self, locked: bool, *, now: datetime | None = None) -> dict[str, Any]:
        ts = _utc_now(now)
        with self._mem_lock:
            self._manual_shield_lock = bool(locked)
            if not locked:
                self._shield_until = None
                self._shield_reason = ""
            else:
                self._shield_reason = "manual_owner_lock"
        return self.snapshot(now=ts)

    def _read_visitors_unlocked(self) -> list[dict[str, Any]]:
        if not self.visitor_file.is_file():
            return []
        try:
            raw = json.loads(self.visitor_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("visitors"), list):
                return [v for v in raw["visitors"] if isinstance(v, dict)]
        except Exception:
            pass
        return []

    def _write_visitors_unlocked(self, rows: list[dict[str, Any]]) -> None:
        bounded = list(rows)
        while len(bounded) > MAX_VISITOR_CARDS:
            # Preserve owner-classified neighbors/couriers; evict oldest unreviewed/ignored entries first
            evict_idx = next(
                (
                    i
                    for i in range(len(bounded) - 1, -1, -1)
                    if bounded[i].get("classification") not in ("bekende_buur", "bezorger")
                ),
                len(bounded) - 1,
            )
            bounded.pop(evict_idx)
        _atomic_write_json_0600(
            self.directory,
            ".holostage-visitors",
            self.visitor_file,
            {"contract": "EvaVisitorReviewLedger/v1", "visitors": bounded},
        )

    def _record_lingering_visitor(
        self,
        *,
        source_id: str,
        room_id: str,
        first_seen: datetime,
        sharp_frames: int,
        best_quality: float,
        dwell_seconds: float,
        now: datetime,
    ) -> None:
        with self._visitor_locked():
            rows = self._read_visitors_unlocked()
            # Coalesce repeated lingering frames on the same source within cooldown
            existing_idx: int | None = None
            for idx, row in enumerate(rows):
                if row.get("source_id") == source_id:
                    try:
                        age = (now - _parse_iso(str(row["last_seen_at"]))).total_seconds()
                        if 0.0 <= age <= VISITOR_COOLDOWN_SECONDS:
                            existing_idx = idx
                            break
                    except Exception:
                        continue
            if existing_idx is not None:
                cur = dict(rows[existing_idx])
                cur["last_seen_at"] = _iso(now)
                cur["dwell_seconds"] = round(max(float(cur.get("dwell_seconds", 0.0)), dwell_seconds), 1)
                cur["sharp_frames"] = max(int(cur.get("sharp_frames", 1)), sharp_frames)
                cur["frontal_quality"] = round(max(float(cur.get("frontal_quality", 0.0)), best_quality), 3)
                rows[existing_idx] = VisitorReviewEntry.model_validate(cur).model_dump(mode="json")
            else:
                vid = "vis_" + hashlib.sha256(f"{source_id}:{_iso(first_seen)}".encode("utf-8")).hexdigest()[:12]
                entry = VisitorReviewEntry(
                    visitor_id=vid,
                    source_id=source_id,
                    room_id=room_id,
                    first_seen_at=_iso(first_seen),
                    last_seen_at=_iso(now),
                    dwell_seconds=round(dwell_seconds, 1),
                    sharp_frames=sharp_frames,
                    frontal_quality=round(best_quality, 3),
                    classification="unreviewed",
                    note_nl="",
                    chat_interrupt_sent=False,
                )
                rows.insert(0, entry.model_dump(mode="json"))
            self._write_visitors_unlocked(rows)

    def classify_visitor(
        self,
        *,
        visitor_id: str,
        classification: VisitorClassification,
        note_nl: str = "",
    ) -> list[dict[str, Any]]:
        clean_note = re.sub(r"\s+", " ", (note_nl or "")).strip()[:160]
        with self._visitor_locked():
            rows = self._read_visitors_unlocked()
            found = False
            out: list[dict[str, Any]] = []
            for row in rows:
                if row.get("visitor_id") == visitor_id:
                    found = True
                    updated = dict(row)
                    updated["classification"] = classification
                    updated["note_nl"] = clean_note
                    out.append(VisitorReviewEntry.model_validate(updated).model_dump(mode="json"))
                else:
                    out.append(row)
            if not found:
                raise ValueError("Bezoekerskaartje niet gevonden")
            self._write_visitors_unlocked(out)
            return out

    def list_visitors(self) -> list[dict[str, Any]]:
        if not self.visitor_file.is_file():
            return []
        with self._visitor_locked():
            return self._read_visitors_unlocked()

    def is_privacy_shield_active(self, *, now: datetime | None = None) -> tuple[bool, str]:
        ts = _utc_now(now)
        with self._mem_lock:
            if self._manual_shield_lock:
                return True, "manual_owner_lock"
            if self._shield_until is not None and ts < self._shield_until:
                return True, self._shield_reason or "bystander_present"
            return False, ""

    def snapshot(self, *, now: datetime | None = None) -> dict[str, Any]:
        ts = _utc_now(now)
        shield_active, shield_reason = self.is_privacy_shield_active(now=ts)
        with self._mem_lock:
            self._evict_stale_tracklets_unlocked(ts)
            gaze_active = bool(self._gaze_engaged_until is not None and ts < self._gaze_engaged_until)
            cand = None
            if (
                not shield_active
                and self._last_household_candidate is not None
                and self._last_household_seen_at is not None
                and (ts - self._last_household_seen_at).total_seconds() <= 90.0
            ):
                cand = dict(self._last_household_candidate)
            active_tracklets = len(self._tracklets)

        visitors = [] if shield_active else self.list_visitors()
        return {
            "contract": "EvaBiometricPresenceState/v1",
            "observed_at": _iso(ts),
            "privacy_shield_active": shield_active,
            "privacy_shield_reason": shield_reason,
            "gaze_to_talk_active": gaze_active and not shield_active,
            "chat_interrupt_policy": "never_spam_unknown_visitors",
            "active_tracklets": active_tracklets,
            "household_candidate": cand,
            "speaker_biometrics": self.speaker.status_summary(now=ts),
            "visitors_review": visitors,
        }


__all__ = [
    "BiometricPresenceFusion",
    "FACE_EVIDENCE_KIND",
    "LocalSpeakerBiometrics",
    "VOICE_EVIDENCE_KIND",
    "extract_pcm16_voiceprint",
]

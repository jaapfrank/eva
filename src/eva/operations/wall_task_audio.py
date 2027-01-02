"""Bounded local audio recognition for one wall microphone. No action authority."""

from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
import json
from pathlib import Path
import threading
from tempfile import TemporaryDirectory
import time
from typing import Any

from eva.adapters.local_tokenizer import native_text, trim_native_heap

_RATE = 16000
# Match the worker standby window. Never reuse a decoder after a turn.
_MODEL_IDLE_SECONDS = 15 * 60
_QUIET = 9 * 320
_LOCK = threading.Condition()
_model: tuple[Path, Any] | None = None
_first_decoder: Any = None
_loading: Path | None = None
_failed: Path | None = None
_last_use = 0.0
_speaker_requested_at: float | None = None


def _model_path(service) -> Path:
    from eva.operations.appliance_fastpath import LocalDutchWakeWordDaemon

    return service.runtime_root / "wakeword" / LocalDutchWakeWordDaemon.MODEL_DIR_NAME


def _wall_model(vosk, path: Path):
    """Use a smaller search beam for short questions without editing the wake model."""
    conf = path / "conf" / "model.conf"
    settings = conf.read_text(encoding="utf-8")
    if "--beam=13.0" not in settings or "--max-active=7000" not in settings:
        return vosk.Model(str(path))
    with TemporaryDirectory(prefix="eva-wall-vosk-") as tmp:
        base = Path(tmp)
        for part in path.iterdir():
            if part.name != "conf":
                (base / part.name).symlink_to(part, target_is_directory=part.is_dir())
        (base / "conf").mkdir()
        for part in conf.parent.iterdir():
            if part != conf:
                (base / "conf" / part.name).symlink_to(part)
        (base / "conf" / conf.name).write_text(
            settings.replace("--beam=13.0", "--beam=5").replace("--max-active=7000", "--max-active=1400"),
            encoding="utf-8",
        )
        return vosk.Model(str(base))


def _prepare_speaker(service) -> None:
    # Only load installed models. No probe, samples or speaker decision.
    try:
        from eva.application.holostage import HoloStageManager

        HoloStageManager(service._model_providers_dir()).biometrics.speaker.prepare_models()
    except Exception:
        pass


def _load(path: Path) -> None:
    global _model, _first_decoder, _loading, _failed, _last_use
    try:
        vosk = import_module("vosk")
        vosk.SetLogLevel(-1)
        model = _wall_model(vosk, path)
    except Exception:
        with _LOCK:
            _loading = None
            _failed = path
            _LOCK.notify_all()
        return
    # Construct one pristine decoder in the existing loader. No samples,
    # turn state or timer until an admitted packet claims it under the lock.
    try:
        decoder = vosk.KaldiRecognizer(model, _RATE)
    except Exception:
        decoder = None  # The normal on-demand path can still recover.
    with _LOCK:
        _model = (path, model)
        _first_decoder = decoder
        del decoder
        _loading = None
        _last_use = time.monotonic()
        _LOCK.notify_all()
        # The loading thread also retires the idle model. No permanent worker.
        while (remaining := _MODEL_IDLE_SECONDS - (time.monotonic() - _last_use)) > 0:
            _LOCK.wait(remaining)
        _model = None
        unused, _first_decoder = _first_decoder, None
    # Release both native handles outside the lock before trimming.
    del unused, model
    trim_native_heap()


def warm(service) -> bool:
    """Start or reuse an installed Dutch model. Never download or block the call."""
    global _loading, _last_use, _speaker_requested_at
    try:
        path = _model_path(service)
    except (AttributeError, OSError, TypeError):
        return False
    with _LOCK:
        if _model:
            if _model[0] != path:
                return False
            _last_use = time.monotonic()
            # A silent tap renews Vosk, but does not touch the speaker
            # models. Only a scheduled preparation starts their cooldown.
            if _speaker_requested_at is not None and _last_use - _speaker_requested_at < 55:
                return True
        else:
            if _loading is not None:
                return _loading == path
            if _failed == path or not (path / "conf").is_dir():
                return False
            _loading = path
            try:
                threading.Thread(target=_load, args=(path,), daemon=True, name="eva-wall-stt").start()
            except RuntimeError:
                _loading = None
                return False
        # The speaker models retire independently after a minute.
        try:
            threading.Thread(target=_prepare_speaker, args=(service,), daemon=True, name="eva-wall-speaker").start()
            _speaker_requested_at = time.monotonic()
        except RuntimeError:
            _speaker_requested_at = None  # The next tap can try again.
        return True


@dataclass
class _Clip:
    turns: Any
    turn_id: str
    recognizer: Any
    expiry: threading.Timer
    samples: int = 0
    quiet: int = 0
    busy: bool = False


_clips: dict[int, _Clip] = {}


def discard(turns) -> None:
    """Release the recognizer without retaining samples, words or partial results."""
    with _LOCK:
        clip = _clips.pop(id(turns), None)
        if clip:
            clip.expiry.cancel()


def _expire(key: int, turn_id: str) -> None:
    with _LOCK:
        current = _clips.get(key)
        if current and current.turn_id == turn_id:
            _clips.pop(key)


def _start(service, turns, turn_id: str) -> _Clip | None:
    global _last_use, _first_decoder
    # Called under the short reservation lock. At most two active decoders.
    if len(_clips) >= 2 or not _model or _model[0] != _model_path(service):
        return None
    _last_use = time.monotonic()
    decoder, _first_decoder = _first_decoder, None
    if decoder is None:
        decoder = import_module("vosk").KaldiRecognizer(_model[1], _RATE)
    timer = threading.Timer(6, _expire, args=(id(turns), turn_id))
    timer.daemon = True
    clip = _Clip(turns, turn_id, decoder, timer)
    timer.start()
    _clips[id(turns)] = clip
    return clip


def _decode(clip: _Clip, data: bytes, final: bool) -> str | None:
    if clip.recognizer.AcceptWaveform(data):
        # A completed internal segment is ambiguous. Never return only its tail.
        raise ValueError("multiple segments")
    if not final or clip.quiet < _QUIET or clip.samples < 8000:
        return None
    words = json.loads(clip.recognizer.FinalResult()).get("text")
    return words.strip() if isinstance(words, str) and 0 < len(words) <= 240 else None


def process(service, turns, turn_id, pcm, offset, final, on_active=None, recheck=None) -> str | None:
    """Consume consecutive 20 ms frames at sample offsets. Only a final clip may yield text."""
    if (not isinstance(turn_id, str) or not turn_id or len(turn_id) > 128
            or not isinstance(pcm, str)
            or type(offset) is not int or offset < 0 or type(final) is not bool):
        discard(turns)
        return None
    try:
        data, quiet = native_text().pcm_task_chunk(pcm, offset)
        samples = len(data) // 2
        can_start = offset == 0 and warm(service)
        opening = offset == 0 and samples >= 5120 and quiet < samples
        # A muted connection needs no transcript. Overlap it with cold loading,
        # including the ordinary handoff when no decoder will be available.
        if opening and on_active:
            with _LOCK:
                first = id(turns) not in _clips
            if first:
                on_active()
        waited = False
        with _LOCK:
            clip = _clips.get(id(turns))
            if clip is None and can_start:
                # The sender only sends each suffix once. Losing offset zero
                # loses the whole local turn. Use at most the quiet frames
                # still needed for a final, never wait on a completed clip.
                if opening and not final and quiet < _QUIET and _loading is not None and len(_clips) < 2:
                    waited = True
                    _LOCK.wait_for(lambda: _loading is None, timeout=(_QUIET - quiet) / _RATE)
                    if id(turns) in _clips:
                        return None
                clip = _start(service, turns, turn_id)
            if clip is not None:
                if clip.busy or clip.turn_id != turn_id or clip.samples != offset:
                    _clips.pop(id(turns))
                    clip.expiry.cancel()
                    return None
                clip.busy = True
                clip.samples += samples
                clip.quiet = clip.quiet + quiet if quiet == samples else quiet
        if clip is None:
            return None
        if waited and recheck:
            recheck()
        words = _decode(clip, data, final)
    except Exception:
        discard(turns)
        return None
    with _LOCK:
        if _clips.get(id(turns)) is not clip:
            return None
        clip.busy = False
        if final:
            _clips.pop(id(turns))
            clip.expiry.cancel()
        return words

"""Unit tests for native Rust/ONNX wake-word daemon integration (#77)."""

from __future__ import annotations

import base64
import io
import json
import struct
from collections.abc import Iterable, Mapping
from pathlib import Path
from unittest import mock

from eva.adapters.local_tokenizer import native_text
from eva.operations.appliance_fastpath import LocalDutchWakeWordDaemon
from tools import check_live_eva_reality


class _FakeRustWorkerProc:
    def __init__(self, responses: Iterable[Mapping[str, object]]) -> None:
        self._responses = list(responses)
        self.stdin = io.StringIO()
        self.stdout = self
        self.pid = 424242

    def poll(self) -> None:
        return None

    def readline(self) -> str:
        if not self._responses:
            return ""
        return json.dumps(self._responses.pop(0)) + "\n"

    def terminate(self) -> None:
        pass

    def wait(self, timeout: float | None = None) -> int:
        return 0


def test_stdlib_peak_gate_rejects_silence_and_passes_speech() -> None:
    silent_pcm = b"\x00\x00" * 3200
    has_speech, out = LocalDutchWakeWordDaemon._silero_vad_trim_pcm16(silent_pcm)
    assert has_speech is False
    assert out == b""

    quiet_pcm = struct.pack("<3200h", *([200, -200] * 1600))
    has_speech, out = LocalDutchWakeWordDaemon._silero_vad_trim_pcm16(quiet_pcm)
    assert has_speech is False
    assert out == b""

    loud_pcm = struct.pack("<3200h", *([4000, -4000] * 1600))
    has_speech, out = LocalDutchWakeWordDaemon._silero_vad_trim_pcm16(loud_pcm)
    assert has_speech is True
    assert out == loud_pcm


def test_check_pcm16_b64_handles_rust_wake_worker_protocol(tmp_path: Path) -> None:
    daemon = LocalDutchWakeWordDaemon(tmp_path, auto_warm=False)
    fake_proc = _FakeRustWorkerProc(
        [
            {
                "ok": True,
                "detected": True,
                "engine": "rust-sherpa-kws-3.3m",
                "vad": True,
                "wake_phrase": "hey eva",
                "keyword_id": "hey_eva",
                "sleep_requested": False,
                "latency_ms": 22,
            }
        ]
    )
    daemon._proc = fake_proc  # type: ignore[assignment]
    daemon._proc_is_rust = True
    daemon._engine_name = "rust-sherpa-kws-3.3m"

    loud_pcm = struct.pack("<3200h", *([4500, -4500] * 1600))
    b64 = base64.b64encode(loud_pcm).decode("ascii")
    res = daemon.check_pcm16_b64(b64)
    assert res["ok"] is True
    assert res["detected"] is True
    assert res["engine"] == "rust-sherpa-kws-3.3m"
    assert res["wake_phrase"] == "hey eva"
    assert res["sleep_requested"] is False


def test_reality_check_counts_rust_wake_worker_resources() -> None:
    ps_output = (
        "  PID %CPU   RSS ARGS\n"
        "  101  1.5 51200 /usr/local/bin/eva-edge-rs wake-worker --model-dir /var/lib/eva2-local/wakeword/sherpa/kws\n"
        "  102  0.2  2300 /usr/local/bin/eva-edge-rs owner-proxy\n"
    )
    with (
        mock.patch.object(check_live_eva_reality, "_run", side_effect=[(0, ps_output, ""), (0, "", ""), (0, "", "")]),
    ):
        res = check_live_eva_reality.check_resources_idle_budget(max_total_rss_mb=2600)
    assert res["ok"] is True
    assert res["metrics"]["wake_rss_mb"] == 50.0
    assert res["metrics"]["wake_cpu_pct"] == 1.5


def test_one_breath_preserves_first_word_and_rejects_context_echo(tmp_path: Path) -> None:
    daemon = LocalDutchWakeWordDaemon(tmp_path, auto_warm=False)
    speech = struct.pack("<32000h", *([4500, -4500] * 16000))
    clip = base64.b64encode(speech).decode()
    hit = {"ok": True, "detected": True, "keyword_end_ms": 1200, "audio_duration_ms": 2000}
    daemon._proc = _FakeRustWorkerProc([hit, hit, hit, hit])  # type: ignore[assignment]
    daemon._proc_is_rust = True
    worker = _FakeRustWorkerProc([
        {"ok": True, "full_text": "Hé Eva, zet de lamp aan."},
        {"ok": True, "full_text": "Hey Eva!"},
        {"ok": True, "full_text": "Doe het niet."},
        {"ok": True, "full_text": "Hé Eva, luister naar mijn vraag of opdracht. Doe het niet."},
        {"ok": True, "full_text": "Luister naar mijn vraag of opdracht,"},
        {"ok": True, "full_text": "Gesprek van eerder. Hé Eva, verkeerde opdracht."},
        {"ok": True, "full_text": "Doe het niet."},
    ])
    daemon._stt_proc = worker  # type: ignore[assignment]
    try:
        assert daemon.check_pcm16_b64(clip)["remainder_nl"] == "zet de lamp aan."
        assert daemon.check_pcm16_b64(clip)["remainder_nl"] == "Doe het niet."
        assert daemon.check_pcm16_b64(clip)["remainder_nl"] == ""
        assert daemon.check_pcm16_b64(clip)["remainder_nl"] == "Doe het niet."
        requests = [json.loads(line) for line in worker.stdin.getvalue().splitlines()]
        assert len(requests) == 7
        assert requests[0]["pcm_b64"] == clip and "initial_prompt" in requests[0]
        assert "initial_prompt" not in requests[-1]
        assert base64.b64decode(requests[-1]["pcm_b64"]) == speech[1080 * 32:]
    finally:
        daemon.close()


def test_native_miss_requires_independent_dutch_wake_at_start(tmp_path: Path) -> None:
    daemon = LocalDutchWakeWordDaemon(tmp_path, auto_warm=False)
    speech = struct.pack("<24000h", *([4500, -4500] * 12000))
    clip = base64.b64encode(speech).decode()
    miss = {"ok": True, "detected": False, "vad": True, "engine": "rust-sherpa-kws-3.3m"}
    cases = ["Hé Eva, hoe laat is het?", "Hey Eva!", "Hey Emma", "Hé even wachten",
             "Ik heet Eva", "Zei je hé Eva?", "Hé Eva, slaap lekker Eva."]
    daemon._proc = _FakeRustWorkerProc(  # type: ignore[assignment]
        [miss] * len(cases) + [dict(miss, vad=False), dict(miss, sleep_requested=True), miss])
    daemon._proc_is_rust = True
    worker = _FakeRustWorkerProc([{"ok": True, "full_text": text} for text in cases])
    daemon._stt_proc = worker  # type: ignore[assignment]
    try:
        replies = [daemon.check_pcm16_b64(clip) for _ in cases]
        assert [x["detected"] for x in replies] == [True, True, False, False, False, False, False]
        assert replies[0]["remainder_nl"] == "hoe laat is het?"
        assert replies[1]["remainder_nl"] == ""
        assert daemon.check_pcm16_b64(clip)["detected"] is False
        assert daemon.check_pcm16_b64(clip)["sleep_requested"] is True
        assert daemon.check_pcm16_b64(clip, language="en")["detected"] is False
        requests = [json.loads(line) for line in worker.stdin.getvalue().splitlines()]
        assert len(requests) == len(cases)
        assert not any(req["initial_prompt"].strip() for req in requests)
    finally:
        daemon.close()


def test_dutch_opening_needs_corroboration_for_soundalikes() -> None:
    _dutch_opening, _wake_prompt_echo = native_text().dutch_opening, native_text().wake_prompt_echo

    assert _dutch_opening("Hey Ewa, hoe is het ermee?", False)[:2] == (True, "hoe is het ermee?")
    assert _dutch_opening("Hee Efer!", True)[:2] == (True, "")
    assert not _dutch_opening("Hee Efer!", False)[0]
    assert _dutch_opening("Heeva, doe het niet", True)[:2] == (True, "doe het niet")
    for negative in ["", "Hey even wachten", "Hey Emma", "Ik heet Eva", "Hé Efi", "Hé Eva, stop Eva"]:
        assert not _dutch_opening(negative, True)[0]
    assert _wake_prompt_echo("Zet de opties op een rij. Ik wil ermee verder.")
    assert not _wake_prompt_echo("Hoe is het ermee?")


def test_warm_dutch_model_checks_rust_hits_and_misses_without_name_hint(tmp_path: Path, monkeypatch) -> None:
    daemon = LocalDutchWakeWordDaemon(tmp_path)
    clip = base64.b64encode(struct.pack("<24000h", *([4600, -4600] * 12000))).decode()
    hit = {"ok": True, "detected": True, "vad": True, "remainder_nl": "ongecontroleerd"}
    cases = ["Hei Eva, hoe laat is het?", "Zei je hé Eva?", "Hé, even wachten.", "Ik heet Eva.",
             "Hey Emma", "Hoe laat is het?", "", "Hé Eva, stop Eva", "Hey Eva, doe het niet."]
    replies_raw: list[dict[str, object]] = [{**hit, "detected": i > 0} for i in range(len(cases))]
    monkeypatch.setattr(daemon, "_proc", _FakeRustWorkerProc(replies_raw))
    daemon._proc_is_rust = True
    worker = _FakeRustWorkerProc([{"ok": True, "full_text": text} for text in cases])
    monkeypatch.setattr(daemon, "_stt_proc", worker)
    daemon._stt_engine = "faster-whisper-cuda"
    try:
        replies = [daemon.check_pcm16_b64(clip) for _ in cases]
        assert [x["detected"] for x in replies] == [True] + [False] * 7 + [True]
        assert replies[0]["remainder_nl"] == "hoe laat is het?"
        assert replies[-1]["remainder_nl"] == "doe het niet."
        assert all(not x["remainder_nl"] for x in replies[1:-1])
        assert all(not json.loads(x)["initial_prompt"].strip() for x in worker.stdin.getvalue().splitlines())
    finally:
        daemon.close()


def test_gpu_model_is_opt_in_and_must_pass_inference_probe(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import sys

    from eva.operations.appliance_fastpath import _VOSK_WORKER_SCRIPT

    calls = []

    def load(model, **kwargs):
        calls.append((model, kwargs))
        def decode(*args, **kw):
            raise RuntimeError("no compatible GPU library")
        return SimpleNamespace(transcribe=decode)

    (tmp_path / "model.bin").touch()
    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=load))
    monkeypatch.setitem(sys.modules, "numpy", SimpleNamespace(zeros=lambda *a, **k: [], float32=float))
    monkeypatch.setattr(sys, "argv", ["worker", "", str(tmp_path)])
    setup = _VOSK_WORKER_SCRIPT.split("# Optional Dutch pronunciation check")[0]
    for enable in (False, True):
        calls.clear()
        if enable:
            monkeypatch.setenv("EVA_WALL_WHISPER_MODEL", str(tmp_path))
        else:
            monkeypatch.delenv("EVA_WALL_WHISPER_MODEL", raising=False)
        scope = {}
        exec(setup, scope)
        assert [kw["device"] for _, kw in calls] == (["cuda", "cpu"] if enable else ["cpu"])
        assert scope["engine_name"] == "faster-whisper-base"
        if enable:
            assert calls[0][1]["local_files_only"] is True


def test_direct_rust_prefix_never_submits_partial_words_or_near_names(tmp_path, monkeypatch):
    daemon = LocalDutchWakeWordDaemon(tmp_path)
    clip = base64.b64encode(struct.pack("<24000h", *([4600, -4600] * 12000))).decode()
    hit = {"ok": True, "detected": True, "vad": True, "remainder_nl": "mei"}
    monkeypatch.setattr(daemon, "_proc", _FakeRustWorkerProc([
        dict(hit, keyword_id="hey_eva"), dict(hit, keyword_id="hey_ever")]))
    daemon._proc_is_rust = True
    worker = _FakeRustWorkerProc([{"ok": True, "full_text": "Hey even wachten"}])
    monkeypatch.setattr(daemon, "_stt_proc", worker)
    daemon._stt_engine = "faster-whisper-cuda"
    try:
        result = daemon.check_pcm16_b64(clip, prefix=True)
        assert result["detected"] and result["engine"] == "rust-prefix"
        assert result["remainder_nl"] == "" and not worker.stdin.getvalue()
        assert daemon.check_pcm16_b64(clip, prefix=True)["detected"] is False
    finally:
        daemon.close()


def test_wake_handles_clipped_dutch_greeting_without_guessing_an_action(tmp_path, monkeypatch):
    daemon = LocalDutchWakeWordDaemon(tmp_path)
    clip = base64.b64encode(struct.pack("<24000h", *([4600, -4600] * 12000))).decode()
    hit = {"ok": True, "detected": True, "vad": True, "keyword_id": "hey_ava"}
    texts = ["Hij Eva, hoe laat is het?", "… Eva, hoe is het?", "hoe laat is het?",
             "Zei je hey Eva?", "Ik heet Eva", "Hey even wachten", "Hey Emma", "Stop Eva"]
    monkeypatch.setattr(daemon, "_proc", _FakeRustWorkerProc([hit]*len(texts)))
    daemon._proc_is_rust = True
    worker = _FakeRustWorkerProc([{"ok": True, "full_text": t, "acoustic_pair": True} for t in texts])
    monkeypatch.setattr(daemon, "_stt_proc", worker)
    daemon._stt_engine = "faster-whisper-cuda"
    try:
        replies = [daemon.check_pcm16_b64(clip) for _ in texts]
        assert [x["detected"] for x in replies] == [True]*3 + [False]*5
        assert replies[0]["remainder_nl"] == "hoe laat is het?"
        assert replies[1]["remainder_nl"] == "hoe is het?"
        assert replies[2]["buffer_opening"] and not replies[2]["remainder_nl"]
    finally:
        daemon.close()


def test_quiet_display_needs_an_independent_name_check(tmp_path, monkeypatch):
    daemon = LocalDutchWakeWordDaemon(tmp_path)
    clip = base64.b64encode(struct.pack("<24000h", *([580, -580] * 12000))).decode()
    miss = {"ok": True, "detected": False, "vad": True}
    monkeypatch.setattr(daemon, "_proc", _FakeRustWorkerProc([
        miss, miss, dict(miss, detected=True, keyword_id="hey_eva")
    ]))
    daemon._proc_is_rust = True
    worker = _FakeRustWorkerProc([
        {"ok": True, "full_text": "Hey Eva", "quiet_wake": True, "acoustic_pair": pair}
        for pair in (False, True, False)
    ])
    monkeypatch.setattr(daemon, "_stt_proc", worker)
    daemon._stt_engine = "faster-whisper-cuda"
    try:
        assert daemon.check_pcm16_b64(clip)["detected"] is False
        assert daemon.check_pcm16_b64(clip)["detected"] is True
        assert daemon.check_pcm16_b64(clip)["detected"] is True  # Literal Rust keyword survives reset.
    finally:
        daemon.close()


def test_retry_checks_only_a_quiet_lead_and_never_uses_guessed_words(tmp_path, monkeypatch):
    _dutch_opening, _wake_retry_audio = native_text().dutch_opening, native_text().wake_retry_audio

    daemon = LocalDutchWakeWordDaemon(tmp_path)
    pcm = bytes(12800) + struct.pack("<16000h", *([4600, -4600] * 8000))
    assert not _wake_retry_audio(pcm, "Hey Emma", "name-miss", True)
    assert not _wake_retry_audio(pcm, "Hé even wachten", "name-miss", True)
    assert not _wake_retry_audio(pcm, "Ze zei hé Eva", "greeting-miss", True)
    assert not _wake_retry_audio(pcm[12800:], "Hier Eva", "greeting-miss", True)
    assert not _dutch_opening("Hé Ever, is dat klaar?", True)[0]
    miss = {"ok": True, "detected": False, "vad": True}
    monkeypatch.setattr(daemon, "_proc", _FakeRustWorkerProc([miss]*3))
    daemon._proc_is_rust = True
    worker = _FakeRustWorkerProc([
        {"ok": True, "full_text": "Hier Eva", "acoustic_pair": True},
        {"ok": True, "full_text": "Hé Eva, lamp aan"},
        {"ok": True, "full_text": "Hé, e..."},
        {"ok": True, "full_text": "Hé Eva, lamp aan"},
        {"ok": True, "full_text": "Hé, e..."},
        {"ok": True, "full_text": "Hé Eva", "acoustic_pair": True},
    ])
    monkeypatch.setattr(daemon, "_stt_proc", worker)
    daemon._stt_engine = "faster-whisper-cuda"
    try:
        replies = [daemon.check_pcm16_b64(base64.b64encode(pcm).decode()) for _ in range(3)]
        assert [x["detected"] for x in replies] == [True, False, True]
        assert all(not x["remainder_nl"] for x in replies)
        assert replies[0]["buffer_opening"] and replies[2]["buffer_opening"]
    finally:
        daemon.close()


def test_regional_greeting_and_clipped_start_still_require_independent_verification():
    _dutch_opening, _wake_retry_audio = native_text().dutch_opening, native_text().wake_retry_audio

    pcm = bytes(12800) + struct.pack("<16000h", *([4600, -4600] * 8000))
    assert _dutch_opening("Hej Eva!", True)[0]
    assert not _dutch_opening("Hej Eva!", False)[0]
    assert not _dutch_opening("Hej Emma!", True)[0]
    assert _wake_retry_audio(pcm, "Eva", "greeting-miss", False)
    for quote in ("Eva zei hé Eva", "Eva heet Emma", "Eva geef even", "Wie Eva zei"):
        assert not _wake_retry_audio(pcm, quote, "greeting-miss", False)

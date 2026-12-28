"""Parity of the loaded DSP with synthetic little-endian PCM. No mic or model."""
import asyncio
import random
import shutil
import struct
import subprocess
import sys
import venv
from pathlib import Path
from types import SimpleNamespace

from eva.operations import native_rust_bridge as bridge
from eva.operations.appliance_fastpath import _VOSK_WORKER_SCRIPT, LocalDutchWakeWordDaemon
from eva.voice_service import display_reader, pcm


def samples(values):
    return struct.pack(f"<{len(values)}h", *values)


def test_peak_boundaries_and_partial_frames(monkeypatch):
    gate = LocalDutchWakeWordDaemon._silero_vad_trim_pcm16
    for installed in (bridge.get_native_rust_lib(), None):
        monkeypatch.setattr(bridge, "get_native_rust_lib", lambda: installed)
        for value in (0, 14, -15, 40, -80, 90, 319, -320, 32767, -32768):
            clip = samples([value]) + bytes(3198) + b"\xff"
            assert pcm.peak_s16le(clip) == bridge.peak_s16le(clip) == abs(value)
            assert gate(clip) == ((True, clip) if abs(value) >= 320 else (False, b""))
            assert gate(clip[:3199]) == (False, clip[:3199])


def test_native_worker_preserves_scalar_pcm_and_original_peak(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["worker"])
    scope = {}
    exec(_VOSK_WORKER_SCRIPT.split("whisper_model = None", 1)[0], scope)
    normalize = scope["_normalize_far_field_pcm16"]
    rng = random.Random(1703)
    for peak in (1, 319, 320, 899, 900, 3499, 3500, 3501, 12001, 17999, 18000, 32767):
        clip = samples([peak, -peak] + [rng.randint(-peak, peak) for _ in range(4096)])
        for raw in (clip, clip + b"\xff"):
            gain = min(6.0, 21000 / peak)
            expected = raw
            if 320 <= peak < 18000:
                expected = samples([int(x[0] * gain) for x in struct.iter_unpack("<h", clip)])
            assert normalize(raw) == (expected, peak)
    assert normalize(bytes(640_002)) == (bytes(640_002), 0)


def test_native_cadence_preserves_original_tail_and_soft_speech():
    values = [0]*9 + [1, -1] + [0]*11 + [-32768, 32767] + [0]*7
    for step in (1, 3, 10, len(values)):
        result = bytearray()
        state = (0, 0, 0, 0)
        for i in range(0, len(values), step):
            converted = pcm.native_cadence(samples(values[i:i+step]), 4, state)
            assert converted is not None
            chunk, state = converted
            result.extend(chunk)
        assert state == (1, 7, 3, 7)
        assert result + bytes(state[2]*2) == samples(values[:15] + values[22:])
    assert pcm.native_cadence(b"x", 4, state) is None
    assert pcm.native_cadence(b"xx", 4, (1, 0, 1, 0)) is None


def test_reader_does_not_count_padding_or_rescan_to_find_bounds(monkeypatch):
    async def render():
        ended = asyncio.Event()
        frames = []
        values = iter([14]*8 + [-15] + [0]*22 + [15] + [0]*16)

        async def recv():
            if len(frames) == 30:
                ended.set()
            return SimpleNamespace(planes=[samples([next(values)]*480 + [32000])], samples=480)

        av = SimpleNamespace(AudioResampler=lambda **_: SimpleNamespace(resample=lambda v: [v]))
        monkeypatch.setattr(display_reader, "import_module", lambda _: av)
        bounds = await display_reader.receive(SimpleNamespace(recv=recv), frames, ended)
        assert bounds == (8, 31)
        assert len(frames) == 48
        assert frames[8] == samples([-15]*480)

    asyncio.run(render())


def test_isolated_display_reader_can_check_pcm_with_no_package_path(tmp_path):
    venv.EnvBuilder(with_pip=False).create(tmp_path)
    reader = tmp_path / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    site = subprocess.check_output(
        [reader, "-IB", "-c", "import sysconfig; print(sysconfig.get_path('platlib'))"], text=True
    ).strip()
    library = pcm._native().__file__
    assert library
    shutil.copy2(Path(library), site)
    subprocess.run(
        [reader, "-IB", "-c",
         "import runpy, sys; native = runpy.run_path(sys.argv[1])['_native'](); "
         "assert native.pcm_peak(bytes((0, 128))) == 32768; "
         "assert native.DisplaySpeechWindow().observe(bytes((0, 128)), False) == (0, 0, False, True); "
         "assert native.PcmPacketizer(1).push(b'xy') == [b'xy']", display_reader.__file__],
        check=True, cwd=tmp_path, env={"LANG": "C.UTF-8"},
    )


def test_packetizer_preserves_order_at_variable_boundaries_and_partial_eof():
    rng = random.Random(561)
    original = rng.randbytes(48902)
    for count in (960, 1920):
        codec = pcm._native().PcmPacketizer(count)
        packets = []
        start = 0
        while start < len(original):
            end = start + rng.randrange(1, count * 3) * 2
            packets.extend(codec.push(original[start:end]))
            start = end
        assert all(len(packet) == count * 2 for packet in packets)
        # Native capture stops on a whole frame. The display also sends EOF.
        assert b"".join(packets) == original[:len(original) // (count * 2) * count * 2]
        assert b"".join(packets + codec.finish()) == original
        assert codec.finish() == []
        assert codec.push(original[:count * 2]) == [original[:count * 2]]


def test_reader_gate_requires_audio_and_a_verified_quiet_tail():
    gate = pcm._native().DisplaySpeechWindow()
    assert gate.observe(bytes(16000), True) == (None, None, False, False)
    assert gate.observe(samples([14]), True) == (None, None, False, True)
    assert gate.observe(samples([-15]), False) == (2, 2, False, True)
    assert gate.observe(bytes(16000), False) == (2, 2, False, False)
    assert gate.observe(bytes(15358), True) == (2, 2, False, False)
    assert gate.observe(samples([-32768]), True) == (2, 5, False, True)
    assert gate.observe(bytes(15358), True) == (2, 5, False, False)
    assert gate.observe(samples([14]), True) == (2, 5, True, True)


def test_service_markup_has_distinct_url_emoji_and_spacing_policy():
    native = pcm._native()
    text = "## **Goed** 🐬 ( https://example.com ) !\n# Bronnen\nOverzicht"
    assert native.clean_text_for_tts(text) == "Goed 🐬!"
    assert native.clean_text_for_tts("https://example.com") == "https://example.com"
    assert native.clean_text_for_tts("Een * twee * en *drie* .") == "Een * twee * en drie."
    assert native.clean_text_for_tts("A ## SourcesExtra") == "A ## SourcesExtra"
    assert native.spoken_text(text) == "Goed 🐬 ( https://example.com ) ! Bronnen Overzicht"
    assert native.clean_spoken_dutch(text, 500) == "Goed ( ) ! Bronnen Overzicht"

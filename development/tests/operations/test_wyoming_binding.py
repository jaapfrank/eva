"""An utterance on the shared Wyoming bridge cannot inherit an old speaker."""
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from unittest.mock import Mock

import pytest

from eva.operations.appliance_setup import ApplianceSetupService

KNOWN = {"status": "household_voice_candidate", "member_id": "owner-test", "display_name": "Test"}
UNKNOWN = {"status": "unknown_voice"}
TEXT = "Zet de verwarming op twintig"


@pytest.fixture
def appliance():
    service = object.__new__(ApplianceSetupService)
    service._lock = Lock()
    return service


@pytest.mark.parametrize("match", [None, {}, {"status": "no_speech"}, {"status": "unconfigured"},
                                    dict(KNOWN, matched=False), UNKNOWN])
def test_unconfirmed_repetition_never_reuses_an_unconsumed_name(appliance, match):
    appliance.record_wyoming_speaker_binding(TEXT, KNOWN)
    appliance.record_wyoming_speaker_binding(TEXT.upper() + "!", match)
    assert appliance._consume_wyoming_speaker_binding(TEXT) == UNKNOWN
    assert appliance._consume_wyoming_speaker_binding(TEXT) == UNKNOWN
    assert appliance._consume_wyoming_speaker_binding(TEXT) is None
    appliance.record_wyoming_speaker_binding(TEXT, KNOWN)
    assert appliance._consume_wyoming_speaker_binding(TEXT) == KNOWN


def test_repeated_text_from_distinct_speakers_cannot_be_disambiguated_by_transcript(appliance):
    other = dict(KNOWN, member_id="test2", display_name="Test 2")
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda m: appliance.record_wyoming_speaker_binding(TEXT, m), [KNOWN, other]))
    assert [appliance._consume_wyoming_speaker_binding(TEXT) for _ in range(2)] == [UNKNOWN, UNKNOWN]
    assert appliance._consume_wyoming_speaker_binding(TEXT) is None


def test_long_audio_retains_the_full_transcript_without_a_stale_identity(appliance, monkeypatch):
    # The 10 s biometric limit is shorter than the 45 s transport limit.
    pcm = bytes(11 * 32000)
    transcript = Mock(return_value=TEXT)
    monkeypatch.setattr(appliance, "_transcribe_openai_wav", transcript)
    appliance.record_wyoming_speaker_binding(TEXT, KNOWN)
    result = appliance.transcribe_voice_pe_pcm16(pcm)
    transcript.assert_called_once_with(pcm, language="nl")
    assert result["text"] == TEXT
    assert appliance._consume_wyoming_speaker_binding(TEXT) == UNKNOWN
    assert appliance._consume_wyoming_speaker_binding(TEXT) == UNKNOWN
    assert appliance._consume_wyoming_speaker_binding(TEXT) is None


def test_expired_input_never_blocks_a_new_recognition(appliance, monkeypatch):
    from eva.operations import appliance_setup

    now = [1.]
    monkeypatch.setattr(appliance_setup, "time", Mock(monotonic=lambda: now[0]))
    appliance.record_wyoming_speaker_binding(TEXT, KNOWN)
    now[0] = 11.
    appliance.record_wyoming_speaker_binding(TEXT, KNOWN)
    assert appliance._consume_wyoming_speaker_binding(TEXT) == KNOWN
    assert appliance._consume_wyoming_speaker_binding(TEXT) is None

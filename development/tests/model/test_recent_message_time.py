import pytest
from eva.application.conversation import RecentConversationMessage
from eva.adapters.model.pydantic_conversation import _recent_message_line

@pytest.mark.parametrize('status',[None,'completed','unconfirmed','interrupted'])
def test_recent_message_keeps_original_time_and_playback_evidence(status):
    message=RecentConversationMessage('Eva','Ik heb de inventaris bekeken.',
        '2026-10-15T23:30:00Z',playback_status=status,source_turn_sha256='a'*64)
    line=_recent_message_line(message,2)
    assert '[berichttijd UTC: 2026-10-15T23:30:00Z]' in line
    assert '[beurt 2]' in line and message.text in line
    if status is not None:
        assert 'gegenereerd antwoord' in line
        assert 'afspelen' in line


def test_compact_timeline_keeps_each_turn_time_and_delivery_status():
    from eva.adapters.local_tokenizer import native_text
    from eva.application.conversation import RecentConversationMessage

    rows = tuple(RecentConversationMessage(
        "Eva", f"Antwoord {index}", "2026-10-15T23:30:00Z",
        playback_status=status, source_turn_sha256=str(index) * 64,
    ) for index, status in enumerate(("completed", "interrupted", "unconfirmed"), 1))
    native = native_text()
    full = native.prompt_recent(rows)
    compact = native.prompt_recent(rows, True)
    assert compact.count("Berichttijd UTC") == 1
    assert compact.count("2026-10-15T23:30:00Z") == 3
    assert "onbekend wat iemand hoorde" in compact
    for i, status in enumerate(("voltooid", "onderbroken", "niet bevestigd"), 1):
        assert f"[beurt {i}] [2026-10-15T23:30:00Z] [afspelen {status}]: Antwoord {i}" in compact
    assert len(compact) < len(full)

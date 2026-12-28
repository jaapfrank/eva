"""Speech streaming across punctuation, Markdown and Unicode boundaries."""
import pytest

from eva.application.holostage import SentenceBoundaryChunker, _strip_markdown_for_speech


def test_speech_preserves_order_and_changes_threshold_only_after_speaking():
    stream = SentenceBoundaryChunker()
    assert type(stream._native).__module__ == "eva_text_rs"
    assert stream.feed("Eén twee drie vier vijf zes,") == []
    assert stream.feed(" \n**zeven** acht negen tien, ") == ["Eén twee drie vier vijf zes,"]
    assert stream.feed("elf twaalf dertien veertien. ") == ["zeven acht negen tien, elf twaalf dertien veertien."]
    assert stream.feed("In de wacht.") == []
    assert stream.flush() == ["In de wacht."]
    assert stream.flush() == []


def test_strong_boundary_precedes_soft_pause_and_does_not_consume_the_next_answer():
    stream = SentenceBoundaryChunker()
    assert stream.feed("Hier is het nieuwe bericht dan, lees het nu. \x1e\nVolgende") == [
        "Hier is het nieuwe bericht dan, lees het nu."
    ]
    assert stream.flush() == ["Volgende"]


@pytest.mark.parametrize("ch", ["a", "🌿", "漢", "ü"])
def test_cut_uses_characters_instead_of_utf8_bytes(ch):
    stream = SentenceBoundaryChunker()
    assert stream.feed(ch * 239) == []
    assert stream.feed(ch) == [ch * 180]
    assert stream.flush() == [ch * 60]
    assert stream.feed(ch * 100 + " " + ch * 79) == [ch * 100]
    assert stream.flush() == [ch * 79]


def test_markup_cleaning_does_not_speak_code_blocks_or_link_targets():
    sample = "## **Goedemorgen**\n[open](https://example.invalid) \x60melk\x60 *toevoegen* \x60\x60\x60\nverborgen\n\x60\x60\x60"
    assert _strip_markdown_for_speech(sample) == "Goedemorgen open melk toevoegen"
    stream = SentenceBoundaryChunker()
    for ch in sample:
        assert stream.feed(ch) == []
    assert stream.flush() == ["Goedemorgen open melk toevoegen"]

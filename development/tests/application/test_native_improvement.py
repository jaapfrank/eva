"""Cross-route properties for source paging, quality ranking and retained replay."""
from hashlib import sha256

import pytest

from eva.application.component_development import compare_development_evaluations
from eva.application.component_improvements import (
    draft_component_content,
    installed_source_page,
    read_component_content,
)
from tests.application.test_component_development import entry


@pytest.mark.parametrize("separator", "\n \r\n \r \v \f \x1c \x1d \x1e \x85 \u2028 \u2029".split(" "))
def test_reader_and_history_share_exact_unicode_boundaries(separator):
    text = ("é" + separator) * 160 + "tail"
    raw = text.encode("utf-8")
    page = read_component_content("a.py", raw)
    assert page["total_lines"] == 161 and page["next_line"] == 161
    assert page["content"] == text[:-4]
    assert page["source_sha256"] == sha256(raw).hexdigest()
    output = dict(status="verified", scope="source_read", component_step=0, operation_result=page)
    assert installed_source_page({"path": "a.py"}, output)
    assert not installed_source_page({"path": "a.py", "start_line": True}, output)
    assert read_component_content("a.py", raw, start_line=161)["content"] == "tail"


def test_utf8_budget_is_measured_in_bytes_and_does_not_skip_the_next_line():
    line = "é" * 7999 + "\r\n"
    raw = (line + "ok").encode()
    page = read_component_content("a.py", raw)
    assert page["content"] == line
    assert read_component_content("a.py", raw, start_line=page["next_line"])["content"] == "ok"
    with pytest.raises(ValueError, match="one source line"):
        read_component_content("a.py", ("é" * 8001).encode())
    with pytest.raises(UnicodeDecodeError):
        read_component_content("a.py", b"\xff")


def test_parent_lineage_uses_installed_diff_without_mutating_previous_draft():
    raw = b"v = 1"
    args = dict(path="a.py", source_sha256=sha256(raw).hexdigest(), old_text="1",
                new_text="2", problem="test", expected_gain="test", verification_plan="test")
    first = draft_component_content(args, raw)
    second = draft_component_content(dict(args, old_text="2", new_text="3",
        source_sha256=first["candidate_sha256"]), raw, parent=first)
    assert "candidate_lineage" not in first
    assert second["candidate_lineage"]["ancestor_candidate_sha256s"] == [first["candidate_sha256"]]
    assert "-v = 1\n" in second["patch"] and "+v = 3\n" in second["patch"]
    assert second["patch"].count(r"\ No newline at end of file") == 2


def test_score_keeps_integer_precision_and_first_equal_winner():
    n = 2 ** 60
    result = compare_development_evaluations([entry(2, hits=n), entry(4, hits=n+1), entry(6, hits=n+1)])
    assert result["selected_draft_step"] == 3
    assert result["candidates"][1]["rank"] == [n + 1, -100]

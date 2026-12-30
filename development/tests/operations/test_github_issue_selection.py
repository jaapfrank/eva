"""Exercise the actual bridge with in-memory transports and synthetic titles."""

import sys

import pytest

from eva.operations import github_issue_bridge as github


def test_issue_search_and_comment_share_one_repository_and_credential(tmp_path):
    lookups, calls = [], []

    def http(method, url, headers, payload):
        calls.append((method, url))
        if method == "GET":
            return 200, [
                {"number": 45, "title": "Timing fout", "pull_request": {}},
                {"number": 46, "title": "Fout oorzaak", "labels": None},
                {"number": 47, "title": "Timing fout"},
                {"number": 48, "title": "Timing fout"},
            ]
        assert url.endswith("/issues/47/comments")
        assert "10.0.0.9" not in payload["body"]
        return 201, {}

    bridge = github.GitHubIssueBridge(
        runtime_root=tmp_path, http_json=http,
        vault_token_loader=lambda: lookups.append(True) or "local-test",
    )
    result = bridge.report_or_update_issue(repo="owner/demo", title="Eva timing fout", body="10.0.0.9")
    assert result["issue_number"] == 47 and result["action"] == "commented_existing"
    assert len(lookups) == 1
    assert [method for method, _ in calls] == ["GET", "POST"]


def test_standalone_creation_also_redacts_extra_labels(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "eva_text_rs", None)
    posts = []

    def http(method, url, headers, payload):
        if method == "GET":
            return 200, [{"number": 1, "title": "Ander onderwerp"}]
        posts.append(payload)
        return 201, {"number": 2}

    bridge = github.GitHubIssueBridge(
        runtime_root=tmp_path, http_json=http, vault_token_loader=lambda: "local-test",
        extra_redactions_loader=lambda: ("Taylor",),
    )
    result = bridge.report_or_update_issue(
        repo="owner/demo", title="Bug Taylor", body="Taylor", extra_labels=["Taylor", "10.1.1.1", "UI"],
    )
    assert result["action"] == "created"
    assert "Taylor" not in str(posts) and "10.1.1.1" not in str(posts)
    assert "UI" in posts[0]["labels"]


@pytest.mark.parametrize(("title", "others", "threshold", "expected"), [
    ("Eva bug", ["Eva bug"], 0.0, None),
    ("test", ["unrelated"], 0.0, None),
    ("Licht keuken", ["licht", "keuken"], 0.5, 0),
    ("Licht keuken", ["licht", "keuken"], 0.501, None),
    ("WÈG foto foto", ["WÈG foto", "foto"], 1.0, 0),
    ("Koppeling 123", ["koppeling", "123", "123 koppeling"], 0.5, 2),
    ("abc", [], 0.1, None),
])
def test_same_match_on_standalone_and_runtime(monkeypatch, title, others, threshold, expected):
    assert github._issue_match(title, others, threshold) == expected
    monkeypatch.setitem(sys.modules, "eva_text_rs", None)
    assert github._issue_match(title, others, threshold) == expected

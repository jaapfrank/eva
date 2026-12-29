"""Checks for one owner-requested edit and eligibility to use prior local consent."""
from __future__ import annotations

if __package__:
    from eva.adapters.local_tokenizer import native_text as _native


def risky_target(value: str) -> bool:
    return _native().site_risky_target(value)


def mentions_url(text, url) -> bool:
    return _native().site_mentions_url(text, url)


def requests_revocation(text, url) -> bool:
    return _native().site_revocation(text, url)


def direct_edit(text: str, url: str, action: dict) -> bool:
    """Only reuse consent for a fresh affirmative edit in this private message."""
    return _native().site_action(url, action, text, True)


def validate_action(url: str, action: dict, text: str | None = None) -> dict:
    """Ground every change in the owner's words before the browser checks the destination."""
    _native().site_action(url, action, text, False)
    return action

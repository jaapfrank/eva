"""Limit private draft decisions to the work the current grant actually permits."""
from __future__ import annotations

from eva.adapters.local_tokenizer import native_text
from typing import Any


def prepare_draft_review(body: dict[str, Any], character: str, contact: bool) -> str | None:
    """Narrow a model view only. Original evidence and host checks remain authoritative."""
    return native_text().review_draft(body, character, contact)


def draft_choice_allowed(mode: str | None, args: dict[str, Any], contact: bool) -> bool:
    return native_text().review_choice(mode, args, contact)

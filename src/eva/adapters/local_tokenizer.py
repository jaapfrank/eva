"""Bound the lifetime of each verified local tokenizer between bursts of work."""
from __future__ import annotations

import base64
import ctypes
from functools import wraps
from threading import Lock, Timer
from time import monotonic
from typing import Any, Callable

IDLE_SECONDS = 60.0
_LOAD_LOCK = Lock()


def idle_tokenizer(load: Callable[[], Any]) -> Callable[[], Any]:
    """One timer per loaded vocabulary. Callers retain their own live reference."""
    lock = Lock()
    encoding: Any = None
    deadline = 0.0

    def schedule(delay: float) -> None:
        timer = Timer(delay, release)
        timer.daemon = True
        timer.start()

    def release() -> None:
        nonlocal encoding
        with lock:
            remaining = deadline - monotonic()
            if remaining > 0:
                schedule(remaining)
                return
            encoding = None
        # Return unused allocator pages on glibc. Other platforms can reuse them.
        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except (AttributeError, OSError):
            pass

    @wraps(load)
    def acquire() -> Any:
        nonlocal encoding, deadline
        with lock:
            if encoding is None:
                with _LOAD_LOCK:
                    loaded = load()
                schedule(IDLE_SECONDS)
                encoding = loaded
            deadline = monotonic() + IDLE_SECONDS
            return encoding

    return acquire


# Segmentation and special tokens from tiktoken 0.14.0, tiktoken_ext/openai_public.py.
# Copyright (c) 2022 OpenAI, Shantanu Jain. MIT, see model/tokenizer_data/LICENSE.tiktoken.
# Pin alongside the vocabulary so a cache replacement cannot trigger a second
# read or network fallback in tiktoken's standard constructors.
O200K_PATTERN = (
    "[^\\r\\n\\p{L}\\p{N}]?[\\p{Lu}\\p{Lt}\\p{Lm}\\p{Lo}\\p{M}]*[\\p{Ll}\\p{Lm}\\p{Lo}\\p{M}]+(?i:'s|'t|'re|"
    "'ve|'m|'ll|'d)?|[^\\r\\n\\p{L}\\p{N}]?[\\p{Lu}\\p{Lt}\\p{Lm}\\p{Lo}\\p{M}]+[\\p{Ll}\\p{Lm}\\p{Lo}\\p{M}"
    "]*(?i:'s|'t|'re|'ve|'m|'ll|'d)?|\\p{N}{1,3}| "
    '?[^\\s\\p{L}\\p{N}]+[\\r\\n/]*|\\s*[\\r\\n]+|\\s+(?!\\S)|\\s+'
)
O200K_SPECIAL = {
    "<|endoftext|>": 199999,
    "<|endofprompt|>": 200018
}
CL100K_PATTERN = (
    "'(?i:[sdmt]|ll|ve|re)|[^\\r\\n\\p{L}\\p{N}]?+\\p{L}++|\\p{N}{1,3}+| "
    '?[^\\s\\p{L}\\p{N}]++[\\r\\n]*+|\\s++$|\\s*[\\r\\n]|\\s+(?!\\S)|\\s'
)
CL100K_SPECIAL = {
    "<|endoftext|>": 100257,
    "<|fim_prefix|>": 100258,
    "<|fim_middle|>": 100259,
    "<|fim_suffix|>": 100260,
    "<|endofprompt|>": 100276
}


def from_verified_bytes(data: bytes, *, name: str) -> Any:
    from tiktoken import Encoding

    if name == "o200k_base":
        pattern, special = O200K_PATTERN, O200K_SPECIAL
    elif name == "cl100k_base":
        pattern, special = CL100K_PATTERN, CL100K_SPECIAL
    else:
        raise ValueError("unsupported local tokenizer")
    ranks: dict[bytes, int] = {}
    for line in data.splitlines():
        token, rank = line.split()
        ranks[base64.b64decode(token)] = int(rank)
    return Encoding(name, pat_str=pattern, mergeable_ranks=ranks, special_tokens=special)

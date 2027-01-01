"""Bound the lifetime of each verified local tokenizer between bursts of work."""
from __future__ import annotations

import ctypes
from functools import wraps
from threading import Lock, RLock, Timer
from time import monotonic
from typing import Any, Callable
from weakref import WeakValueDictionary

IDLE_SECONDS = 60.0
_LOAD_LOCK = RLock()


def trim_native_heap() -> None:
    """Return unused allocator pages on glibc. Other platforms can reuse them."""
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (AttributeError, OSError):
        pass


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
        trim_native_heap()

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


class _LocalEncoding:
    """Only the ordinary-text API used by admission and local recall."""

    def __init__(self, backend: Any, name: str, pattern: str, special: dict[str, int]) -> None:
        self.name = name
        self._pat_str = pattern
        self._special_tokens = special
        self._backend = backend

    @property
    def _mergeable_ranks(self) -> dict[bytes, int]:
        # Only diagnostics need the full map. Never retain a Python copy in production.
        return self._backend.export_ranks()

    def encode_ordinary(self, text: str) -> list[int]:
        try:
            return self._backend.encode_ordinary(text)
        except UnicodeEncodeError:
            return self._backend.encode_ordinary(text.encode("utf-16", "surrogatepass").decode("utf-16", "replace"))

    def count_ordinary(self, text: str) -> int:
        try:
            return self._backend.count_ordinary(text)
        except UnicodeEncodeError:
            return len(self.encode_ordinary(text))

    def encode(self, text: str, *, disallowed_special: tuple[()]) -> list[int]:
        if disallowed_special != ():
            raise ValueError("only ordinary text supported")
        return self.encode_ordinary(text)

    def decode_bytes(self, tokens: list[int]) -> bytes:
        return self._backend.decode_bytes(tokens)


def native_recall_text(tokenizer: _LocalEncoding, text: str, limit: int) -> str:
    return tokenizer._backend.bound_recall(text, limit)


def ordinary_length(tokenizer: Any, text: str) -> int:
    if isinstance(tokenizer, _LocalEncoding):
        return tokenizer.count_ordinary(text)
    return len(tokenizer.encode_ordinary(text))


def native_text() -> Any:
    """Load the required extension when a native text operation first runs."""
    from importlib import import_module

    native = import_module("eva_text_rs")
    if getattr(native, "INTERFACE_VERSION", None) != 1:
        raise RuntimeError("unsupported local tokenizer interface")
    return native


# Once the idle timer releases its strong reference, a long-running caller
# may still own the table. Reuse it only after the loader rechecks the file.
_LIVE_ENCODINGS: WeakValueDictionary[tuple[str, str], _LocalEncoding] = WeakValueDictionary()


def from_verified_bytes(data: bytes, *, name: str, verified_sha256: str) -> _LocalEncoding:
    if name == "o200k_base":
        pattern, special, count = O200K_PATTERN, O200K_SPECIAL, 199998
    elif name == "cl100k_base":
        pattern, special, count = CL100K_PATTERN, CL100K_SPECIAL, 100256
    else:
        raise ValueError("unsupported local tokenizer")
    key = name, verified_sha256
    with _LOAD_LOCK:
        encoding = _LIVE_ENCODINGS.get(key)
        if encoding is None:
            encoding = _LocalEncoding(native_text().Vocabulary(data, count, pattern), name, pattern, special)
            _LIVE_ENCODINGS[key] = encoding
        return encoding

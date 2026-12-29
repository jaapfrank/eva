"""Offline UTF-8 pairing codes backed by Eva's native text runtime."""
from urllib.parse import quote

from eva.adapters.local_tokenizer import native_text


def _payload(text: str) -> str:
    if not isinstance(text, str) or not text:
        raise ValueError("QR text must be non-empty")
    return text


def encode_qr_matrix(text: str) -> list[list[bool]]:
    return native_text().qr_matrix(_payload(text))


def render_qr_svg(text: str, *, border: int = 3) -> str:
    return native_text().qr_svg(_payload(text), max(2, min(8, int(border))))


def render_qr_data_uri(text: str, *, border: int = 3) -> str:
    return "data:image/svg+xml;utf8," + quote(render_qr_svg(text, border=border), safe=",:;/=#")


__all__ = ["encode_qr_matrix", "render_qr_data_uri", "render_qr_svg"]

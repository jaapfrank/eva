"""Opt-in printed text on a private photo. No file on disk or upload to a vision service."""
from __future__ import annotations

from io import BytesIO
import re
import subprocess
import unicodedata

from eva.application.telegram_ingress import safe_quotation


MAX_BYTES = 2_000_000
CAPTIONS = {"somtoday", "schoolwerk", "huiswerk", "lees tekst", "lees de tekst"}
RETRY = ("Ik kon de tekst niet goed lezen. Stuur een scherpe uitsnede met alleen de opdracht "
         "en als bijschrift ‘schoolwerk’, of plak de tekst hier.")


def private_print(message):
    """Select an image reference without fetching anything before admission."""
    caption = message.get("caption")
    if (not isinstance(caption, str) or caption.strip().casefold() not in CAPTIONS
            or message.get("text") is not None or not isinstance(message.get("photo"), list)
            or message["chat"].get("type") != "private" or message["from"].get("is_bot") is not False
            or message["chat"]["id"] != message["from"]["id"]
            or any(message.get(k) for k in ("via_bot", "sender_chat", "forward_origin",
                                            "business_connection_id", "has_protected_content"))):
        return None
    sizes = [p for p in message["photo"] if isinstance(p, dict)
             and isinstance(p.get("file_id"), str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,512}", p["file_id"])
             and type(p.get("file_size")) is int and 0 < p["file_size"] <= MAX_BYTES
             and all(type(p.get(k)) is int and 0 < p[k] <= 4096 for k in ("width", "height"))
             and 320 <= max(p["width"], p["height"]) and p["width"] * p["height"] <= 6_000_000]
    if not sizes:
        return ("", 0)
    pick = max(sizes, key=lambda p: p["width"] * p["height"])
    return (pick["file_id"], pick["file_size"])


def printed_text(raw: bytes) -> str:
    from PIL import Image, ImageOps

    if not 0 < len(raw) <= MAX_BYTES:
        return RETRY
    with Image.open(BytesIO(raw), formats=["JPEG"]) as image:
        if max(image.size) > 4096 or image.width * image.height > 6_000_000:
            return RETRY
        gray = ImageOps.grayscale(image)
        # Re-encode just pixels. The reader receives neither EXIF nor credentials.
        if gray.resize((1, 1)).tobytes()[0] < 115:
            gray = ImageOps.invert(gray)
        buf = BytesIO()
        gray.save(buf, format="PPM")
    proc = subprocess.run(
        ["/usr/bin/tesseract", "stdin", "stdout", "-l", "nld+eng", "--psm", "6"],
        input=buf.getvalue(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=5, check=True, env={"OMP_THREAD_LIMIT": "1", "LANG": "C.UTF-8"},
    )
    lines = unicodedata.normalize("NFKC", proc.stdout.decode()).splitlines()
    text = "\n".join(" ".join(line.split()) for line in lines if line.strip())
    if (not 6 <= len(text) <= 1800 or not re.search(r"[^\W\d_]{3}", text)
            or not safe_quotation(text) or re.search(r"(?i)https?[:/]|www\.|@|\d{7,}|[A-Za-z0-9_-]{36,}", text)
            or re.search(r"(?i)\b[\w-]+\.[a-z]{2,}\b|\b(?:verificatie|beveiligings|toegangs|login)?code\b", text)
            or any(unicodedata.category(c).startswith("C") for c in text if c != "\n")):
        return RETRY
    return (f"Ik lees dit op je foto, klopt het?\n\n{text}\n\n"
            "Controleer vooral de datum en de nummers. Tik op Beantwoorden en zeg bijvoorbeeld "
            "‘overhoor me’ of ‘herinner me om 16.00 uur’.")

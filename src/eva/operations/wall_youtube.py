"""Look up public video references. Neither search results nor titles are player receipts."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import re
from typing import Any
import unicodedata
from urllib.parse import parse_qs, urlsplit

import httpx2 as httpx

from eva.adapters.model.research_tools import validate_public_projection
from eva.application.conversation import ConversationConflict


def clip_id(link: str) -> str | None:
    """Drop shared-link tracking and playlist options. Only one explicit clip is eligible."""
    try:
        parts = urlsplit(link)
        if parts.scheme != "https":
            return None
        query = parse_qs(parts.query, keep_blank_values=True, max_num_fields=40)
        if parts.netloc in ("www.youtube.com", "youtube.com", "m.youtube.com", "music.youtube.com"):
            if parts.path == "/watch":
                ids = query.get("v", [])
                clip = ids[0] if len(ids) == 1 else ""
            else:
                match = re.fullmatch(r"/(?:shorts|embed|live)/([^/]+)/?", parts.path)
                clip = match[1] if match and "v" not in query else ""
        elif parts.netloc == "youtu.be" and "v" not in query:
            clip = parts.path.removeprefix("/")
        else:
            return None
        return clip if re.fullmatch(r"[a-zA-Z0-9_-]{11}", clip) else None
    except ValueError:
        return None


def _get(client: httpx.Client, endpoint: str, **params: str) -> dict[str, Any]:
    with client.stream("GET", endpoint, params=params) as response:
        response.raise_for_status()
        if response.headers.get("content-type", "").split(";")[0] != "application/json":
            raise ValueError("Unexpected metadata format")
        body = bytearray()
        for part in response.iter_bytes():
            body.extend(part)
            if len(body) > 65536:
                raise ValueError("Metadata too large")
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ValueError("Invalid metadata")
        return data


def _key(title: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFC", title).casefold()))


def _candidates(client: httpx.Client, title: str) -> list[str]:
    # Look up outbound references, never follow an arbitrary search result URL.
    data = _get(client, "https://en.wikipedia.org/w/api.php", action="query", format="json",
                formatversion="2", generator="search", gsrlimit="4", gsrsearch=title,
                prop="extlinks", elprotocol="https", ellimit="100", elquery="www.youtube.com")
    pages = sorted(data.get("query", {}).get("pages", []), key=lambda p: p["index"])
    links = [p.get("extlinks", []) for p in pages]
    return list(dict.fromkeys(clip for i in range(4) for group in links if i < len(group)
                              and (clip := clip_id(group[i]["url"]))))[:5]


def resolve_title(title: str, *, known_clip: str = "", public_review: str | None = None) -> dict[str, Any]:
    """Accept only a unique title confirmed by the video host, never rank alone."""
    if not 2 <= len(title) <= 120 or not _key(title):
        return {"ok": False, "status": "invalid_video"}
    if public_review != "public_unlinked":
        return {"ok": False, "status": "review_required",
                "message_nl": "Beoordeel zelf of het een openbare titel zonder privécontext is. "
                              "Geef alleen dan public_review=public_unlinked mee."}
    if known_clip:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{11}", known_clip):
            return {"ok": False, "status": "invalid_video"}
    else:
        if re.search(r"://|[@\\\n]|(?:youtu\.be|youtube\.com|^youtube:)\b", title, re.I):
            return {"ok": False, "status": "invalid_video"}
        try:
            validate_public_projection({"question": title, "title": "YouTube", "options": [],
                                        "public_review": public_review})
        except ConversationConflict:
            return {"ok": False, "status": "invalid_video"}
    try:
        with httpx.Client(headers={"User-Agent": "Eva/1.0 (+https://github.com/jaapfrank/eva)"},
                          timeout=2, trust_env=False, follow_redirects=False) as client:
            def check(clip: str) -> tuple[str, str, str] | None:
                try:
                    row = _get(client, "https://www.youtube.com/oembed", format="json",
                               url=f"https://www.youtube.com/watch?v={clip}")
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code in {401, 403, 404, 410}:
                        return None
                    raise
                if row.get("type") == "video" and isinstance(row.get("title"), str):
                    return clip, row["title"], str(row.get("author_name", ""))[:80]
                return None

            query = _key(title)
            candidates = [known_clip] if known_clip else _candidates(client, query)

            def matches_title(name: str, channel: str) -> bool:
                # A spoken query can include the channel. Both parts must
                # match the host metadata, never a partial title or rank.
                name, channel = _key(name), _key(channel)
                return bool(name) and (name == query or bool(channel) and query in (
                    f"{name} {channel}", f"{name} van {channel}", f"{channel} {name}"))

            with ThreadPoolExecutor(max_workers=5) as pool:
                matches = [r for r in pool.map(check, candidates) if r and matches_title(r[1], r[2])]
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
        return {"ok": False, "status": "search_unavailable"}
    if not matches:
        if known_clip:
            return {"ok": False, "status": "title_mismatch", "message_nl": "Deze link bevestigt de titel niet."}
        return {"ok": False, "status": "title_unconfirmed",
                "message_nl": "Zoek de openbare link met search_public_info (answer_directly=false). "
                              "Bij één resultaat gebruik entity_id=URL en titel=gevraagde videotitel."}
    if len(matches) > 1:
        return {"ok": False, "status": "ambiguous_video", "channels": [r[2] for r in matches],
                "message_nl": "Vraag welk kanaal bedoeld wordt."}
    clip, name, channel = matches[0]
    return {"ok": True, "reference": "youtube:" + clip, "title": name, "channel": channel}

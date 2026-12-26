"""Fresh Dutch headlines for broad news questions, with the regular search as fallback."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from itertools import zip_longest
import re
from time import monotonic
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import httpx2 as httpx

from eva.application.cancellation import run_cancellable
from eva.application.conversation import ConversationModelUsage
from eva.application.research import ResearchArtifact, ResearchSource

_FEEDS = {key: "https://feeds.nos.nl/nosnieuws" + key for key in ("algemeen", "binnenland", "buitenland")}
_MONTHS = "januari februari maart april mei juni juli augustus september oktober november december".split()
_NEWS = set("nieuws nieuwsoverzicht nieuwsberichten nieuwskoppen wereldnieuws nieuwsitems nieuwsgebeurtenissen headlines".split())
_GENERAL = set("""wat is staat speelt er zijn de het een van in en uit als op aan voor
    geef vertel lees toon laat zien overzicht kort korte samenvatting laatste belangrijkste
    grootste actueel actuele meest recent recente nieuwste vandaag nu algemeen algemene
    mij me even kortste hoofdlijnen hoofdpunten berichten koppen dit moment""".split())
_HOME = {"binnenland", "nederland", "nederlands", "nederlandse", "binnenlandse", "binnenlands", "nationaal", "nationale"}
_WORLD = {"buitenland", "internationaal", "internationale", "wereld", "wereldwijd", "buitenlandse", "buitenlands", "wereldnieuws"}
_CACHE: dict[str, tuple[float, tuple]] = {}


def _scope(question, now, *, private_request=False):
    # Unknown words (including names of other countries or topics), dates and counts stay on search.
    words = " ".join(re.findall(r"\w+", question.casefold()))
    words = words.replace("binnen en buitenland", "binnenland en buitenland")
    date = f"{now.day} {_MONTHS[now.month - 1]}"
    today = "vandaag" in words or date in words
    words = re.sub(rf"\b0?{date}(?: {now.year})?\b", "", words)
    if private_request:
        words = words.removeprefix("eva ")
    tokens = set(words.split())
    if private_request:
        tokens.difference_update("kun kan wil zou je jij graag eens vertellen geven alsjeblieft aub".split())
    if not tokens & _NEWS or tokens - (_NEWS | _HOME | _WORLD | _GENERAL):
        return (), False
    home, world = bool(tokens & _HOME), bool(tokens & _WORLD)
    if home != world:
        return ("binnenland" if home else "buitenland",), today
    return ("algemeen", "buitenland", "binnenland"), today


def headline_question(text: str, occurred_at: str) -> str | None:
    """Only unqualified headline requests. Project a fixed public scope, never user text."""
    if not re.fullmatch(r"[\w\s?!.,-]{1,160}", text):
        return None
    words = set(re.findall(r"\w+", text.casefold()))
    if not words & _NEWS or words & {"toon", "laat", "zien", "lees", "samenvatting", "aan", "staat", "als"}:
        return None
    now = datetime.fromisoformat(occurred_at).astimezone(ZoneInfo("Europe/Amsterdam"))
    keys, today = _scope(text, now, private_request=True)
    if not keys:
        return None
    area = "binnen- en buitenland" if len(keys) > 1 else keys[0]
    return "Laatste nieuwskoppen uit " + area + (" van vandaag" if today else "")


def _parse(raw):
    text = raw.decode("utf-8")
    if "<!DOCTYPE" in text or "<!ENTITY" in text or "\x00" in text:
        return ()
    rows = []
    for item in ElementTree.fromstring(text).findall("./channel/item")[:40]:
        url = (item.findtext("link") or "").strip()
        title = " ".join((item.findtext("title") or "").split())
        if (not re.fullmatch(r"https://nos\.nl/l/[0-9]{4,12}", url)
                or not 8 <= len(title) <= 165 or re.search(r"[<>\[\]]|https?://", title)):
            continue
        try:
            published = parsedate_to_datetime(item.findtext("pubDate") or "")
        except (ValueError, TypeError, OverflowError):
            continue
        if published.tzinfo:
            rows.append((published, title, url))
    return tuple(rows)


async def _feed(client, key):
    try:
        async with asyncio.timeout(.7):
            async with client.stream("GET", _FEEDS[key]) as response:
                if response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity":
                    return ()
                data = bytearray()
                async for block in response.aiter_raw():
                    if len(data) + len(block) > 512_000:
                        return ()
                    data.extend(block)
        rows = _parse(data)
    except (httpx.HTTPError, TimeoutError, OSError, ElementTree.ParseError, ValueError):
        return ()
    return rows


async def _read(keys):
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=.6,
                                 headers={"Accept-Encoding": "identity"}) as client:
        return await asyncio.gather(*(_feed(client, key) for key in keys))


def news_digest(question: str, title: str, researched_at: str, *, local_query: str = "") -> ResearchArtifact | None:
    now = datetime.strptime(researched_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    now = now.astimezone(ZoneInfo("Europe/Amsterdam"))
    # The model can add an unsolicited time window to a complete headline
    # request. Only the local, closed vocabulary sees the original wording.
    # No user text goes to the feeds, provider request or artifact here.
    keys, today = _scope(local_query or question, now, private_request=bool(local_query))
    if not keys:
        return None
    cached = {k: rows for k, (expiry, rows) in _CACHE.copy().items() if k in keys and expiry > monotonic()}
    missing = [k for k in keys if k not in cached]
    if missing:
        fetched = asyncio.run(run_cancellable(lambda: _read(missing)))
        for key, rows in zip(missing, fetched, strict=True):
            cached[key] = rows
            if rows:
                _CACHE[key] = monotonic() + 90, rows
    groups = {}
    seen = set()
    for key in keys:
        groups[key] = []
        for stamp, headline, url in sorted(cached[key], reverse=True):
            local = stamp.astimezone(now.tzinfo)
            if not now - timedelta(hours=18) <= local <= now or (today and local.date() != now.date()):
                continue
            groups[key].append((local, headline, url))
    sources, sentences = [], []
    for batch in zip_longest(*groups.values()):
        for row in batch:
            if row is None:
                continue
            published, headline, url = row
            name = re.sub(r"\W+", "", headline.casefold())
            if url in seen or name in seen:
                continue
            seen.update((url, name))
            sources.append(ResearchSource(f"NOS · {published:%d-%m-%Y %H:%M} · {headline}", url))
            sentences.append(headline.rstrip(".") + ("" if headline.endswith(("?", "!")) else "."))
            if len(sources) == 4:
                break
        if len(sources) == 4:
            break
    if len(sources) < 3:
        return None
    return ResearchArtifact(title=title, question=question, researched_at=researched_at,
        content="Dit zijn de laatste koppen van de NOS. " + " ".join(sentences),
        sources=tuple(sources), provider="nos-rss",
        usage=ConversationModelUsage.measured(model_attempts=0, input_tokens=0, output_tokens=0, tool_calls=0))

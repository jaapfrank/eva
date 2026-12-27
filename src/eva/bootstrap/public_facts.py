"""Exact structured public readings inside the existing short lookup tool."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import mmap
from time import monotonic
from urllib.parse import quote
import re
from urllib.parse import urlsplit

import httpx2 as httpx

from eva.application.cancellation import check_cancellation, run_cancellable
from eva.application.conversation import ConversationModelUsage
from eva.application.research import ResearchArtifact, ResearchSource
from eva.data_paths import runtime_data_dir

_UA = "EvaHousehold/1.0 (https://github.com/jaapfrank/eva)"
_WD = "https://www.wikidata.org/w/api.php"
_DIMENSIONS = {"hoog": ("hoogte", "P2048"), "lang": ("lengte", "P2043"), "breed": ("breedte", "P2049")}
_UNITS = {"Q11573": "meter", "Q828224": "kilometer"}
_QUERY = re.compile(
    r"(?:eva,? )?(?:hoe (hoog|lang|breed) is|wat is de (hoogte|lengte|breedte|hoofdstad) van|"
    r"in welk land (?:ligt|staat)) (de |het )?([\w -]{2,80}?)( inclusief (?:de )?(?:antenne|spits|mast|top))?"
    r"(?: (volgens de offici[eë]le website))?[?.!]?"
    r"(?: (?:check|controleer) (de offici[eë]le website)(?: en geef de bron)?[.!]?| (?:geef|met) (?:de )?bron[.!]?)?", re.I)


@dataclass(frozen=True)
class PublicFact:
    name: str
    article: str
    item: str
    field: str
    qualifier: str
    official: bool
    prop: str = ""
    determiner: str = "de"

    @property
    def question(self) -> str:
        topic = "het land" if self.field == "land" else self.determiner + " " + self.field
        source = " volgens de officiële website" if self.official else ""
        return f"Wat is {topic} van {self.article}{self.name}{self.qualifier}{source}? Geef de bron."


def public_fact(text: str) -> PublicFact | None:
    """Only locally indexed names can select a source. Send just the public ID."""
    if len(text) > 180:
        return None
    words = text.strip().casefold()
    prop, determiner = "", "de"
    if m := _QUERY.fullmatch(words):
        adjective, field, article, key, qualifier, official, check = m.groups()
        field = _DIMENSIONS[adjective][0] if adjective else field or "land"
        prop = {"hoofdstad": "P36", "land": "P17"}.get(field, "")
    elif m := re.fullmatch(r"(?:wie|wat) is (de|het) ([\w -]{2,49}?) van (de |het )?([\w -]{2,80})[.?!]?", words):
        determiner, field, article, key = m.groups()
        qualifier, official, check = "", None, None
        try:
            with (runtime_data_dir() / "nlwiki-properties.tsv").open("rb") as file:
                record = file.read(160000).partition(b"\n" + field.encode() + b"\t")[2]
            prop = record.split(b"\n", 1)[0].decode()
        except (OSError, ValueError):
            return None
        if not re.fullmatch(r"P[1-9]\d{0,6}", prop):
            return None
    else:
        return None
    if (official or check) and field in {"hoofdstad", "land"}:
        return None
    if (qualifier and field != "hoogte") or "_" in key or key.startswith(("mijn ", "onze ", "ons ")):
        return None
    path = runtime_data_dir() / "nlwiki-places.tsv"
    try:
        with path.open("rb") as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as index:
            pos = index.find(b"\n" + key.encode() + b"\t")
            if pos < 0:
                return None
            _, name, item = index[pos+1:pos+420].split(b"\n", 1)[0].decode().split("\t")
    except (OSError, ValueError):
        return None
    if name.casefold() != key or not re.fullmatch(r"Q[1-9]\d{0,11}", item):
        return None
    return PublicFact(name, article or "", item, field, qualifier or "", bool(official or check), prop, determiner)


async def _json(client: httpx.AsyncClient, url: str, params: dict) -> dict:
    async with client.stream("GET", url, params={**params, "format": "json"}) as r:
        r.raise_for_status()
        data = bytearray()
        async for part in r.aiter_bytes(chunk_size=32768):
            data.extend(part)
            if len(data) > 2_000_000:
                raise ValueError
        return json.loads(data)


async def _entity(client: httpx.AsyncClient, item: str) -> dict:
    if not re.fullmatch(r"Q[1-9]\d{0,11}", item):
        raise ValueError
    data = await _json(client, _WD,
                       {"action": "wbgetentities", "ids": item, "languages": "nl", "props": "labels|claims"})
    entity = data["entities"][item]
    if entity["id"] != item:
        raise ValueError
    return entity


def _statement(claims: dict, prop: str) -> dict:
    rows = claims[prop]
    rank = "preferred" if any(r["rank"] == "preferred" for r in rows) else "normal"
    active = [r for r in rows if r["rank"] == rank and "P582" not in r.get("qualifiers", {})]
    if len(active) != 1 or active[0]["mainsnak"]["property"] != prop:
        raise ValueError
    qualifiers = active[0].get("qualifiers", {})
    if "P585" in qualifiers:
        raise ValueError
    today = datetime.now(timezone.utc).date().isoformat()
    for start in qualifiers.get("P580", []):
        date = start["datavalue"]["value"]["time"]
        if not re.fullmatch(r"\+\d{4}-\d\d-\d\dT00:00:00Z", date) or date[1:11].replace("-00", "-99") > today:
            raise ValueError
    return active[0]


def _confirms(body: str, prop: str, amount: str, qualifier: str) -> bool:
    # A number on the same page can refer to an entirely different dimension.
    dimension = {"P2048": "hoogte|height|hauteur", "P2043": "lengte|length|longueur",
                 "P2049": "breedte|width|largeur"}[prop]
    number = re.escape(amount).replace(r"\.", "[.,]")
    pattern = rf"\b(?:{dimension})(?: van| of| de)?\s*:?\s*{number}\s*(?:m|meters?|mètres?|metres?)\b"
    if qualifier:
        pattern += (r"\s*,?\s*(?:inclusief|including|met|with|grâce à|avec)\b"
                    r"[^.!?;\d]{0,80}\b" + re.escape(qualifier.split()[-1]) + r"\b")
    for match in re.finditer(pattern, body):
        context = body[max(0, match.start()-26):match.end()]
        if not re.search(r"\b(?:niet|geen|zonder|not|no|without|excluding|pas|sans|hors)\b", context):
            return True
    return False


async def _official(claims: dict, row: dict, amount: str, unit: str, qualifier: str) -> ResearchSource:
    from eva.operations.mcp_plugins.browser_tools import _CleanHtmlExtractor
    from eva.operations.mcp_plugins.vault_public import _public_address

    # Only a cited URL on the very same official HTTPS host. No cookies,
    # credentials, redirects or second DNS resolution of the destination.
    hosts = {urlsplit(x["mainsnak"]["datavalue"]["value"]).hostname for x in claims["P856"]
             if x["rank"] != "deprecated" and "P582" not in x.get("qualifiers", {})}
    urls = [v["datavalue"]["value"] for ref in row["references"] for v in ref["snaks"].get("P854", [])]
    url = next((u for u in urls if re.fullmatch(r"https://[a-z0-9.-]+/[a-zA-Z0-9_./-]{1,240}", u)
                and urlsplit(u).hostname in hosts and ".." not in u), "")
    parts = urlsplit(url)
    host = parts.hostname
    if not host or unit != "meter":
        raise ValueError
    _, address = await asyncio.to_thread(_public_address, host)
    ip = str(address[0])
    origin = f"[{ip}]" if ":" in ip else ip
    parser = _CleanHtmlExtractor()
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as fresh:
        async with fresh.stream("GET", f"https://{origin}{parts.path}", headers={"Host": host, "User-Agent": _UA},
                                extensions={"sni_hostname": host}) as r:
            if r.status_code != 200 or not r.headers.get("content-type", "").startswith("text/html"):
                raise ValueError
            page = bytearray()
            async for chunk in r.aiter_bytes(chunk_size=16384):
                page.extend(chunk)
                if len(page) > 800_000:
                    raise ValueError
    parser.feed(page.decode())
    body = " ".join(" ".join(parser.chunks).casefold().split())
    if not _confirms(body, row["mainsnak"]["property"], amount, qualifier):
        raise ValueError
    return ResearchSource(host, url)


def _check_subject(fact: PublicFact, entity: dict, types: list) -> None:
    if (entity["labels"]["nl"]["value"].casefold() != fact.name.casefold() or not types
            or any(r["mainsnak"]["datavalue"]["value"]["id"] in {"Q5", "Q4167410"} for r in types)):
        raise ValueError


async def _linked(client: httpx.AsyncClient, fact: PublicFact) -> str:
    """Read only the requested field and type, then verify both labels together."""
    async def claims(prop: str) -> list:
        data = await _json(client, _WD, {"action": "wbgetclaims", "entity": fact.item, "property": prop})
        rows = data["claims"][prop]
        if any(not r["id"].upper().startswith(fact.item + "$") or r["mainsnak"]["property"] != prop for r in rows):
            raise ValueError
        return rows

    fields = dict.fromkeys(("P31", fact.prop))
    groups = await asyncio.gather(*(claims(k) for k in fields))
    row = _statement(dict(zip(fields, groups)), fact.prop)
    other = row["mainsnak"]["datavalue"]["value"]["id"]
    if ("P518" in row.get("qualifiers", {}) or other == fact.item
            or not re.fullmatch(r"Q[1-9]\d{0,11}", other)):
        raise ValueError
    data = await _json(client, _WD, {"action": "wbgetentities", "ids": fact.item + "|" + other,
                                     "languages": "nl", "props": "labels"})
    entities = data["entities"]
    if any(entities[i]["id"] != i for i in (fact.item, other)):
        raise ValueError
    _check_subject(fact, entities[fact.item], groups[0])
    label = entities[other]["labels"]["nl"]["value"]
    if not re.fullmatch(r"[^\W\d_][\w -]{1,70}", label):
        raise ValueError
    return _named_answer(fact, label)


async def _read(fact: PublicFact) -> tuple[str, list[ResearchSource]]:
    async with asyncio.timeout(1.8), httpx.AsyncClient(trust_env=False, follow_redirects=False, headers={
            "User-Agent": _UA}) as client:
        sources = [ResearchSource(fact.name, "https://www.wikidata.org/wiki/" + fact.item)]
        if fact.prop:
            return await _linked(client, fact), sources
        entity = await _entity(client, fact.item)
        claims = entity["claims"]
        _check_subject(fact, entity, claims["P31"])
        subject = fact.article.capitalize() + fact.name
        adjective, prop = next((k, v[1]) for k, v in _DIMENSIONS.items() if v[0] == fact.field)
        row = _statement(claims, prop)
        value = row["mainsnak"]["datavalue"]["value"]
        amount, unit = value["amount"].removeprefix("+"), _UNITS[value["unit"].rsplit("/", 1)[-1]]
        if not re.fullmatch(r"\d{1,8}(?:\.\d{1,5})?", amount) or float(amount) <= 0:
            raise ValueError
        parts = row.get("qualifiers", {}).get("P518", [])
        if fact.qualifier and not parts:
            raise ValueError
        # Q26970842 denotes height to the pinnacle. Ignore measurements of other parts.
        if parts and (prop != "P2048" or len(parts) != 1 or parts[0]["datavalue"]["value"]["id"] != "Q26970842"):
            raise ValueError
        if fact.official or fact.qualifier:
            sources.append(await _official(claims, row, amount, unit, fact.qualifier))
        approx = "ongeveer " if "upperBound" in value or "lowerBound" in value else ""
        return f"{subject} is{fact.qualifier} {approx}{amount.replace('.', ',')} {unit} {adjective}.", sources


def _named_answer(fact: PublicFact, label: str) -> str:
    if fact.field == "land":
        return f"{fact.article.capitalize()}{fact.name} ligt in {label}."
    return f"{fact.determiner.capitalize()} {fact.field} van {fact.article}{fact.name} is {label}."


def _cell(body: str, field: str) -> str:
    """An infobox is only a second witness. Never accept arbitrary page prose."""
    from html import unescape

    def plain(cell: str) -> str:
        return " ".join(unescape(re.sub(r"<[^>]*>", "", cell)).split())

    table = re.search(r'<table class="infobox(?: [^"]*)?"[^>]*>(.*?)</table>', body, re.S)
    if not table:
        raise ValueError
    found = []
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table[1].partition("<table")[0], re.S):
        cells = re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", row, re.S)
        if len(cells) == 2 and plain(cells[0]).casefold().removesuffix("(en)") == field:
            found.append(plain(cells[1]))
    if len(found) != 1 or not re.fullmatch(r"[^\W\d_][\w -]{1,70}", found[0]):
        raise ValueError
    return found[0]


async def _article(fact: PublicFact) -> tuple[str, list[ResearchSource]]:
    async with asyncio.timeout(1.8), httpx.AsyncClient(trust_env=False, headers={"User-Agent": _UA}) as client:
        data = await _json(client, "https://nl.wikipedia.org/w/api.php",
                           {"action": "parse", "page": fact.name, "prop": "text", "section": "0", "formatversion": "2"})
    if data["parse"]["title"] != fact.name:
        raise ValueError
    label = _cell(data["parse"]["text"], fact.field)
    url = "https://nl.wikipedia.org/wiki/" + quote(fact.name.replace(" ", "_"))
    return _named_answer(fact, label), [ResearchSource(fact.name, url)]


def _binding(turn, fact: PublicFact, **options):
    from eva.providers.learned_controls import _entry
    if (turn is None or turn.audience.kind != "private_person" or not turn.principal_id
            or turn.audience.principal_id != turn.principal_id or turn.principal_id == "guest-room-visitor"
            or turn.conversation_id.startswith(("household:guest:", "telegram:-"))):
        return None
    return _entry(turn, "public-entity-v1", ("public", (fact.item, fact.prop), None), **options)


def remember_source(turn, words: str, receipt, urls: tuple[str, ...]) -> None:
    result = receipt.output.get("result")
    if len(urls) != 2 or not isinstance(result, dict) or result.get("provider") != "wikidata+nlwiki":
        return
    fact = public_fact(words)
    if fact and fact.prop and fact.question == result.get("question"):
        hosts = [urlsplit(url).hostname for url in urls]
        if set(hosts) == {"www.wikidata.org", "nl.wikipedia.org"}:
            _binding(turn, fact, save={"first": hosts[0], "proof": result["content_sha256"]})


_UNAVAILABLE = (OSError, httpx.HTTPError, AttributeError, KeyError, TypeError, IndexError, ValueError)


async def _ranked(fact: PublicFact, turn):
    import hashlib

    async def probe(reader):
        start = monotonic()
        try:
            text, sources = await reader(fact)
            return text, sources, monotonic() - start
        except _UNAVAILABLE:
            return None

    hint = _binding(turn, fact)
    if hint:
        first = _article if hint.get("first") == "nl.wikipedia.org" else _read
        previous = await probe(first)
        if previous and hashlib.sha256(previous[0].encode()).hexdigest() == hint.get("proof"):
            return previous[:2]
        check_cancellation()
        _binding(turn, fact, forget=hint)
        if first is _article:
            article, data = previous, await probe(_read)
        else:
            data, article = previous, await probe(_article)
    else:
        data, article = await asyncio.gather(probe(_read), probe(_article))
    if not data or not article:
        # A change in one witness is not enough to replace an established fact.
        single = data or article
        if hint and single and hashlib.sha256(single[0].encode()).hexdigest() == hint.get("proof"):
            return single[:2]
        if not hint and data and fact.prop in ("P36", "P17"):
            return data[:2]  # existing independently supported capital and country reads
        raise ValueError
    if data[0].casefold() != article[0].casefold():
        raise ValueError
    # Order is durable evidence of which verified source was faster.
    fast, other = sorted((data, article), key=lambda x: x[2])
    return fast[0], fast[1] + other[1]


def fact_artifact(fact: PublicFact, title: str, researched_at: str, *, turn=None) -> ResearchArtifact | None:
    check_cancellation()
    try:
        answer, sources = asyncio.run(run_cancellable(lambda: _ranked(fact, turn) if fact.prop else _read(fact)))
        provider = ("wikidata+nlwiki" if len(sources) == 2 and fact.prop else
                    "nlwiki" if urlsplit(sources[0].url).hostname == "nl.wikipedia.org" else "wikidata")
        return ResearchArtifact(title=title, question=fact.question, researched_at=researched_at,
            content=answer, sources=tuple(sources), provider=provider,
            usage=ConversationModelUsage.measured(model_attempts=0, input_tokens=0, output_tokens=0, tool_calls=0))
    except _UNAVAILABLE:
        check_cancellation()
        return None

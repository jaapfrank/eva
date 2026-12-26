"""Build the optional public title index. No SQL execution or stored answers.

Use matching, checksum-verified nlwiki dumps from https://dumps.wikimedia.org/nlwiki/
(geo_tags, page_props and page, named TABLE.sql.gz in one directory).
Only primary geotagged article titles and their public Wikidata identifiers survive.
Run python -m tools.build_public_places DUMP_DIR > nlwiki-places.tsv and publish
that file atomically in Eva's runtime data directory. No download on a user turn.
"""
from __future__ import annotations

import gzip
import json
from pathlib import Path
import re
import sys
from collections.abc import Iterator


def rows(folder: Path, table: str, pattern: bytes) -> Iterator[re.Match[bytes]]:
    match = re.compile(pattern).match
    with gzip.open(folder / f"{table}.sql.gz", "rb") as source:
        for line in source:
            if (line.startswith(b"INSERT INTO ") and b"VALUES (" in line
                    or line.startswith(b"(") and b"),(" in line):
                raise ValueError("Expected Wikimedia's one-row-per-line export")
            if row := match(line):
                yield row


def build(folder: Path) -> None:
    places = {r[1] for r in rows(folder, "geo_tags", rb"\(\d+,(\d+),'earth',1,")}
    ids = {r[1]: r[2] for r in rows(folder, "page_props", rb"\((\d+),'wikibase_item','(Q\d+)'") if r[1] in places}
    titles: dict[str, tuple[str, str] | None] = {}
    for r in rows(folder, "page", rb"\((\d+),0,'([^'\\]{2,100})',0,"):
        if r[1] not in ids:
            continue
        name = r[2].decode().replace("_", " ")
        if re.fullmatch(r"[^\W\d_][\w .-]{1,79}", name):
            key = name.casefold()
            titles[key] = (name, ids[r[1]].decode()) if key not in titles else None
    if len(titles) < 10_000:
        raise ValueError("Incomplete or unsupported title dump")
    print()
    for key, entry in sorted(titles.items()):
        if entry:
            print(key, *entry, sep="\t")


def properties(source: Path) -> None:
    """Optional nlwiki-properties.tsv from a Wikidata SPARQL JSON export.

    SELECT ?p ?label ?kind WHERE { ?p wikibase:propertyType ?kind; rdfs:label ?label .
    FILTER(LANG(?label) = "nl") }
    """
    labels: dict[str, str | None] = {}
    for row in json.loads(source.read_bytes())["results"]["bindings"]:
        if row["kind"]["value"] != "http://wikiba.se/ontology#WikibaseItem":
            continue
        name = row["label"]["value"].casefold()
        code = row["p"]["value"].rsplit("/", 1)[-1]
        if re.fullmatch(r"[^\W\d_][\w -]{1,48}", name) and re.fullmatch(r"P[1-9]\d{0,6}", code):
            labels[name] = code if name not in labels else None
    if not labels:
        raise ValueError("No public property labels")
    print()
    for name, code in sorted(labels.items()):
        if code:
            print(name, code, sep="\t")


if __name__ == "__main__":
    if sys.argv[1] == "--properties":
        properties(Path(sys.argv[2]))
    else:
        build(Path(sys.argv[1]))

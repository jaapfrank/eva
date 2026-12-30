"""Build the optional offline BAG place index. No household inputs are read.

Run as the Eva service user with PYTHONPATH=src python -m tools.update_home_towns.
Re-run to replace the national index atomically, including after a boundary change.
"""

import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from urllib.parse import urlsplit
import zlib

from eva.data_paths import runtime_data_dir

SOURCE = "https://api.pdok.nl/kadaster/bag/ogc/v2/collections/woonplaats/items"


def pages():
    url = SOURCE + "?f=json&limit=250"
    seen = set()
    while url:
        if url in seen or len(seen) >= 30 or url.split("?")[0] != SOURCE:
            raise ValueError("Unexpected BAG pagination")
        seen.add(url)
        with urlopen(url, timeout=60) as response:
            if urlsplit(response.url).netloc != "api.pdok.nl":
                raise ValueError("Unexpected BAG host")
            page = json.loads(response.read(32_000_000))
        if not page["features"] or len(page["features"]) != page["numberReturned"]:
            raise ValueError("Incomplete BAG page")
        yield from page["features"]
        url = next((item["href"] for item in page["links"] if item["rel"] == "next"), None)


def record(feature):
    props, geo = feature["properties"], feature["geometry"]
    if props["status"] != "Woonplaats aangewezen" or geo["type"] not in {"Polygon", "MultiPolygon"}:
        raise ValueError("Unexpected BAG record")
    polygons = geo["coordinates"] if geo["type"] == "MultiPolygon" else [geo["coordinates"]]
    xs, ys = zip(*(point for polygon in polygons for point in polygon[0]))
    return (props["identificatie"], props["woonplaats"], min(xs), max(xs), min(ys), max(ys),
            zlib.compress(json.dumps(geo, separators=(",", ":")).encode(), 1))


def install(directory: Path, features, *, minimum=2400):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory) as tmp:
        path = Path(tmp) / "towns.sqlite"
        db = sqlite3.connect(path)
        try:
            db.execute("CREATE TABLE towns(id TEXT PRIMARY KEY, name TEXT, west REAL, east REAL, "
                       "south REAL, north REAL, geometry BLOB)")
            active = (feature for feature in features if feature["properties"]["status"] != "Woonplaats ingetrokken")
            db.executemany("INSERT INTO towns VALUES (?,?,?,?,?,?,?)", map(record, active))
            count = db.execute("SELECT COUNT(*) FROM towns").fetchone()[0]
            if count < minimum:
                raise ValueError("Incomplete BAG index")
            db.commit()
        finally:
            db.close()
        os.replace(path, directory / path.name)
    return count


if __name__ == "__main__":
    print(install(runtime_data_dir() / "geo", pages()), "BAG towns installed")

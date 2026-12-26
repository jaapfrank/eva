"""Build a reference-only library from pinned GitHub inputs. Never unpack or execute upstream assets."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sys
from urllib.parse import quote
from zipfile import ZipFile

import yaml

_DOC_DIGESTS = {1:"4673d0e220636186fae81234cdf1d2de327a2c42345705067e9d06c3e7e2b3dd",
                2:"49a5d5582db5f2c79bce6716350a938011bc9569ae67a21611a55d882f471fff"}

SOURCES = (
    ("sickn33/agentic-awesome-skills", "72acc7330fc34dfbb871d0cce2c20f55ba12e00c", "aas-"),
    ("mattpocock/skills", "6634aff3416b6cd9cc6ac825ab68349096ff35eb", "pocock-"),
    ("mvanhorn/last30days-skill", "827d1080b3dfde26158dc8705176d3dfbef8061c", "vanhorn-"),
)


def entry(i, slug, path, title, description, risk, category):
    origin, revision, prefix = SOURCES[i]
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,94}", slug) or not path.startswith("skills/") or ".." in path:
        raise ValueError("Invalid skill reference")
    return dict(id=prefix + slug, name=title or slug, description=str(description or "")[:700], category=category,
                origin=origin, revision=revision, path=path, license="MIT" if i else "Check upstream terms",
                risk=risk, source=f"https://github.com/{origin}/blob/{revision}/{quote(path)}/SKILL.md")


def build(inputs, output):
    output.mkdir(mode=0o700, exist_ok=False)
    raw = (inputs / "0").read_bytes()
    if hashlib.sha256(raw).hexdigest() != "629993de9897f67ec4b2fdcef7864a0dc8355fdcb662aaaa6f14c50060fb4fa9":
        raise ValueError("Catalog changed")
    rows = [entry(0, r["id"], r["path"], r["name"], r["description"], r.get("risk"), r.get("category"))
            for r in json.loads(raw)]
    for i in (1, 2):
        origin, revision, prefix = SOURCES[i]
        folder = origin.replace("/", "-") + "-" + revision[:7] + "/"
        with ZipFile(inputs / str(i)) as archive:
            digest = hashlib.sha256()
            for item in sorted(archive.namelist()):
                if ("/skills/" in item and item.endswith(".md")) or item.endswith("/LICENSE"):
                    digest.update(item.encode() + b"\x00" + hashlib.sha256(archive.read(item)).digest())
            if digest.hexdigest() != _DOC_DIGESTS[i]:
                raise ValueError("Reference archive changed")
            license_text = archive.read(folder + "LICENSE")
            (output / (prefix + "LICENSE")).write_bytes(license_text)
            for name in sorted(archive.namelist()):
                if not name.startswith(folder + "skills/") or not name.endswith("/SKILL.md"):
                    continue
                path = name[len(folder):-9]
                slug = path.split("/")[-1]
                raw = archive.read(name)
                header = raw.decode("utf-8").split("---", 2)
                meta = yaml.safe_load(header[1]) if len(header) == 3 and not header[0].strip() else {}
                row = entry(i, slug, path, meta.get("name"), meta.get("description"),
                            "reference", path.split("/")[1])
                row["original_sha256"] = hashlib.sha256(raw).hexdigest()
                for key in sorted(archive.namelist()):
                    if key.startswith(folder + path + "/") and key.endswith(".md") and not key.endswith("/SKILL.md"):
                        raw += ("\n\n## " + key.removeprefix(folder + path + "/") + "\n").encode() + archive.read(key)
                if len(raw) > 512000:
                    raise ValueError("Text reference exceeds page store")
                row.update(file=row["id"] + ".md", sha256=hashlib.sha256(raw).hexdigest())
                (output / row["file"]).write_bytes(raw)
                rows.append(row)
    if len({r["id"] for r in rows}) != len(rows):
        raise ValueError("Ambiguous reference")
    (output / "index.json").write_text(json.dumps({"entries": rows}, ensure_ascii=False), encoding="utf-8")
    print("references", len(rows), "local", sum("file" in row for row in rows))


if __name__ == "__main__":
    build(Path(sys.argv[1]), Path(sys.argv[2]))

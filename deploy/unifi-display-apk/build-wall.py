"""Generate the three public wall resources for the Android build, without starting Eva."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import runpy
import sys

API = Path(__file__).resolve().parents[2] / "src/eva/adapters/api"
STATIC = API / "dashboard_static"
SCRIPTS = ("eva-wall-view.js", "eva-wall-overlay.js")


def template():
    if override := os.environ.get("EVA_WALL_HTML_FILE"):
        # A local installation can have a merged static template. Use the raw
        # constant only, never export a rendered page from a browser session.
        return Path(override).read_bytes().decode("utf-8")
    # Keep the Android build independent of FastAPI, service state and credentials.
    spec = importlib.util.spec_from_file_location("eva.adapters.api.wall_light_rooms", API / "wall_light_rooms.py")
    if spec is None or spec.loader is None:
        raise ImportError("Cannot load wall_light_rooms")
    rooms = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = rooms
    spec.loader.exec_module(rooms)
    return runpy.run_path(str(API / "wall_dashboard_html.py"))["WALL_DASHBOARD_HTML"]


def build(dest):
    html = template()
    start = '<!doctype html>\n<html lang="nl">\n<head>'
    if (not html.startswith(start) or html.count("</head>") != 1
            or "let snapshot = null," not in html or "EVA-DISP-" in html
            or "/wall-dashboard/school.js" in html or not html.rstrip().endswith("</html>")):
        raise ValueError("Expected the static WALL_DASHBOARD_HTML template")
    scripts = {name: (STATIC / name).read_bytes() for name in SCRIPTS}
    revision = hashlib.sha256(html.encode("utf-8") + b"".join(scripts.values())).hexdigest()
    prefix = f"/internal/v1/appliance/wall-assets/{revision}/"
    # The server has already emitted the doctype, html and head opening tags.
    # Stay in the same parser and browsing context, retaining CSP and cookies.
    body = html[len(start):]
    # Missing bundled subresources take the same one-way fallback as a
    # missing bootstrap. Keep the board selection and leave online scripts alone.
    fallback = (
        "var u=new window.URL(window.location.href);if(!window.__evaWallFallback&&!u.searchParams.has('web')){"
        "window.__evaWallFallback=true;u.searchParams.set('web','1');window.location.replace(u.href)}"
    )
    for name in scripts:
        src = f'src="/internal/v1/appliance/static/{name}"'
        if body.count(src) != 1:
            raise ValueError(f"Unexpected reference count for {name}")
        body = body.replace(src, f'src="{prefix}{name}" onerror="{fallback}"')
    head, tail = body.split("</head>")
    school = '<script defer src="/internal/v1/appliance/wall-dashboard/school.js"></script>'
    loader = (
        "document.write(" + json.dumps(head)
        + " + (document.currentScript.hasAttribute('data-school') ? " + json.dumps(school)
        + " : '') + " + json.dumps("</head>" + tail) + ");\n"
    )
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "revision.txt").write_bytes(revision.encode("ascii"))
    (dest / "wall.js").write_bytes(loader.encode("ascii"))
    for name, data in scripts.items():
        (dest / name).write_bytes(data)
    print("EvaWall/" + revision)


if __name__ == "__main__":
    build(Path(sys.argv[1]))

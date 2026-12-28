"""Generate an offline, searchable map. Run from the repository root with Python 3.12."""
import ast
from collections import defaultdict
import json
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from tools.check_codebase_hygiene import ENTRYPOINTS, _imports, _module

# One primary concern for navigation, never a package boundary or a removal decision.
AREAS = {
    "Spraak": "speech voice speaker pcm audio wake wyoming microphone enroll silero biometric",
    "Beeld": "camera photo face vision image",
    "Geheugen": "memory hindsight recall retention knowledge reflection dream consolidation projection",
    "Persoonlijkheid": "identity persona character preference human_understanding person_directory people",
    "Continuïteit": "history continuity journal receipt timeline episode context recovery resume",
    "Initiatief": "initiative heartbeat proactive observation sensory presence room free_will interest",
    "Achtergrond": "work task schedul cron durable queue outbox automation lease background",
    "Installatie": "install setup wizard release migration update maintenance repair appliance_database",
    "Uitbreidingen": "mcp plugin skill addon module_registry capability",
    "Koppelingen": "connector provider telegram whatsapp agentmail calendar home_assistant vault oauth",
    "Tekst en model": "model token text relevance tool_ vocabulary selection dialogue_render",
    "Scherm": "dashboard wall_ pocket screen display stage browser webapp",
    "Toegang": "policy permission auth consent credential privacy guest session",
    "Zelfontwikkeling": "aide2 development improvement learning evaluation component_ practice",
}


def area(path):
    label = path.stem + " " + path.parent.name
    return next((name for name, keys in AREAS.items() if any(k in label for k in keys.split())), "Kern")


def graph(files):
    paths = sorted(files)
    indices = {path: i for i, path in enumerate(paths)}
    modules = {_module(str(p)): p for p in paths if p.suffix == ".py"}
    native = defaultdict(set)
    data = []
    edges = set()

    def link(source, target, reason):
        if target in indices and target != source:
            edges.add((indices[source], indices[target], reason))

    for path in paths:
        text = files[path]
        names = re.findall(r'(?m)^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|def|class|struct)\s+(\w+)', text)
        key = _module(str(path)) if path.suffix == ".py" else path.name
        data.append([str(path), area(path), len(text.splitlines()), key in ENTRYPOINTS or key == "main.rs",
                     " ".join(dict.fromkeys(names))])
        if path.suffix == ".rs":
            for name in re.findall(r'#\[py(?:function|class)[^\]]*\]\s*(?:#\[[^\]]+\]\s*)*(?:pub(?:\([^)]*\))?\s+)?(?:fn|struct)\s+(\w+)', text):
                native[name].add(path)
            for name in re.findall(r'"(eva(?:\.\w+)+)"', text):
                link(path, modules.get(name), "Rust → Python · modulenaam")
            for name in re.findall(r'#\[path\s*=\s*"([^"]+)"\]', text):
                link(path, (path.parent / name).resolve().relative_to(Path.cwd()), "Rust · path")
            folder = path.parent if key in {"lib.rs", "main.rs", "mod.rs"} else path.with_suffix("")
            for name in re.findall(r'\bmod\s+(\w+)\s*;', text):
                link(path, folder / (name + ".rs"), "Rust · mod")
                link(path, folder / name / "mod.rs", "Rust · mod")
            for name in re.findall(r'\b(?:crate|super)::(\w+)', text):
                link(path, Path(*path.parts[:3]) / (name + ".rs"), "Rust · crate")
            for name in re.findall(r'(?<![:\w])(\w+)::[a-z_]\w*\(', text):
                link(path, Path(*path.parts[:3]) / (name + ".rs"), "Rust · modulenaam (kandidaat)")
    for name, path in modules.items():
        text = files[path]
        for target in _imports(text.encode(), name, is_package=path.name == "__init__.py"):
            link(path, modules.get(target), "Python · import")
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                candidates = native.get(node.func.attr, ())
                if len(candidates) == 1:
                    link(path, next(iter(candidates)), "PyO3 · " + node.func.attr + " (kandidaat)")
    return data, sorted(edges)


def main():
    paths = subprocess.check_output(["git", "ls-files", "-z", "--", "src/eva/*.py", "native/*/src/*.rs"], text=True)
    files = {Path(p): Path(p).read_text(encoding="utf-8-sig") for p in paths.split("\0") if p and Path(p).is_file()}
    data, edges = graph(files)
    version = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    dirty = bool(subprocess.check_output(["git", "status", "--porcelain", "--", "src/eva", "native"]))
    payload = json.dumps([version, dirty, data, edges], ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    template = Path(__file__).with_suffix(".html").read_text()
    dest = Path(sys.argv[1])
    if dest.resolve().is_relative_to(Path.cwd().resolve()):
        raise SystemExit("Kies een uitvoerbestand buiten de bronmap.")
    dest.write_text(template.replace("/*DATA*/", payload), encoding="utf-8")
    print(len(data), "files,", len(edges), "links,", len(set((a, b) for a, b, _ in edges)), "pairs")


if __name__ == "__main__":
    main()

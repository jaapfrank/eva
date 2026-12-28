"""Generate an offline, searchable map. Run from the repository root with Python 3.12."""
import ast
import hashlib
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


def section(path):
    name = str(path)
    if name.startswith(("development/archive/", "development/reviews/", "development/evidence/")):
        return "Archief en bewijs"
    if name.startswith("development/tests/") or path.name.startswith("test_"):
        return "Tests"
    if name.startswith(("src/vendor/", "src/eva/adapters/model/tokenizer_data/")):
        return "Externe bronnen"
    if name.startswith(("deploy/", ".github/")) or path.suffix == ".cmd" or path.parent == Path("."):
        return "Installatie en beheer"
    if name.startswith(("src/eva/", "native/")):
        return "Eva"
    if name.startswith("src/"):
        return "Overige broncode"
    return "Ontwikkeling"


def module_name(path):
    name = str(path).removeprefix("development/")
    return _module(name)


def graph(files):
    paths = sorted(files)
    indices = {path: i for i, path in enumerate(paths)}
    modules = {module_name(p): p for p in paths if p.suffix == ".py" and files[p]}
    bodies = defaultdict(list)
    tables = defaultdict(set)
    features = defaultdict(list)
    issues = []
    native = defaultdict(set)
    # A #[pyfunction] may be a private callback (notably execute and ask).
    exported = {name for path, text in files.items() if path.suffix == ".rs"
                for name in re.findall(r"\.add_(?:function\(\s*wrap_pyfunction!\(\s*|class::<)(?:\w+::)*(\w+)", text)}
    data = []
    edges = set()

    def link(source, target, reason):
        if target in indices and target != source:
            edges.add((indices[source], indices[target], reason))

    for path in paths:
        text = files[path]
        names = re.findall(r'(?m)^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|def|class|struct)\s+(\w+)', text)
        key = module_name(path) if path.suffix == ".py" else path.name
        data.append([str(path), area(path), len(text.splitlines()), key in ENTRYPOINTS or key == "main.rs",
                     " ".join(dict.fromkeys(names)), section(path), features[path], [], []])
        if path.suffix == ".py":
            for table in re.findall(r"""\b(?:sa\.)?Table\(\s*["']([a-zA-Z0-9_]+)["']""", text):
                tables[table].add(path)
                features[path].append(["Tabel", table])
            if path.name == "catalog_generated.py":
                for table in sorted(set(re.findall(r'"table":"eva_\w+\.(\w+)"', text))):
                    tables[table].add(path)
                    features[path].append(["Tabel", table])
        if path.name == "Cargo.toml":
            link(path, path.parent / "Cargo.lock", "Rust · afhankelijkheden")
            for name in ("main.rs","lib.rs"):
                link(path, path.parent / "src" / name, "Rust · ingang")
        if path.suffix == ".rs":
            for name in re.findall(r'#\[py(?:function|class)[^\]]*\]\s*(?:#\[[^\]]+\]\s*)*(?:pub(?:\([^)]*\))?\s+)?(?:fn|struct)\s+(\w+)', text):
                if name in exported:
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
        try:
            tree = ast.parse(text)
            targets = _imports(text.encode(), name, is_package=path.name == "__init__.py")
        except (SyntaxError, ValueError, ImportError) as error:
            issues.append([str(path), type(error).__name__])
            continue
        for target in targets:
            link(path, modules.get(target), "Python · import")
            if target not in modules and "." not in target:
                link(path, path.parent / (target + ".py"), "Python · lokaal (kandidaat)")
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (node.end_lineno or 0) - node.lineno >= 9:
                digest = hashlib.sha256(ast.dump(node).encode()).digest()
                bodies[digest].append((indices[path], node.name, node.lineno))
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                literal = node.value
                if len(literal) < 200 and literal.endswith((".py", ".rs", ".sh", ".json", ".html")):
                    for base in (Path("."), Path("src/eva"), path.parent):
                        link(path, base / literal, "Bestand · letterlijk pad")
                if literal.startswith("eva.") and literal in modules:
                    link(path, modules[literal], "Python · modulenaam (kandidaat)")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                receiver = ast.unparse(node.func.value)
                if receiver in {"self", "self.runtime", "self._runtime", "self._service", "conn", "session"}:
                    continue
                candidates = native.get(node.func.attr, ())
                if len(candidates) == 1:
                    link(path, next(iter(candidates)), "PyO3 · " + node.func.attr + " (kandidaat)")
    for members in bodies.values():
        if len(members) > 1:
            for i, symbol, line in members:
                data[i][8].append([symbol, line, [j for j, _, _ in members if j != i]])
    for path, text in files.items():
        if path.suffix not in {".py", ".rs", ".sql"}:
            continue
        for table in set(re.findall(r"\b[a-z][a-z_]{4,}\b", text)).intersection(tables):
            for target in tables[table]:
                if "_" in table or re.search(rf"[.\"']{table}\b", text):
                    link(path, target, "Tabel · " + table + " (kandidaat)")
    return data, edges, issues


def reviewed_edges(paths, lines):
    indices = {str(path): i for i, path in enumerate(sorted(paths))}
    for line in lines:
        source, target, reason = line.split("\t")
        if source not in indices or target not in indices:
            raise ValueError(f"Controleer de koppeling {source} → {target}")
        yield indices[source], indices[target], "Nagekeken · " + reason


def main():
    sys.path.insert(0, str(Path.cwd()))
    from development.tools.map_capabilities import collect as capabilities
    from development.tools.map_clients import collect as clients
    from development.tools.map_services import collect as services

    root = Path.cwd()
    tracked = subprocess.check_output(["git", "ls-files", "-z"], text=True).split("\0")
    paths = {p for p in tracked if p and Path(p).is_file() and not Path(p).is_symlink()}
    contents = {}
    copies = defaultdict(list)
    lines = {}
    for path in sorted(map(Path, paths)):
        raw = path.read_bytes()
        if raw:
            copies[hashlib.sha256(raw).digest()].append(str(path))
        binary = b"\0" in raw[:4096]
        lines[path] = 0 if binary else raw.count(b"\n") + int(bool(raw) and not raw.endswith(b"\n"))
        # Preserve archival paths and exact copies without interpreting outdated code as runtime.
        contents[path] = (raw.decode("utf-8-sig", "replace")
                          if not binary and (section(path) not in {"Archief en bewijs", "Externe bronnen"}
                               or "experiments/native-duplex-v1/" in str(path))
                          and path.suffix in {".py", ".rs", ".sql", ".js", ".jsx", ".go", ".java", ".sh", ".ps1", ".toml"}
                          else "")
    data, edges, issues = graph(contents)
    indices = {row[0]: i for i, row in enumerate(data)}
    for path, count in lines.items():
        data[indices[str(path)]][2] = count
    for identical in copies.values():
        if len(identical) > 1:
            for name in identical:
                data[indices[name]][7] = [indices[other] for other in identical if other != name]
    checks = Path(__file__).with_name("component_links.tsv").read_text().splitlines()
    edges.update(reviewed_edges(contents, checks))
    missing: set[tuple[str, str]] = set()
    for records in (clients(root, paths), services(root, paths, missing=missing)):
        for source, target, reason in records:
            if source != target:
                edges.add((indices[source], indices[target], reason))
    for source, name in sorted(missing):
        data[indices[source]][6].append(["Ontbrekende module", name])
    for path, kind, name in capabilities(root, paths):
        data[indices[path]][6].append([kind, name])
    version = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    dirty = bool(subprocess.check_output(["git", "status", "--porcelain"]))
    payload = json.dumps([version, dirty, data, sorted(edges), issues], ensure_ascii=False,
                         separators=(",", ":")).replace("<", "\\u003c")
    template = Path(__file__).with_suffix(".html").read_text()
    dest = Path(sys.argv[1])
    if dest.resolve().is_relative_to(root.resolve()):
        raise SystemExit("Kies een uitvoerbestand buiten de bronmap.")
    dest.write_text(template.replace("/*DATA*/", payload), encoding="utf-8")
    print(len(data), "files,", len(edges), "links,", len(set((a, b) for a, b, _ in edges)), "pairs,", len(issues), "parse errors")
    for path, error in issues:
        print(path, error)


if __name__ == "__main__":
    main()

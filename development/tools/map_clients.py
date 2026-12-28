"""Static browser, embedded UI, Android and voice links. Never execute source files."""
from __future__ import annotations

import ast
import posixpath
import re
from collections import defaultdict
from pathlib import Path

_WEB = {".js", ".jsx", ".cjs", ".mjs", ".ts", ".tsx", ".html", ".css", ".vue"}
_ASSETS = _WEB | {".wasm", ".glb", ".svg", ".jpg", ".jpeg", ".png", ".wav", ".woff2", ".webp", ".ico"}
_PATH = re.compile(r"""['"\x60]((?:\$\{[\w.]+\})?/(?!/)[\w./{}$:%~-]*(?:\([^'"\x60\n]{0,80}\)\}[\w./{}$:%~-]*)?)""")
_BASE = re.compile(r"""\b(?:const|let|var|final String)\s+(\w+)\s*=\s*['"\x60](/[\w./-]+)['"\x60]""")
_JOIN = re.compile(r"""\b(\w+)\s*\+\s*['"\x60](/[\w./-]*)['"\x60]""")
_FILE = re.compile(
    r"""(?:['"\x60]|url\(\s*)((?:[\w./{}$@-]+/)?[\w.-]+\.(?:"""
    + "|".join(sorted(ext[1:] for ext in _ASSETS))
    + r"""))(?=['"\x60?#)])""", re.I)
_IMPORT = re.compile(r"""(?:\bfrom\s*|\b(?:import|require)\s*\(?\s*)['"](\.{1,2}/[\w./-]+)['"]""")
_GLOBAL = re.compile(r"\b(?:window|globalThis)\.([A-Za-z_$][\w$]{2,80})")
_EXPORT = re.compile(_GLOBAL.pattern + r"\s*=(?!=)")
_BRIDGE = re.compile(r'addJavascriptInterface\([^;\n]{0,180},\s*"(\w+)"')
_SLOT = re.compile(r"\{[\w:]+\}")
_CLIENT = re.compile(r"<(?:script|html|link|video)\b|\b(?:fetch|WebSocket|EventSource|HTMLResponse|FileResponse|send_file)\s*\(|window\.|/internal/|[.](?:js|html|css)\b", re.I)
_ROUTE = re.compile(r"@\w+\.(?:get|post|patch|put|delete|head|websocket|route)\s*\(|\.add_(?:get|post|put|delete|websocket|api_route)\(")
_CONST = re.compile(r"""^\s*([A-Z_]\w*)\s*(?::\s*str\s*)?=\s*['"](/[\w./{}:-]+)['"]""", re.M)


def _literal(node, names):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _literal(node.left, names), _literal(node.right, names)
        if left is not None and right is not None and len(left) + len(right) < 512:
            return left + right
    if isinstance(node, ast.JoinedStr):
        return "".join(_literal(n.value if isinstance(n, ast.FormattedValue) else n, names)
                       or "{value}" for n in node.values)
    return None


def _routes(source, names):
    """Resolve decorator paths without importing or evaluating service modules."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return
    names = names.copy()
    for stmt in tree.body:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            value = _literal(stmt.value, names)
            for target in targets:
                if isinstance(target, ast.Name) and value is not None and len(value) < 512:
                    names[target.id] = value
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        method = node.func.attr
        owner = getattr(node.func.value, "id", "")
        if not method.startswith("add_") and owner not in {"app", "api", "router", "routes", "server"}:
            continue
        method = method.removeprefix("add_")
        if method not in {"get", "post", "put", "patch", "delete", "head", "route", "websocket", "api_route"}:
            continue
        arg = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "path"), None)
        route = _literal(arg, names)
        if route and re.fullmatch(r"/[\w./{}:-]{1,220}", route):
            yield route, method.upper()


def _references(source):
    """Find literal URLs, path templates and common JavaScript base + path forms."""
    bases = dict(_BASE.findall(source))
    for name, suffix in _JOIN.findall(source):
        if name in bases:
            yield bases[name].rstrip("/") + suffix, True
    for match in _PATH.finditer(source):
        path = match[1]
        if path.startswith("$"):
            name, path = path[2:].split("}", 1)
            path = bases.get(name, "").rstrip("/") + path
        dynamic = "{" in path
        path = re.sub(r"\$?\{[^}]*\}", "{value}", path)
        if path.endswith("/") and re.match(r"""['"\x60]\s*\+""", source[match.end():match.end()+30]):
            path += "{value}"
            dynamic = True
        if len(path) > 1:
            yield path, dynamic


def collect(root: Path, paths: set[str]) -> list[list[str]]:
    """Return deterministic directed links using only paths in the supplied inventory."""
    root = root.resolve()
    sources, links = {}, set()
    filenames, constants, exports, classes = (defaultdict(set) for _ in range(4))
    routes = defaultdict(set)
    bridges = defaultdict(set)
    for path in sorted(paths):
        file = root / path
        ext = file.suffix.lower()
        if path.startswith("development/archive/") or ".." in file.parts or Path(path).is_absolute():
            continue
        if ext not in _ASSETS | {".py", ".java", ".kt", ".go", ".rs"}:
            continue
        if file.is_symlink() or not file.resolve().is_relative_to(root) or not file.is_file():
            continue
        if ext in _ASSETS:
            filenames[file.name].add(path)
            if ext not in _WEB:
                continue
        text = file.read_text(encoding="utf-8-sig", errors="replace")
        if ext == ".py":
            for name, value in _CONST.findall(text):
                constants[name].add(value)
            if not (_CLIENT.search(text) or _ROUTE.search(text) or "voice_service/" in path):
                continue
        if ext in {".java", ".kt"}:
            classes[file.stem].add(path)
        if "/tests/" not in path and ".test." not in path and not file.name.startswith("test_"):
            for name in _BRIDGE.findall(text):
                bridges[name].add(path)
            for name in _EXPORT.findall(text):
                exports[name].add(path)
            for route in re.findall(r"""\bmiddlewares\.use\(['"](/[\w/-]+)['"]""", text):
                routes[route].add((path, "HTTP"))
        sources[path] = text

    def add(src, dst, reason):
        if src != dst and src in paths and dst in paths:
            links.add((src, dst, reason))

    exports.update(bridges)
    names = {k: next(iter(v)) for k, v in constants.items() if len(v) == 1}
    for path, text in sources.items():
        if path.endswith(".py") and "/tests/" not in path and not Path(path).name.startswith("test_") and _ROUTE.search(text):
            for route, method in _routes(text, names):
                routes[route].add((path, method))

    dynamic = []
    for route in sorted(routes):
        if _SLOT.search(route):
            parts = re.split(r"(\{[\w:]+\})", route)
            pattern = "".join((".+" if part.endswith(":path}") else "[^/]+")
                              if _SLOT.fullmatch(part) else re.escape(part) for part in parts)
            dynamic.append((parts[0], re.compile(pattern), route))

    for path, text in sources.items():
        directory = posixpath.dirname(path)
        if path.endswith((".java", ".kt")):
            for name in set(re.findall(r"\b[A-Z]\w+\b", text)) & classes.keys():
                for dst in classes[name]:
                    if posixpath.dirname(dst).split("/java/")[-1] == directory.split("/java/")[-1]:
                        add(path, dst, "Android · " + name + " (kandidaat)")
        for name in set(_GLOBAL.findall(text)) & exports.keys():
            if len(exports[name]) == 1:
                add(path, next(iter(exports[name])), "WebView · window." + name + " (kandidaat)")
        imports = set(_IMPORT.findall(text))
        for spec in imports:
            base = posixpath.normpath(posixpath.join(directory, spec))
            for suffix in ("", ".js", ".jsx", ".ts", ".tsx", ".mjs", "/index.js"):
                if base + suffix in sources:
                    add(path, base + suffix, "JS · import")
                    break
        for spec in set(_FILE.findall(text)) - imports:
            basename = posixpath.basename(spec)
            targets = filenames.get(basename, set())
            relative = posixpath.normpath(posixpath.join(directory, spec.lstrip("/")))
            if relative in targets:
                add(path, relative, "UI · bestandspad")
            elif len(targets) == 1:
                add(path, next(iter(targets)), "UI · bestandsnaam (kandidaat)")
        server_literal = path.endswith((".py", ".rs", ".go")) and not re.search(
            r"fetch\(|WebSocket\(|EventSource\(|<script", text)
        for url, guess in set(_references(text)):
            candidates = [url] if url in routes else [
                route for prefix, regex, route in dynamic if url.startswith(prefix) and regex.fullmatch(url)]
            # Prefer a concrete parameter route over a generic proxy catch-all.
            if any(":path}" not in r for r in candidates):
                candidates = [r for r in candidates if ":path}" not in r]
            for route in candidates:
                if any(provider == path for provider, _ in routes[route]):
                    continue
                for target, method in routes[route]:
                    uncertain = guess or route != url or len(routes[route]) > 1 or server_literal
                    add(path, target, f"API · {method} {route}" + (" (kandidaat)" if uncertain else ""))
    return [list(edge) for edge in sorted(links)]

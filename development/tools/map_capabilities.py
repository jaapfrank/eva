"""Inventory declarations without importing Eva, loading settings or calling services.

Each row describes source evidence, never runtime permission or availability.
Only protocol identifiers and literal route templates are retained. For providers
whose catalog is supplied at runtime we report the registration point separately.
"""
from __future__ import annotations

import ast
from pathlib import Path
import re

_DESCRIPTOR = {"ConversationToolDescriptor": ("Gesprekstool", "name"),
               "ActionToolDescriptor": ("Actietool", "operation"),
               "ModuleCatalogItem": ("Module", "module_id"),
               "AuthorityChannelModuleAdapter": ("Kanaal", "module_id"),
               "ProviderModuleAdapter": ("Module", "module_id")}
_HTTP = {"get", "post", "put", "patch", "options", "delete", "head", "websocket", "api_route", "route"}
_ID = re.compile(r"[a-zA-Z][a-zA-Z0-9._:-]{0,119}")
_ROUTE = re.compile(r"/[a-zA-Z0-9._:{}/*-]*")
_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)


def _name(node):
    return getattr(node, "id", getattr(node, "attr", ""))


def _arg(call, key):
    return next((k.value for k in call.keywords if k.arg == key), call.args[0] if call.args else None)


def _values(node, env):
    """Conservative literal union, including optional branches and starred tuples."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.Name):
        return env.get(node.id, [])
    if isinstance(node, ast.Attribute) and node.attr == "name":
        return _values(node.value, env)
    if isinstance(node, ast.Starred):
        return _values(node.value, env)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
        nodes = node.keys if isinstance(node, ast.Dict) else node.elts
        return [item for child in nodes for item in _values(child, env)]
    if isinstance(node, ast.IfExp):
        return _values(node.body, env) + _values(node.orelse, env)
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.BitOr)):
        left, right = _values(node.left, env), _values(node.right, env)
        if isinstance(node.op, ast.Add) and len(left) == len(right) == 1 and left[0].startswith("/"):
            return [left[0] + right[0]]
        return left + right
    if isinstance(node, ast.Call):
        key = _name(node.func)
        if key in _DESCRIPTOR:
            return _values(_arg(node, _DESCRIPTOR[key][1]), env)
        if key in {"tuple", "list", "set", "frozenset", "sorted"} and node.args:
            return _values(node.args[0], env)
    if isinstance(node, (ast.GeneratorExp, ast.ListComp)) and len(node.generators) == 1:
        gen = node.generators[0]
        if _name(gen.target) and _name(gen.target) == _name(node.elt):
            return _values(gen.iter, env)
    return []


def collect(root: Path, paths: set[str]) -> list[list[str]]:
    """Return stable [project path, category, identifier] rows for the selected sources."""
    found = set()
    for path in sorted(map(str, paths)):
        if not path.startswith(("src/eva/", "native/")) or ".." in Path(path).parts:
            continue
        if not path.endswith((".py", ".rs")) or not (root / path).is_file():
            continue
        text = (root / path).read_text(encoding="utf-8-sig")

        def add(kind, names):
            for name in names:
                if _ID.fullmatch(name):
                    found.add((path, kind, name))

        if path.endswith(".rs"):
            add("Rust-koppeling", re.findall(r"wrap_pyfunction!\(\s*(?:\w+::)*(\w+)\s*,", text))
            continue
        tree = ast.parse(text, filename=path)
        env = {}
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("eva."):
                module = "src/" + node.module.replace(".", "/") + ".py"
                for alias in node.names:
                    if alias.name.endswith(("_PATH", "_PREFIX", "_ACTION")) and (root / module).is_file():
                        raw = (root / module).read_text(encoding="utf-8-sig")
                        match = re.search(rf'''(?m)^{alias.name}\s*=\s*["']([\w./:-]+)["']''', raw)
                        if match:
                            env[alias.asname or alias.name] = [match[1]]
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                target = node.targets[0] if isinstance(node, ast.Assign) else node.target
                if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                    for key, value in zip(target.elts, node.value.elts):
                        if _name(key).isupper():
                            env[_name(key)] = _values(value, env)
                name = _name(target)
                if name.isupper():
                    env[name] = _values(node.value, env)
                    if name.endswith("_ACTION") or name == "_ACTION":
                        add("Actie", env[name])
                    if name.endswith("_CAPABILITIES") or name == "CODEX_SESSION":
                        add("Digitaal werk", env[name])
                    if name.endswith("_CHANNELS"):
                        add("Kanaal", env[name])
                    if name == "_INTEGRATION_CATALOG":
                        add("HA-koppeling", env[name])
                    if name == "_REGISTRY" and node.value is not None and path.endswith("/providers/bundled.py"):
                        add("Providerregistratie", [row[0] for row in ast.literal_eval(node.value)])
        if "/adapters/connectors/" in path and not path.endswith("__init__.py"):
            add("Koppeling", [Path(path).stem])
        wrappers = {fn.name for fn in tree.body if isinstance(fn, _FUNCTION)
                    and _name(fn.returns) == "ConversationToolDescriptor"}
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                if node.name.endswith("Adapter"):
                    add("Adapter", [node.name.lstrip("_")])
                if node.name.endswith("Actions"):
                    add("Actieprovider", [node.name])
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                target = node.targets[0] if isinstance(node, ast.Assign) else node.target
                key = _name(target)
                if isinstance(node, ast.AnnAssign) and "channel" in key:
                    annotation = node.annotation
                    if isinstance(annotation, ast.Subscript) and _name(annotation.value) == "Literal":
                        add("Kanaal", _values(annotation.slice, env))
                if key == "provider_id":
                    add("Provider", _values(node.value, env))
                if key == "action_names":
                    names = _values(node.value, env)
                    add("Actie", names)
                    if not names and isinstance(target, ast.Attribute):
                        add("Dynamische acties", [key])
            elif isinstance(node, _FUNCTION):
                if node.name.endswith(("_turn", "_conversation")):
                    for part in ast.walk(node):
                        if isinstance(part, ast.Constant) and isinstance(part.value, str):
                            if re.fullmatch(r"[a-z][a-z_]{1,30}:", part.value):
                                add("Kanaalprefix", [part.value])
                if node.name.startswith("_select_") and node.name.endswith("_channels"):
                    for child in ast.walk(node):
                        if isinstance(child, ast.Return):
                            add("Kanaal", _values(child.value, env))
                        if isinstance(child, ast.Call) and _name(child.func) == "append" and child.args:
                            add("Kanaal", _values(child.args[0], env))
                if node.name == "action_names" and not path.endswith("/application/conversation.py"):
                    names = [name for ret in ast.walk(node) if isinstance(ret, ast.Return)
                             for name in _values(ret.value, env)]
                    add("Actie", names)
                    if not names:
                        add("Dynamische acties", [node.name])
                for deco in node.decorator_list:
                    if isinstance(deco, ast.Call) and _name(deco.func) in _HTTP:
                        verb = _name(deco.func)
                        methods = next((_values(k.value, env) for k in deco.keywords if k.arg == "methods"), [verb])
                        for route in _values(_arg(deco, "path"), env):
                            if _ROUTE.fullmatch(route):
                                for method in methods:
                                    if method.lower() in _HTTP:
                                        found.add((path, "API", method.upper() + " " + route))
            elif isinstance(node, ast.Dict):
                fields = {k.value: v for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant)}
                if {"handler", "name", "input_schema"} <= fields.keys():
                    add("MCP-tool", _values(fields["name"], env))
                if "preset_id" in fields and "default_endpoint" in fields:
                    add("Modelprovider", _values(fields["preset_id"], env))
            elif isinstance(node, ast.Call):
                key = _name(node.func)
                if key in _DESCRIPTOR:
                    kind, param = _DESCRIPTOR[key]
                    add(kind, _values(_arg(node, param), env))
                if key in wrappers or (key == "with_required_fields" and isinstance(node.func, ast.Attribute)
                                       and _name(node.func.value) == "ConversationToolDescriptor"):
                    add("Gesprekstool", _values(_arg(node, "name"), env))
                if key in {"_tool", "tool"} and "/adapters/model/" in path:
                    add("Modeltool", _values(_arg(node, "name"), env))
                if key.startswith("add_") and key[4:] in _HTTP:
                    for route in _values(_arg(node, "path"), env):
                        if _ROUTE.fullmatch(route):
                            found.add((path, "API", key[4:].upper() + " " + route))
            elif isinstance(node, ast.arg) and "channel" in node.arg:
                annotation = node.annotation
                if isinstance(annotation, ast.Subscript) and _name(annotation.value) == "Literal":
                    add("Kanaal", _values(annotation.slice, env))
            elif isinstance(node, (ast.GeneratorExp, ast.ListComp)) and isinstance(node.elt, ast.Call):
                if _name(node.elt.func) != "ConversationToolDescriptor":
                    continue
                gen = node.generators[0]
                first = gen.target.elts[0] if isinstance(gen.target, ast.Tuple) else gen.target
                if not _name(first) or _name(first) != _name(_arg(node.elt, "name")):
                    continue
                source = gen.iter
                if isinstance(source, ast.Call):
                    if _name(source.func) == "zip" and source.args:
                        source = source.args[0]
                    elif isinstance(source.func, ast.Attribute) and source.func.attr == "items":
                        source = source.func.value
                add("Gesprekstool", _values(source, env))
    return [list(row) for row in sorted(found)]

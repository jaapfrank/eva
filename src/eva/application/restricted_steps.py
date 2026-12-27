"""Small data-only subset shared by isolated workers. Never resolve a name on a user object.

Only the operations below and host-supplied callbacks are callable. Keep the
standalone program evaluator small enough for the offline executor's 16 KiB
source limit. CPU, memory, output and RPC limits still apply in the parent.
"""
import ast
import operator as op

_BINARY = {
    ast.Add: op.add, ast.Sub: op.sub, ast.Mult: op.mul, ast.Div: op.truediv,
    ast.FloorDiv: op.floordiv, ast.Mod: op.mod, ast.Eq: op.eq, ast.NotEq: op.ne,
    ast.Lt: op.lt, ast.Gt: op.gt, ast.LtE: op.le, ast.GtE: op.ge,
    ast.Is: op.is_, ast.IsNot: op.is_not, ast.In: lambda a,b: a in b,
    ast.NotIn: lambda a,b: a not in b,
}
_UNARY = {ast.Not: op.not_, ast.USub: op.neg, ast.UAdd: op.pos}
_BASIC = {f.__name__: f for f in (
    abs, all, any, bool, dict, enumerate, float, int, len, list, max, min, range,
    round, sorted, str, sum, tuple, zip, RuntimeError, ValueError,
)}
_METHODS = {
    dict: (dict.get, dict.items, dict.keys, dict.values),
    list: (list.append, list.count),
    str: (str.encode, str.join, str.split, str.strip, str.lower, str.upper,
          str.replace, str.startswith, str.endswith),
    bytes: (bytes.decode, bytes.hex),
}

class _Return(Exception):
    pass


def run_steps(source, *, entry=None, arguments=(), keywords=None, functions=None,
              values=None, methods=None):
    """Interpret parsed operations in a fresh scope with no ambient Python namespace."""
    tree = ast.parse(source)
    library, extra = standard_operations() if entry else ({}, {})
    calls = {**_BASIC, **library, **(functions or {})}
    env = dict(values or {})
    aliases = {}
    helpers = {}
    allowed_methods = {**_METHODS, **extra, **(methods or {})}
    budget = 50000

    def imports(node):
        for alias in node.names:
            name = alias.name
            if isinstance(node, ast.ImportFrom):
                if node.level or not node.module:
                    raise ValueError("relative import")
                name = node.module + "." + name
            if not any(k == name or k.startswith(name + ".") for k in calls):
                raise ValueError("unsupported import " + name)
            aliases[alias.asname or alias.name] = name

    def assign(target, value, scope):
        if isinstance(target, ast.Name):
            scope[target.id] = value
        elif isinstance(target, (ast.List, ast.Tuple)):
            for child, item in zip(target.elts, value, strict=True):
                assign(child, item, scope)
        else:
            raise ValueError("unsupported assignment")

    def invoke(name, args, kwargs):
        if name in calls:
            return calls[name](*args, **kwargs)
        if name not in helpers:
            raise ValueError("unsupported call " + name)
        fn = helpers[name]
        spec = fn.args
        positional = [x.arg for x in spec.args]
        required = positional + [x.arg for x in spec.kwonlyargs]
        if len(args) > len(positional) or set(positional[:len(args)]) & kwargs.keys():
            raise ValueError("invalid arguments")
        bound = dict(zip(positional, args)) | kwargs
        if set(bound) != set(required):
            raise ValueError("arguments differ")
        try:
            block(fn.body, env | bound)
        except _Return as result:
            return result.args[0]

    def resolve(node, scope):
        if isinstance(node, ast.Name):
            return aliases.get(node.id, node.id), []
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name):
                key = aliases.get(node.value.id, node.value.id) + "." + node.attr
                if key in calls:
                    return key, []
            obj = expr(node.value, scope)
            for method in allowed_methods.get(type(obj), ()):
                if method.__name__ == node.attr:
                    return method, [obj]
        raise ValueError("unsupported operation")

    def expr(n, scope):
        nonlocal budget
        budget -= 1
        if budget < 0:
            raise TimeoutError("step limit")
        def read(x):
            return expr(x, scope)
        if n is None:
            return None
        match n:
            case ast.Constant():
                return n.value
            case ast.Name():
                return scope[n.id]
            case ast.Dict():
                result = {}
                for key, value in zip(n.keys, n.values):
                    if key is None:
                        result = {**result, **read(value)}
                    else:
                        item_key = read(key)
                        result[item_key] = read(value)
                return result
            case ast.List() | ast.Tuple():
                return (list if isinstance(n, ast.List) else tuple)(map(read, n.elts))
            case ast.Subscript():
                return read(n.value)[read(n.slice)]
            case ast.Slice():
                return slice(read(n.lower), read(n.upper), read(n.step))
            case ast.UnaryOp():
                return _UNARY[type(n.op)](read(n.operand))
            case ast.BinOp():
                return _BINARY[type(n.op)](read(n.left), read(n.right))
            case ast.Compare():
                left = read(n.left)
                for operator, right in zip(n.ops, n.comparators):
                    value = read(right)
                    if not _BINARY[type(operator)](left, value):
                        return False
                    left = value
                return True
            case ast.BoolOp():
                for child in n.values:
                    result = read(child)
                    if bool(result) == isinstance(n.op, ast.Or):
                        break
                return result
            case ast.IfExp():
                return read(n.body if read(n.test) else n.orelse)
            case ast.JoinedStr():
                return "".join(map(read, n.values))
            case ast.FormattedValue(conversion=-1):
                return format(read(n.value), read(n.format_spec) or "")
            case ast.ListComp(generators=[gen]) if not gen.is_async:
                out = []
                for item in read(gen.iter):
                    local = scope.copy()
                    assign(gen.target, item, local)
                    if all(expr(test, local) for test in gen.ifs):
                        out.append(expr(n.elt, local))
                return out
            case ast.Call(func=ast.Name(id="isinstance"), args=[value, types], keywords=[]) if entry:
                return isinstance(read(value), _instance_types(types))
            case ast.Call():
                name, args = resolve(n.func, scope)
                args.extend(map(read, n.args))
                kwargs = {}
                for kw in n.keywords:
                    additions = {kw.arg: read(kw.value)} if kw.arg else read(kw.value)
                    if kwargs.keys() & additions.keys():
                        raise ValueError("duplicate keyword")
                    kwargs.update(additions)
                return invoke(name, args, kwargs) if isinstance(name, str) else name(*args, **kwargs)
        raise ValueError("unsupported expression " + type(n).__name__)

    def block(body, scope):
        nonlocal budget
        for n in body:
            budget -= 1
            if budget < 0:
                raise TimeoutError("step limit")
            match n:
                case ast.Import() | ast.ImportFrom():
                    imports(n)
                case ast.Assign(targets=[target]):
                    assign(target, expr(n.value, scope), scope)
                case ast.Expr():
                    expr(n.value, scope)
                case ast.If():
                    block(n.body if expr(n.test, scope) else n.orelse, scope)
                case ast.While(orelse=[]) if entry == "organ_probe":
                    while expr(n.test, scope):
                        block(n.body, scope)
                case ast.For(orelse=[]):
                    for item in expr(n.iter, scope):
                        assign(n.target, item, scope)
                        block(n.body, scope)
                case ast.Return() if scope is not env:
                    raise _Return(expr(n.value, scope))
                case ast.Raise(exc=ast.Call(func=ast.Name(id="RuntimeError" | "ValueError"))):
                    raise expr(n.exc, scope)
                case ast.Try(handlers=[handler], orelse=[], finalbody=[]) if entry is None:
                    if not isinstance(handler.type, ast.Name) or handler.type.id != "BaseException":
                        raise ValueError("unsupported handler")
                    try:
                        block(n.body, scope)
                    except (KeyError, ValueError, TypeError, RuntimeError):
                        block(handler.body, scope)
                case ast.Pass():
                    pass
                case _:
                    raise ValueError("unsupported statement " + type(n).__name__)

    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            spec = node.args
            if (node.decorator_list or spec.vararg or spec.kwarg or spec.defaults or
                    any(spec.kw_defaults) or spec.posonlyargs or node.name in helpers):
                raise ValueError("unsupported signature")
            helpers[node.name] = node
        elif not entry or isinstance(node, (ast.Import, ast.ImportFrom, ast.Assign)):
            block([node], env)
        elif not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Constant):
            raise ValueError("unsupported module statement")
    if entry:
        return invoke(entry, arguments, keywords or {})


def standard_operations():
    """Only these extra pure operations are available to installed extensions."""
    import base64
    import datetime
    import hashlib
    import hmac
    import json
    import math
    import re
    import statistics

    functions = {
        "json.loads": json.loads, "json.dumps": json.dumps,
        "statistics.mean": statistics.mean, "statistics.median": statistics.median,
        "re.match": re.match, "re.search": re.search, "re.fullmatch": re.fullmatch,
        "re.sub": re.sub, "re.findall": re.findall,
        "base64.b64encode": base64.b64encode, "base64.b64decode": base64.b64decode,
        "datetime.timedelta": datetime.timedelta,
        "datetime.datetime.fromisoformat": datetime.datetime.fromisoformat,
        "hashlib.sha256": hashlib.sha256, "hmac.compare_digest": hmac.compare_digest,
    }
    for fn in (math.sqrt, math.fabs, math.floor, math.ceil, math.log, math.exp,
               math.sin, math.cos, math.isfinite):
        functions["math." + fn.__name__] = fn
    digest = type(hashlib.sha256())
    methods = {
        datetime.datetime: (datetime.datetime.isoformat, datetime.datetime.timestamp),
        datetime.timedelta: (datetime.timedelta.total_seconds,),
        re.Match: (re.Match.group,), digest: (digest.hexdigest, digest.digest),
    }
    return functions, methods


def _instance_types(node):
    # A type is a literal selector here. Never expose a Python type to the program.
    allowed = {t.__name__: t for t in (bool, dict, float, int, list, str, tuple)}
    items = node.elts if isinstance(node, ast.Tuple) else [node]
    types = []
    for item in items:
        if not isinstance(item, ast.Name) or item.id not in allowed:
            raise ValueError("unsupported type selector")
        types.append(allowed[item.id])
    if not types:
        raise ValueError("empty type selector")
    return tuple(types)


def _calculate():
    """Pure trials accept data only and cannot request state or service access."""
    import json
    import sys
    request = json.loads(sys.stdin.readline())
    try:
        result = run_steps(request["source_code"], entry="run_capability",
                           arguments=(None, request.get("params") or {}))
    except (LookupError, ArithmeticError, ValueError, TypeError, AttributeError):
        print(json.dumps({"rpc": "calculation_error"}), flush=True)
        return
    if type(result) is not dict:
        raise ValueError("JSON-object vereist")
    print(json.dumps({"rpc": "result", "data": result}, allow_nan=False), flush=True)


def runner_source(*, compact=False):
    """Ship the same fixed evaluator to the offline executor, which has no Eva package."""
    from pathlib import Path
    source = Path(__file__).read_text(encoding="utf-8")
    if compact:
        return source.split("\ndef standard_operations(", 1)[0]
    return source.split("\ndef runner_source(", 1)[0]


def validate_steps(tree, entry=None):
    """Reject unsupported syntax anywhere in the program before admitting the first RPC."""
    callbacks = {
        None: {"print", "eva_tools.call", "eva_tools.call_tool"},
        "organ_probe": {"channel.request_json"},
        "run_capability": {"ctx.get_state", "ctx.set_state", "ctx.http_json"},
    }
    names = set(_BASIC) | callbacks[entry]
    methods = dict(_METHODS)
    if entry:
        library, extra = standard_operations()
        names.update(library)
        methods.update(extra)
    attributes = {fn.__name__ for group in methods.values() for fn in group}
    aliases = {}
    helpers = {}
    for statement in tree.body:
        if isinstance(statement, ast.FunctionDef):
            spec = statement.args
            if (statement.decorator_list or spec.vararg or spec.kwarg or spec.defaults or
                    any(spec.kw_defaults) or spec.posonlyargs or statement.name in helpers
                    or statement.name in names):
                raise ValueError("unsupported signature")
            helpers[statement.name] = statement
        elif entry and not (isinstance(statement, (ast.Assign, ast.Import, ast.ImportFrom))
                            or isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant)):
            raise ValueError("unsupported module statement")
    if entry:
        if entry not in helpers:
            raise ValueError("missing entry point")
        spec = helpers[entry].args
        expected = ["channel"] if entry == "organ_probe" else ["ctx", "params"]
        if [arg.arg for arg in spec.args] != expected or spec.kwonlyargs:
            raise ValueError("entry point arguments differ")
        for statement in tree.body:
            if isinstance(statement, ast.Assign):
                # No service or state access during module setup.
                ast.literal_eval(statement.value)
    allowed = (
        ast.Module, ast.FunctionDef, ast.arguments, ast.arg, ast.Assign, ast.Expr, ast.If,
        ast.Return, ast.For, ast.Pass, ast.Raise, ast.Import, ast.ImportFrom, ast.alias,
        ast.Name, ast.Load, ast.Store, ast.Constant, ast.Dict, ast.List, ast.Tuple, ast.Call,
        ast.keyword, ast.Attribute, ast.Subscript, ast.Slice, ast.UnaryOp, ast.BinOp, ast.Compare,
        ast.BoolOp, ast.And, ast.Or, ast.IfExp, ast.JoinedStr, ast.FormattedValue, ast.ListComp,
        ast.comprehension, *_BINARY, *_UNARY,
    )
    if not entry:
        allowed += (ast.Try, ast.ExceptHandler)
    if entry == "organ_probe":
        allowed += (ast.While,)
    for node in ast.walk(tree):
        if not isinstance(node, allowed):
            raise ValueError("unsupported syntax " + type(node).__name__)
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                key = alias.name
                if isinstance(node, ast.ImportFrom):
                    if node.level or not node.module:
                        raise ValueError("relative import")
                    key = node.module + "." + key
                if not any(k == key or k.startswith(key + ".") for k in names):
                    raise ValueError("unsupported import " + key)
                aliases[alias.asname or alias.name] = key
    targets = {n.func for n in ast.walk(tree) if isinstance(n, ast.Call)}
    returns = {n for fn in helpers.values() for n in ast.walk(fn) if isinstance(n, ast.Return)}
    for node in ast.walk(tree):
        match node:
            case ast.Attribute() if node not in targets:
                raise ValueError("only calls to approved methods are allowed")
            case ast.Call(func=ast.Name(id="isinstance"), args=[_, types], keywords=[]) if entry:
                _instance_types(types)
            case ast.Call(func=ast.Name(id=name)):
                if aliases.get(name, name) not in names and name not in helpers:
                    raise ValueError("unsupported function " + name)
            case ast.Call(func=ast.Attribute(value=obj, attr=attr)):
                if isinstance(obj, ast.Name) and aliases.get(obj.id, obj.id) + "." + attr in names:
                    continue
                if attr not in attributes:
                    raise ValueError("unsupported method " + attr)
            case ast.Call():
                raise ValueError("indirect call")
            case ast.FunctionDef() if node not in tree.body:
                raise ValueError("nested definition")
            case ast.Assign() if len(node.targets) != 1:
                raise ValueError("multiple assignments")
            case ast.For() | ast.While() if node.orelse:
                raise ValueError("unsupported loop-else")
            case ast.Return() if node not in returns:
                raise ValueError("return outside a function")
            case ast.Subscript(ctx=ast.Store()):
                raise ValueError("unsupported assignment")
            case ast.Try() if (len(node.handlers) != 1 or node.orelse or node.finalbody or
                               not isinstance(node.handlers[0].type, ast.Name) or
                               node.handlers[0].type.id != "BaseException"):
                raise ValueError("unsupported handler")
            case ast.FormattedValue() if node.conversion != -1:
                raise ValueError("unsupported conversion")
            case ast.ListComp() if len(node.generators) != 1 or node.generators[0].is_async:
                raise ValueError("unsupported comprehension")
            case ast.Raise():
                if not (isinstance(node.exc, ast.Call) and isinstance(node.exc.func, ast.Name)
                        and node.exc.func.id in {"ValueError", "RuntimeError"} and node.cause is None):
                    raise ValueError("unsupported exception")


def _serve(entry):
    """Fixed local worker protocol. The parent owns each RPC and all credentials."""
    import json
    import sys
    organ = entry == "organ_probe"
    if sys.platform != "win32":
        import resource
        seconds = 2 if organ else 10
        resource.setrlimit(resource.RLIMIT_CPU, (seconds, seconds))
        resource.setrlimit(resource.RLIMIT_AS, (268435456, 268435456))
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))

    if entry == "calculation":
        return _calculate()

    def rpc(name, **fields):
        print(json.dumps({"rpc": name, **fields}, allow_nan=False), flush=True)
        reply = json.loads(sys.stdin.readline())
        if "error" in reply:
            raise RuntimeError(reply["error"])
        return reply.get("data")

    request = json.loads(sys.stdin.readline())
    callbacks = {
        "channel.request_json": lambda method, path, body=None:
            rpc("request_json", method=str(method), path=str(path), body=body),
    } if organ else {
        "ctx.get_state": lambda: rpc("get_state") or {},
        "ctx.set_state": lambda s: rpc("set_state", data=s),
        "ctx.http_json": lambda method="GET", path="/", body=None, headers=None:
            rpc("http_json", method=str(method), path=str(path), body=body, headers=headers or {}),
    }
    args = (None,) if organ else (None, request.get("params") or {})
    try:
        result = run_steps(request["source_code"], entry=entry, arguments=args, functions=callbacks)
    except TimeoutError:
        print(json.dumps({"rpc": "step_limit"}), flush=True)
        return
    if type(result) is not dict:
        raise ValueError("JSON-object vereist")
    print(json.dumps({"rpc": "result", "data": result}, allow_nan=False), flush=True)


if __name__ == "__main__":
    import sys
    if sys.argv[1:] not in (["organ_probe"], ["run_capability"], ["calculation"]):
        raise SystemExit("unknown operation")
    _serve(sys.argv[1])

"""Isolated interpreter shared by trials and fresh skill runs."""


class SkillCalculationError(RuntimeError):
    """The offline function itself failed on the given input. Carries no values."""


_START = """
import builtins, importlib, json, sys
try:
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024, 256 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
except Exception:
    pass
_ALLOWED = {"json","math","re","base64","binascii","hashlib","hmac","datetime","csv","io","statistics","struct","decimal","collections","itertools","urllib.parse","xml.etree.ElementTree","zipfile","zlib"}
def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level != 0 or (name not in _ALLOWED and name.split(".")[0] not in _ALLOWED):
        raise ImportError(f"Import niet toegestaan: {name}")
    return importlib.import_module(name)
class _Ctx:
    def _rpc(self, p):
        sys.stdout.write(json.dumps(p, allow_nan=False) + "\\n"); sys.stdout.flush()
        r = json.loads(sys.stdin.readline())
        if "error" in r: raise RuntimeError(r["error"])
        return r.get("data")
    def get_state(self): return self._rpc({"rpc": "get_state"}) or {}
    def set_state(self, s): return self._rpc({"rpc": "set_state", "data": s})
    def http_json(self, method="GET", path="/", body=None, headers=None):
        return self._rpc({"rpc": "http_json", "method": str(method), "path": str(path), "body": body, "headers": headers or {}})
init = json.loads(sys.stdin.readline())
safe_b = {k: getattr(builtins, k) for k in ("abs","all","any","ascii","bin","bool","bytes","bytearray","callable","chr","complex","dict","divmod","enumerate","Exception","filter","float","frozenset","hex","int","isinstance","issubclass","iter","KeyError","len","list","map","max","min","next","oct","ord","pow","range","repr","reversed","round","RuntimeError","set","slice","sorted","str","sum","tuple","ValueError","zip") if hasattr(builtins, k)}
safe_b["__import__"] = _safe_import
ns = {"__builtins__": safe_b}
exec(compile(init["source_code"], "<eva_capability>", "exec"), ns, ns)
fn = ns.get("run_capability")
if not callable(fn): raise ValueError("Definieer `def run_capability(ctx, params):`")
"""
_CALL = 'res = fn(_Ctx(), init.get("params") or {})'
_END = """
if not isinstance(res, dict): raise ValueError("run_capability moet een dict teruggeven")
sys.stdout.write(json.dumps({"rpc": "result", "data": res}, allow_nan=False) + "\\n"); sys.stdout.flush()
"""


# Keep the original stateful/service runner unchanged. Only the pure runner can
# signal that control reached the calculation and a data-dependent error occurred.
_ISOLATED_CAPABILITY_RUNNER = _START + _CALL + _END
_ISOLATED_CALCULATION_RUNNER = _START + """try:
    """ + _CALL + """
except (LookupError, ArithmeticError, ValueError, TypeError, AttributeError):
    sys.stdout.write(json.dumps({"rpc": "calculation_error"}) + "\\n")
    sys.stdout.flush()
    raise SystemExit(0) from None
except Exception:
    raise SystemExit(1) from None
""" + _END

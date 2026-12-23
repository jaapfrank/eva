"""One-shot adapter for a paired, pinned WSL systemd installation."""
import ast
import grp
import pwd
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

from eva.contracts.canonical_json import canonical_sha256
from eva.operations.component_release_import import load_object
from eva.operations.reviewed_component_application import _save
from eva.operations.runtime_repair_development import _TERMINAL
from eva.operations.runtime_repair_systemd import SystemdRepair
from eva.operations.runtime_repair_target import repairable_source

_BASE = Path("/var/lib/eva-repair")
_LAYERS = Path("/etc/eva2")
_ROLES = ("core", "worker")
_UNITS = {"core": "eva2-local-core", "worker": "eva2-local-worker", "wizard": "eva2-appliance-wizard"}
_ROOT = Path("/opt/eva2")
_RPC = """
import json, sys
from eva.bootstrap import runtime_repair_wsl as portal
request = json.load(sys.stdin)
if request is None:
    result = portal.collect()
elif 'document' in request:
    from eva.operations.local_repair_assessment import read_output
    with portal.host._context(None, None, None) as (authority, *_):
        result = read_output(authority, request['document'])
else:
    result = portal.call(**request)
print(json.dumps(result))
"""
_DATABASE = """
import json, os, psycopg
from pathlib import Path
dsn = Path(os.environ["EVA_DATABASE_DSN_FILE"]).read_text().strip().replace("postgresql+psycopg://","postgresql://")
with psycopg.connect(dsn,options="-c default_transaction_read_only=on -c row_security=off -c statement_timeout=3000",connect_timeout=3) as db:
"""
_PENDING = _DATABASE + """
    print(json.dumps(db.execute("SELECT EXISTS (SELECT 1 FROM eva_core.operational_checkpoints "
                                "WHERE phase='repair_investigating' AND status='waiting_for_proof')"
                                ).fetchone()[0]))
"""
_IDLE = _DATABASE + """
    counts=db.execute('''select
 (select count(*) from eva_core.attention_items where lease_expires_at>now()),
 (select count(*) from eva_core.delegated_work_runs where lease_expires_at>now() or (deadline>now() and completed_at is null) or state not in ('needs_help','succeeded','verified','stopped','failed','ambiguous')),
 (select count(*) from eva_core.ingress_requests where claim_expires_at>now()),
 (select count(*) from eva_core.messages where created_at>now()-interval '120 seconds'),
 (select count(*) from eva_core.model_attempts where updated_at>now()-interval '90 seconds' or credential_grant_deadline>now() and response_sha256 is null),
 (select count(*) from eva_effects.circuit_breakers where probe_lease_expires_at>now())''').fetchone()
    print(json.dumps(bool(counts and not any(counts))))
"""


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _cmd(*args: str) -> str:
    return subprocess.run(args, check=True, capture_output=True, timeout=100, text=True).stdout.strip()


def _pid(role: str) -> str:
    value = _cmd("systemctl", "show", "-p", "MainPID", "--value", _UNITS[role])
    if not value.isdecimal() or int(value) <= 1:
        raise RuntimeError("service unavailable")
    return value


def _env(role: str) -> dict[str, str]:
    return dict(item.split("=", 1) for item in Path("/proc", _pid(role), "environ").read_text().split("\0") if item)


def _config(role: str) -> Path:
    return Path("/etc/systemd/system", _UNITS[role] + ".service.d", "99-z-eva-living.conf")


def _trusted(path: Path) -> None:
    if path.resolve(strict=True) != path or path.stat().st_uid or path.stat().st_mode & 0o022:
        raise ValueError("untrusted installation")


def _write(path: Path, data: bytes) -> None:
    _trusted(path.parent)
    _trusted(path)
    fd, name = tempfile.mkstemp(dir=path.parent)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(fd, path.stat().st_mode & 0o777)
        stream.write(data)
        stream.flush()
        os.fsync(fd)
    os.replace(name, path)


def _safe_delta(name: str, original: bytes, updated: bytes) -> None:
    # Automatic WSL rollout is limited to local data handling in existing functions.
    if (not repairable_source(name) or not name.startswith(("application/", "providers/", "domain/",
                                                             "adapters/connectors/"))
            or re.search("auth|secret|vault|token|key|approv|priv|permi|policy|grant|access|guest|admin|role|"
                         "security|identity|audience|owner|credential|storage|memory|database|schema|migration|"
                         "eval|repair|test|voice|speech|budget|cost|payment|__init__|mandate|guard|consent", name, re.I)):
        raise ValueError("protected source")
    from eva.operations.hermes_working_memory import _contains_raw_secret
    if (updated.decode("utf8") != ast_source(updated) or _contains_raw_secret(updated.decode())
            or re.search("biometric|gateway|session|visible|binding|readback|contract|evidence|receipt|proof|verif|"
                         "check|monitor|compliance|signature|billing|"
                         "judge|policy|review|delegat|approval|safety|isolat|grant|audit|runtime", name, re.I)):
        raise ValueError("protected source or sensitive content")
    before, after = ast.parse(original), ast.parse(updated)
    # The only automatic edits are missing-input guards around existing data
    # conversions. Normalize the proposed guard back to the original subtree.
    matches = 0

    def plain(node):
        return isinstance(node, ast.Constant) and node.value in ("", None)

    def conversion(node, variable):
        return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == variable
                and node.func.attr in {"strip", "lower", "upper", "casefold", "replace",
                                       "split", "get", "isoformat", "strftime"}
                and not node.keywords and all(isinstance(a, ast.Constant) for a in node.args))

    class Guard(ast.NodeTransformer):
        def visit_IfExp(self, node):
            nonlocal matches
            test = node.test
            if (isinstance(test, ast.Compare) and isinstance(test.left, ast.Name)
                    and len(test.ops) == 1 and isinstance(test.ops[0], ast.Is)
                    and isinstance(test.comparators[0], ast.Constant)
                    and test.comparators[0].value is None and plain(node.body)
                    and conversion(node.orelse, test.left.id)):
                matches += 1
                return node.orelse
            return self.generic_visit(node)

        def visit_Call(self, node):
            nonlocal matches
            if isinstance(node.func, ast.Attribute):
                receiver = node.func.value
                if isinstance(receiver, ast.IfExp):
                    test = receiver.test
                    if (isinstance(test, ast.Compare) and isinstance(test.left, ast.Name)
                            and len(test.ops) == 1 and isinstance(test.ops[0], ast.Is)
                            and isinstance(test.comparators[0], ast.Constant)
                            and test.comparators[0].value is None and isinstance(receiver.orelse, ast.Name)
                            and receiver.orelse.id == test.left.id
                            and (isinstance(receiver.body, ast.Constant) and receiver.body.value == ""
                                 or isinstance(receiver.body, ast.Dict) and not receiver.body.keys)):
                        node.func.value = receiver.orelse
                        if conversion(node, test.left.id):
                            matches += 1
                            return node
                        node.func.value = receiver
            return self.generic_visit(node)

        def visit_Subscript(self, node):
            return node

    for old, new in zip(before.body, after.body, strict=True):
        if ast.dump(old) == ast.dump(new):
            continue
        if not isinstance(old, ast.FunctionDef) or not isinstance(new, ast.FunctionDef):
            raise ValueError("module scope change")
        if old.decorator_list or re.search("auth|allow|safe|access|permission|valid|verify|scope|policy|check|"
                                         "visible|scope|binding|readback|secure|permit|accept|owner|proven|evidence|confirm|trust|private|"
                                         "budget|admit|review|guard|approv|refus|protect|reject", old.name, re.I):
            raise ValueError("protected function")
        for statement in new.body:
            if isinstance(statement, (ast.Assign, ast.AnnAssign, ast.Return)) and statement.value:
                statement.value = Guard().visit(statement.value)
        if ast.dump(old) != ast.dump(new):
            raise ValueError("non-local transformation")
    if matches != 1:
        raise ValueError("single local correction required")


def ast_source(data: bytes) -> str:
    import tokenize
    import io
    encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
    return data.decode(encoding)


class WslHost:
    scope = ""

    def child(self, program, request=None, role="core", layer=None):
        env = _env(role)
        if env["EVA_CHARACTER_VOICE_OVERLAY"] != role:
            raise ValueError("role mismatch")
        if layer:
            env["PYTHONPATH"] = str(layer) + ":" + str(_ROOT / "src")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        gid = grp.getgrnam("eva-runtime").gr_gid
        uid = Path("/proc", _pid(role)).stat().st_uid
        account = pwd.getpwuid(uid)
        if uid == 0 or account.pw_name != (_BASE / "service-user").read_text().strip():
            raise ValueError("unexpected service identity")
        python = Path(account.pw_dir) / ".venvs/eva/bin/python"
        proc = subprocess.run([python, "-c", program], input=json.dumps(request), text=True, capture_output=True,
                              timeout=75, check=True, cwd=_ROOT, env=env, user=uid, group=gid,
                              extra_groups=os.getgrouplist(account.pw_name, gid))
        return json.loads(proc.stdout.splitlines()[-1])

    def repair_call(self, action, **kwargs):
        return self.child(_RPC, dict(action=action, scope_sha256=self.scope, **kwargs))

    def read(self, meta, name, *, maximum):
        data = self.child(_RPC, {"document": meta})
        if len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()) > maximum:
            raise ValueError("oversized independent work")
        return data

    @staticmethod
    def check_sources(sources, expected):
        for path, digest in expected.items():
            if not repairable_source(path) or _digest(sources[path]) != digest:
                raise ValueError("source version changed")

    def snapshot(self):
        layer = Path(_env("core")["PYTHONPATH"].split(":")[0])
        if layer.parent != _LAYERS or not re.fullmatch(r"[a-z0-9-]+", layer.name):
            raise ValueError("unsupported deployment")
        _trusted(layer)
        config = {}
        for role in _ROLES:
            path = _config(role)
            _trusted(path)
            if (path.read_bytes().count(bytes(layer)) != 1
                    or _env(role)["PYTHONPATH"] != f"{layer}:{_ROOT}/src"):
                raise ValueError("mixed deployment")
            config[role] = _digest(path.read_bytes())
        manifest = load_object(layer / "manifest.json")
        for path, digest in manifest["prior"].items():
            file = Path(path)
            if (_digest(file.read_bytes()) if file.is_file() else None) != digest:
                raise ValueError("base deployment changed")
        for rel, digest in manifest["files"].items():
            if _digest((layer / rel).read_bytes()) != digest:
                raise ValueError("installed layer changed")
        code = (layer / "sitecustomize.py").read_text()
        root = _ROOT / "src/eva"
        sources = {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*.py")
                   if p.resolve() == p and p.is_file()}
        allowed = [x.comparators[0] for x in ast.walk(ast.parse(code))
                   if isinstance(x, ast.Compare) and isinstance(x.left, ast.Name) and x.left.id == "k"
                   and isinstance(x.ops[0], ast.In)]
        if len(allowed) != 1:
            raise ValueError("unknown module selection")
        active = set(ast.literal_eval(allowed[0]))
        for name, rel in manifest["modules"].items():
            if name in active:
                sources[rel.removeprefix("src/eva/")] = (layer / rel).read_bytes()
        pin = {"layer": layer.name, "config": config, "loader": _digest(code.encode()),
               "manifest": _digest((layer / "manifest.json").read_bytes()),
               "sources": canonical_sha256({k: _digest(v) for k, v in sources.items()})}
        return pin, sources

    def idle(self) -> bool:
        if not self.child(_IDLE):
            return False
        for role in _ROLES:
            parent = _pid(role)
            for path in Path("/proc").glob("[0-9]*"):
                try:
                    if path.name != parent and _UNITS[role] + ".service" in (path / "cgroup").read_text():
                        return False
                except FileNotFoundError:
                    pass
        logs = _cmd("journalctl", "-u", _UNITS["wizard"], "--since", "120 seconds ago", "--no-pager", "-o", "cat")
        return ("pid=" + _pid("wizard") + "," not in _cmd("ss", "-Hupn")
                and not any(k in logs for k in ("Eva realtime", "Eva wall call", "Eva live call")))

    def _profiles(self, layer, files):
        from tools.check_delegated_runtime_profiles import PROBE
        # Probe both real roles with the exact layer before and after the switch.
        reports = []
        for role in _ROLES:
            prelude = """import sys, hashlib
from eva.operations.aide2_source import ACTIVE_SOURCES
for path, digest in %r.items():
    if hashlib.sha256(ACTIVE_SOURCES[path].read_bytes()).hexdigest() != digest:
        raise ValueError('unloaded repair')
sys.argv.extend([%r, '--require-self-repair'])
""" % (files, role)
            reports.append(self.child(prelude + PROBE, role=role, layer=layer))
        if (reports[0] != reports[1] or reports[0].get("initiative_profile_mismatch")
                or reports[0].get("repair_config") != "configured"):
            raise ValueError("digital profiles incompatible")
        return canonical_sha256(reports[0])

    def preflight(self, job, candidate):
        _, sources = self.snapshot()
        self.check_sources(sources, job["sources"])
        for entry in candidate["files"]:
            _safe_delta(entry["path"], sources[entry["path"]], entry["candidate_content"].encode())

    def _stage(self, job, candidate) -> dict:
        pin, sources = self.snapshot()
        if job["pin"] != pin:
            raise ValueError("stale deployment")
        old = _LAYERS / pin["layer"]
        new = _LAYERS / ("core-reviewed-" + job["candidate_sha256"])
        files = {}
        for file in candidate["files"]:
            name = file["path"]
            _safe_delta(name, sources[name], file["candidate_content"].encode())
            files[name] = file["candidate_sha256"]
        self.check_sources(sources, job["sources"])
        if not new.exists():
            for path in old.rglob("*"):
                _trusted(path)
            with tempfile.TemporaryDirectory(dir=_LAYERS) as tmp:
                stage = Path(tmp) / "layer"
                shutil.copytree(old, stage)
                manifest = load_object(stage / "manifest.json")
                code = (stage / "sitecustomize.py").read_text()
                if code.count("if k in (") != 1 or "sitecustomize.py" in manifest["files"]:
                    raise ValueError("unknown overlay loader")
                for file in candidate["files"]:
                    rel = "src/eva/" + file["path"]
                    module = rel[4:-3].replace("/", ".")
                    p = stage / rel
                    p.parent.mkdir(parents=True, mode=0o755, exist_ok=True)
                    p.write_bytes(file["candidate_content"].encode())
                    p.chmod(0o644)
                    manifest["modules"][module] = rel
                    manifest["files"][rel] = files[file["path"]]
                    code = code.replace("if k in (", "if k in (" + repr(module) + ",")
                (stage / "sitecustomize.py").write_text(code)
                (stage / "manifest.json").write_text(json.dumps(manifest))
                (stage / "repair-origin").write_text(canonical_sha256(pin))
                stage.rename(new)
        _trusted(new)
        if (new / "repair-origin").read_text() != canonical_sha256(pin):
            raise ValueError("deployment origin changed")
        profile = self._profiles(new, files)
        return dict(previous=old.name, layer=new.name, config=pin["config"], files=files, profile=profile)

    def switch(self, receipt: dict, *, restore: bool) -> None:
        old, new = (_LAYERS / receipt[key] for key in ("previous", "layer"))
        changes = {}
        for role in _ROLES:
            path = _config(role)
            data = path.read_bytes()
            original = data.replace(bytes(new), bytes(old))
            if _digest(original) != receipt["config"][role] or original.count(bytes(old)) != 1:
                raise ValueError("concurrent changes to unit")
            changes[path] = original if restore else original.replace(bytes(old), bytes(new))
        for path, data in changes.items():
            _write(path, data)
        _cmd("systemctl", "daemon-reload")
        _cmd("systemctl", "restart", *(_UNITS[r] for r in _ROLES))
        self.healthy(old if restore else new)

    def healthy(self, expected: Path) -> None:
        for _ in range(45):
            try:
                for role, port, path in (("core", 44710, "/healthz"), ("worker", 44718, "/health")):
                    if _env(role)["PYTHONPATH"].split(":")[0] != str(expected):
                        raise ValueError("wrong active version")
                    conn = HTTPConnection("127.0.0.1", port, timeout=2)
                    try:
                        conn.request("GET", path)
                        response = conn.getresponse()
                        if response.status != 200 or role == "worker" and json.loads(response.read(4096)) != {
                                "contract": "EvaWorkerLiveness/v1", "state": "ready", "active_lanes": 6}:
                            raise ValueError("service not ready")
                    finally:
                        conn.close()
                return
            except (OSError, RuntimeError, ValueError, KeyError):
                time.sleep(0.8)
        raise RuntimeError("installation failed health check")

    def rollback(self, job, persist):
        self.switch(job["rollout"], restore=True)
        if self.snapshot()[0] != job["pin"]:
            raise ValueError("previous version not confirmed")
        job.update(state="baseline_retained", reason="recovered", rollback_verified=True)
        persist(job)

    def apply(self, job, candidate, authorize, verify, persist):
        rollout = self._stage(job, candidate)
        authorize()
        if self.snapshot()[0] != job["pin"] or not self.idle():
            return None
        job.update(state="wsl_switching", rollout=rollout)
        persist(job)
        try:
            self.switch(rollout, restore=False)
            layer = _LAYERS / rollout["layer"]
            if self._profiles(layer, rollout["files"]) != rollout["profile"]:
                raise ValueError("installed release mismatch")
            behavior = verify()
            self.healthy(layer)
            return dict(rollout, behavior=behavior)
        except Exception:
            self.rollback(job, persist)
            return None


def main():
    host = WslHost()
    # Recover interrupted deployments before contacting a possibly unavailable core.
    roots = _BASE / "jobs"
    for path in roots.glob("*/*/handoff.json"):
        job = load_object(path)
        if job["state"] == "wsl_switching":
            host.rollback(job, lambda updated: _save(path, updated))
    # A cheap read-only hint avoids constructing a model/worker runtime on
    # every quiet tick. Only collect() can authorize a new proposal.
    ready = host.child(_RPC) if host.child(_PENDING) else []
    scopes = {item["binding"]["scope_sha256"] for item in ready}
    scopes.update(p.name for p in roots.glob("*") if p.is_dir())
    if not scopes:
        print("idle")
    for scope in sorted(scopes):
        host.scope = scope
        controller = SystemdRepair(_BASE, host, scope)
        try:
            for item in ready:
                if item["binding"]["scope_sha256"] == scope:
                    controller.offer(item)
            # One transition per target. Native calls are never polled in a tight loop.
            pending = sum(job["state"] not in _TERMINAL for job in controller.jobs.values())
            for _ in range(max(1, pending)):
                state = controller.run_once()
                print(state)
                if state in ("idle", "completed", "wsl_switching"):
                    break
        finally:
            controller.close()


if __name__ == "__main__":
    main()

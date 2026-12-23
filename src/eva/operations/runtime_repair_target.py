"""Resolve automatic repair scope from host-verified failures and installed bytes.

This is an input adapter for the existing component assessment/application route.
It grants no execution or installation rights. Candidate code supplies neither a
source path, a baseline image, a criterion, nor an installed behavior verifier.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
from pathlib import Path
import re
import stat
import threading

from eva.application.self_repair import (
    MAX_REPAIR_SOURCE_BYTES, MAX_REPAIR_TOTAL_SOURCE_BYTES,
    RepairObservation, repairable_source,
)
from eva.contracts.canonical_json import canonical_sha256
from eva.operations.reviewed_component_application import _save



def _sha(value):
    if not isinstance(value, str) or re.fullmatch(r'[0-9a-f]{64}', value) is None:
        raise ValueError('repair target hash differs')
    return value


def verified_failure_binding(value):
    fields = {'contract', 'incident_id', 'incident_event_sha256', 'scope_sha256',
              'mandate_sha256', 'source_sha256', 'observation', 'intent_id'}
    if (not isinstance(value, dict) or set(value) != fields
            or value['contract'] != 'EvaCurrentRepairBinding/v1'
            or not isinstance(value['incident_id'], str)
            or re.fullmatch(r'self-repair:[0-9a-f]{64}', value['incident_id']) is None
            or not isinstance(value['intent_id'], str)
            or re.fullmatch(r'personal-interest:[0-9a-f]{64}', value['intent_id']) is None):
        raise ValueError('current host repair binding differs')
    for key in ('incident_event_sha256', 'scope_sha256', 'mandate_sha256', 'source_sha256'):
        _sha(value[key])
    raw = value['observation']
    if (not isinstance(raw, dict) or set(raw) != {'error_type_sha256', 'frames'}
            or not isinstance(raw['frames'], list)
            or any(not isinstance(f, dict) or set(f) != {'path', 'function', 'source_sha256'}
                   for f in raw['frames'])):
        raise ValueError('current host repair observation differs')
    observation = RepairObservation(raw['error_type_sha256'], tuple(
        (f['path'], f['function'], f['source_sha256']) for f in raw['frames']))
    if not observation.frames:
        raise ValueError('repair requires an observed Eva source frame')
    return deepcopy(value)


_REPAIR_ROLES = ("core", "delegated-work-worker")
_SCOPE_FIELDS = frozenset({"contract", "failure", "installation", "sources", "excluded_paths"})


def repair_services(target):
    """Read the immutable role contract, retaining the exact legacy target shape."""
    contract = target.get("contract")
    if contract == "EvaRuntimeRepairTarget/v1" and "repair_services" not in target:
        return _REPAIR_ROLES
    services = target.get("repair_services")
    if (contract == "EvaRuntimeRepairTarget/v2" and isinstance(services, list)
            and len(services) == 1 and services[0] in _REPAIR_ROLES):
        return tuple(services)
    raise ValueError("runtime repair service scope differs")


def _verified_installation(installation):
    if not isinstance(installation, dict) or set(installation) != set(_REPAIR_ROLES):
        raise ValueError("both actual runtime services are required")
    for value in installation.values():
        if (not isinstance(value, dict) or set(value) != {"image", "configuration_sha256"}
                or not isinstance(value["image"], str)
                or re.fullmatch(r"sha256:[0-9a-f]{64}", value["image"]) is None):
            raise ValueError("installed repair runtime binding differs")
        _sha(value["configuration_sha256"])
    return installation


class RuntimeRepairTargets:
    """Immutable host receipts, using the current application runtime as authority.

    `binding` must re-read original scoped PostgreSQL evidence/STOP/mandate.
    `installation` returns actual image/configuration pins for core and worker.
    `source` reads bounded bytes from one of those immutable installed images,
    or returns None only for positively verified absence.
    All callbacks are host composition, never supplied in an HTTP/model request.
    """
    def __init__(self, root, *, binding, installation, source, criteria):
        self.root = Path(root)
        if not self.root.is_absolute() or self.root.resolve() != self.root:
            raise ValueError('exact private repair receipt root required')
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.root.lstat()
        import os
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise ValueError('private host repair receipts required')
        if not all(callable(c) for c in (binding, installation, source, criteria)):
            raise ValueError('trusted repair callbacks required')
        self.binding, self.installation, self.source, self.criteria = binding, installation, source, criteria
        self._lock = threading.Lock()

    def _installation(self):
        return deepcopy(_verified_installation(self.installation()))

    def prepare(self, incident_id):
        with self._lock:
            return self._prepare(incident_id)

    def _resolve(self, incident_id):
        # The request supplies only an incident ID, not forged failure metadata.
        current = verified_failure_binding(self.binding(incident_id))
        if current['incident_id'] != incident_id:
            raise ValueError('host resolved another repair incident')
        installation = self._installation()
        observed, excluded = {}, []
        singleton = set()
        shared_count = 0
        for frame in reversed(current['observation']['frames']):
            path = frame['path']
            if path in observed or path in excluded:
                continue
            # A full legacy scope never reads an excluded ninth source.
            if not repairable_source(path) or (not singleton and shared_count >= 8):
                excluded.append(path)
                continue
            versions = {}
            for service, runtime in installation.items():
                raw = self.source(runtime['image'], path)
                if raw is None:
                    # A trusted image reader can explicitly attest absence.
                    # Read failures, invalid files and symlinks never mean absent.
                    continue
                if not isinstance(raw, bytes) or not 1 <= len(raw) <= MAX_REPAIR_SOURCE_BYTES:
                    raise ValueError('bounded installed repair source required')
                raw.decode('utf-8')
                versions[service] = (hashlib.sha256(raw).hexdigest(), len(raw))
            digests = {v[0] for v in versions.values()}
            if len(digests) > 1:
                excluded.append(path)
                continue
            if digests != {frame['source_sha256']}:
                raise ValueError('failure has no currently repairable source')
            services = tuple(role for role in _REPAIR_ROLES if role in versions)
            observed[path] = (services, *next(iter(versions.values())))
            if len(services) == 1:
                singleton.add(services)
            else:
                shared_count += 1

        # Shared callers and invariant guards can appear inside a role-specific
        # failure. Keep them as evidence and only let the builder change paths
        # proven exclusive to the same observed runtime. A mixed incident has
        # no unambiguous singleton role.
        if len(singleton) > 1:
            raise ValueError('failure spans incompatible role-exclusive repair sources')
        services = next(iter(singleton), _REPAIR_ROLES)
        selected, total = {}, 0
        for path, (roles, digest, size) in observed.items():
            if roles != services or len(selected) >= 8:
                excluded.append(path)
                continue
            total += size
            if total > MAX_REPAIR_TOTAL_SOURCE_BYTES:
                raise ValueError('repair source scope exceeds bound')
            selected[path] = digest
        if not selected:
            raise ValueError('failure has no currently repairable source')
        scope = {'contract': 'EvaRuntimeRepairTarget/v1', 'failure': current,
                 'installation': installation, 'sources': dict(sorted(selected.items())),
                 'excluded_paths': sorted(excluded)}
        if len(services) == 1:
            scope.update(contract='EvaRuntimeRepairTarget/v2', repair_services=list(services))
        identity = canonical_sha256(scope)
        # Recheck authority and all runtime pins after source acquisition.
        if (verified_failure_binding(self.binding(incident_id)) != current
                or self._installation() != installation):
            raise ValueError('repair authority or installation changed during target resolution')
        return {**scope, 'target_id':identity, 'installed':False}

    def resolve(self, incident_id):
        """Describe actual failure/source scope before independent criteria exist."""
        with self._lock:
            return self._resolve(incident_id)

    def describe_superseded(self, incident_id):
        """Verify read-only that observed repairable frames were superseded."""
        with self._lock:
            current = verified_failure_binding(self.binding(incident_id))
            if current['incident_id'] != incident_id:
                raise ValueError('host resolved another repair incident')
            installation = self._installation()
            superseded, excluded, seen = [], [], set()
            singleton = set()
            shared_count = 0
            for frame in reversed(current['observation']['frames']):
                path = frame['path']
                if path in seen:
                    continue
                seen.add(path)
                if not repairable_source(path) or (not singleton and shared_count >= 8):
                    excluded.append(path)
                    continue
                versions = {}
                for service, runtime in installation.items():
                    raw = self.source(runtime['image'], path)
                    if raw is None:
                        continue
                    if not isinstance(raw, bytes) or not 1 <= len(raw) <= MAX_REPAIR_SOURCE_BYTES:
                        raise ValueError('bounded installed repair source required')
                    raw.decode('utf-8')
                    versions[service] = hashlib.sha256(raw).hexdigest()
                digests = set(versions.values())
                if len(digests) > 1:
                    return None
                if digests != {frame['source_sha256']}:
                    superseded.append(path)
                    continue
                services = tuple(role for role in _REPAIR_ROLES if role in versions)
                if len(services) == 1:
                    singleton.add(services)
                else:
                    shared_count += 1
            if not superseded:
                return None
            if (verified_failure_binding(self.binding(incident_id)) != current
                    or self._installation() != installation):
                raise ValueError('repair authority or installation changed during target resolution')
            return {'incident_id': current['incident_id'],
                    'superseded_paths': sorted(superseded),
                    'excluded_paths': sorted(excluded)}

    def _prepare(self, incident_id):
        resolved = self._resolve(incident_id)
        identity = resolved['target_id']
        scope = {k:v for k,v in resolved.items() if k not in {'target_id','installed'}}
        current, installation = scope['failure'], scope['installation']
        directory = self.root / identity
        if directory.exists():
            return self.load(identity)
        # The independent verifier chooses/fixes its protocol before receiving
        # any candidate. Its receipt is host-only, not a builder's test report.
        criteria = self.criteria(deepcopy(scope))
        if (not isinstance(criteria, dict) or set(criteria) != {'sha256', 'path'}
                or not isinstance(criteria['path'], str)):
            raise ValueError('independent repair criteria receipt required')
        _sha(criteria['sha256'])
        from eva.operations.reviewed_component_application import _artifact
        _artifact(criteria)
        if (verified_failure_binding(self.binding(incident_id)) != current
                or self._installation() != installation):
            raise ValueError('repair authority or installation changed during criteria preparation')
        directory.mkdir(mode=0o700)
        target = {**scope, 'target_id': identity, 'criteria': criteria, 'installed': False}
        _save(directory / 'target.json', target, initial=True)
        return self.load(identity)

    def load(self, identity):
        _sha(identity)
        from eva.operations.component_release_import import load_object
        path = self.root / identity / 'target.json'
        info = path.lstat()
        import os
        if (not stat.S_ISREG(info.st_mode) or path.resolve() != path or info.st_nlink != 1
                or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077):
            raise ValueError('host repair target receipt changed')
        target = load_object(path)
        services = repair_services(target)
        fields = _SCOPE_FIELDS | ({'repair_services'} if len(services) == 1 else set())
        if (set(target) != fields | {'target_id', 'criteria', 'installed'}
                or target['target_id'] != identity or target['installed'] is not False
                or canonical_sha256({k: target[k] for k in fields}) != identity):
            raise ValueError('host repair target identity changed')
        verified_failure_binding(target['failure'])
        from eva.operations.reviewed_component_application import _artifact
        _artifact(target['criteria'])
        return target

    def current(self, identity):
        target = self.load(identity)
        if (verified_failure_binding(self.binding(target['failure']['incident_id'])) != target['failure']
                or self._installation() != target['installation']):
            raise ValueError('repair target was stopped, changed, or superseded')
        return target


def public_repair_target(target):
    """No host criteria path or protected cases enter the developer's tool result."""
    public = {'contract': target['contract'], 'target_id': target['target_id'],
              'incident_id': target['failure']['incident_id'], 'sources': deepcopy(target['sources']),
              'criteria_sha256': None if 'criteria' not in target else target['criteria']['sha256'], 'installed': False}
    services = repair_services(target)
    if len(services) == 1:
        public['repair_services'] = list(services)
    return public


def repair_builder_handoff(target):
    """Describe the existing candidate contract for this actual failure scope.

    This is metadata for the original developer, not a candidate, assessment or
    new permission. Unknown component paths come only from the verified target;
    no historical suite registration or model-supplied host path is required.
    """
    repair_services(target)
    return _builder_contract(target)


def _builder_contract(target):
    _sha(target["target_id"])
    sources = target["sources"]
    if not isinstance(sources, dict) or not 1 <= len(sources) <= 8:
        raise ValueError("current repair source target required")
    file_schemas = []
    for path, digest in sorted(sources.items()):
        if not repairable_source(path):
            raise ValueError("repair handoff includes a protected source")
        _sha(digest)
        file_schemas.append({"type":"object", "additionalProperties":False,
            "required":["path","baseline_sha256","candidate_sha256","candidate_content"],
            "properties":{
                "path":{"const":path}, "baseline_sha256":{"const":digest},
                "candidate_sha256":{"type":"string","pattern":"^[0-9a-f]{64}$",
                    "description":"SHA256 of the exact UTF-8 candidate_content bytes; must differ from baseline."},
                "candidate_content":{"type":"string","minLength":1,"maxLength":MAX_REPAIR_SOURCE_BYTES,
                    "description":f"Complete changed Python module, at most {MAX_REPAIR_SOURCE_BYTES} UTF-8 bytes. The host checks hashes and syntax."}}})
    return {"contract":"EvaRuntimeRepairBuilderHandoff/v1", "target_id":target["target_id"],
        "source_root":"/workspace/repair/source/eva", "import_root":"/workspace/repair/support",
        "candidate_file":"/workspace/repair/candidate.json",
        "candidate_schema":{"type":"object", "additionalProperties":False,
            "required":["contract","target_id","diagnosis","files"], "properties":{
                "contract":{"const":"EvaRuntimeRepairCandidate/v1"},
                "target_id":{"const":target["target_id"]},
                "diagnosis":{"type":"string","minLength":1,"maxLength":4000},
                "files":{"type":"array","minItems":1,"maxItems":len(sources),
                    "items":{"anyOf":file_schemas},
                    "description":f"Unique selected paths only; combined UTF-8 source bytes at most {MAX_REPAIR_TOTAL_SOURCE_BYTES}."}}},
        "handoff_steps":["Read the host-seeded source (use PYTHONPATH=/workspace/repair/support:/opt/eva-source to import exact installed dependencies) and diagnose the recorded failure.",
            "Write the actual candidate matching this schema and read back its exact bytes.",
            "Call manage_own_runtime_repair with action=submit once.",
            "After accepted=true finish this developer work; the host can start separate assessment only after completion."],
        "meaning":"Transfer for independent assessment, not accepted improvement, installation or repaired behavior.",
        "installed":False, "is_execution_permission":False}


def local_repair_target(binding: dict, root: Path) -> tuple[dict, dict[str, str]]:
    """One exact source selection for the local builder and its host-side assessment."""
    from eva.application.component_improvements import component_source
    from eva.operations.hermes_working_memory import _contains_raw_secret

    failure = verified_failure_binding(binding)
    sources: dict[str, str] = {}
    content: dict[str, str] = {}
    remaining = MAX_REPAIR_TOTAL_SOURCE_BYTES
    for frame in reversed(failure["observation"]["frames"]):
        name = frame["path"]
        if not repairable_source(name) or name in sources or len(sources) >= 8:
            continue
        file = component_source(root, name)
        if not file.is_file() or file.stat().st_size > remaining:
            continue
        raw = file.read_bytes()
        if hashlib.sha256(raw).hexdigest() != frame["source_sha256"]:
            raise ValueError("observed repair source changed")
        if _contains_raw_secret(raw.decode()):
            continue
        sources[name] = frame["source_sha256"]
        content[name] = raw.decode()
        remaining -= len(raw)
    identity: dict = {"failure": failure, "sources": sources}
    return {"target_id": canonical_sha256(identity), **identity}, content


def local_repair_proposal(binding: dict, root: Path, workspace, *, action: str, request_id: str,
                          check) -> tuple[dict, dict | None]:
    """Seed only observed bytes and freeze an untrusted proposal, never run it on the host."""
    import json
    from eva.operations.hermes_working_memory import _contains_raw_secret
    from eva.operations.runtime_repair_evaluation import validate_repair_candidate

    target, content = local_repair_target(binding, root)
    result: dict = {"installed": False, "accepted": False, "requires_independent_review": True}
    if not target["sources"]:
        return {**result, "state": "no_editable_observed_source"}, None
    target_id = target["target_id"]
    handoff = _builder_contract(target)
    handoff.pop("import_root")
    handoff["automatic_installation_scope"] = (
        "WSL permits a single missing-input guard in an existing module-level data function. "
        "Examples of permitted changes: x.strip() to ('' if x is None else x).strip(), or d.get('field') to "
        "None if d is None else d.get('field'). Protected modules and policy decisions are excluded. "
        "Never force a guard when a different fix is needed. Broader proposals remain for local review.")
    handoff["handoff_steps"][0] = "Read the observed source. Work on a copy and test in this isolated workspace."
    result.update(target_id=target_id, state="proposal_only")
    if action == "status":
        return result, None

    def transfer(tool: str, *, chunk_index: int = 0, **args) -> str:
        check()
        workspace.started = True
        receipt = workspace.client.request(workspace.session_key, workspace.workspace_key, "call",
            name=tool, arguments=args, request_id=canonical_sha256({"request": request_id, "tool": tool, "chunk": chunk_index, "args": args}))
        if receipt.get("isError") is not False or len(receipt["content"]) != 1:
            raise ValueError("repair workspace transfer failed")
        return receipt["content"][0]["text"]

    if action == "describe":
        files = {f"{handoff['source_root']}/{k}": v for k, v in content.items()}
        files["/workspace/repair/handoff.json"] = json.dumps(handoff)
        for file_path, text in files.items():
            for offset in range(0, len(text), 12000):
                transfer("write_file", path=file_path, content=text[offset:offset+12000],
                         mode="append" if offset else "rewrite", chunk_index=offset)
        return {**result, "builder_handoff": handoff, "frames": target["failure"]["observation"]["frames"]}, None
    if action != "submit" or not workspace.verify_idle():
        raise ValueError("idle repair workspace required")
    text = ""
    while len(text) <= 2 * MAX_REPAIR_TOTAL_SOURCE_BYTES:
        piece = transfer("read_file", path=handoff["candidate_file"], offset=len(text), length=16000)
        if len(piece) > 16000:
            raise ValueError("invalid candidate chunk")
        text += piece
        if len(piece) < 16000:
            break
    if len(text) > 2 * MAX_REPAIR_TOTAL_SOURCE_BYTES or _contains_raw_secret(text):
        raise ValueError("unsafe proposal")
    candidate = validate_repair_candidate(target, json.loads(text))
    if _contains_raw_secret(candidate["diagnosis"]) or any(
            _contains_raw_secret(f["candidate_content"]) for f in candidate["files"]):
        raise ValueError("sensitive proposal")
    check()
    return {**result, "state": "awaiting_independent_review", "accepted": True,
            "candidate_sha256": canonical_sha256(candidate)}, candidate


def submitted_local_proposal(record: dict) -> dict | None:
    """Expose only the frozen receipt, never the source, diagnosis or candidate."""
    if record.get("name") != "manage_own_runtime_repair" or record.get("arguments") != {"action": "submit"}:
        return None
    candidate, output = record.get("repair_candidate"), record.get("output")
    if not isinstance(candidate, dict) or not isinstance(output, dict):
        return None
    value = output.get("operation_result")
    if (output.get("status") != "verified" or output.get("scope") != "runtime_repair_handoff_not_installed"
            or not isinstance(value, dict) or value.get("state") != "awaiting_independent_review"
            or value.get("accepted") is not True or value.get("installed") is not False
            or value.get("requires_independent_review") is not True
            or value.get("target_id") != candidate.get("target_id")
            or value.get("candidate_sha256") != canonical_sha256(candidate)):
        raise ValueError("stored local proposal receipt differs")
    return value

"""Failure-bound comparisons through the existing isolated component executor.

The independent test producer sees the original failure/baseline, not candidate
code. Its frozen oracle is a separate host-owned input. Passing this comparison
only permits independent review; it never approves or installs a repair.
"""
from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path
import tempfile

from eva.application.self_repair import MAX_REPAIR_SOURCE_BYTES, MAX_REPAIR_TOTAL_SOURCE_BYTES
from eva.application.task_runtime import engine as native_engine
from eva.contracts.canonical_json import canonical_json_bytes, canonical_sha256
from eva.operations.component_evaluation import ComponentEvaluator, EvaluationConfig
from eva.operations.reviewed_component_application import _artifact
from eva.operations.runtime_repair_target import repair_services


_RUNNER = r'''
import contextlib,hashlib,importlib,io,json,marshal,pathlib,sys,types
cfg=json.loads(pathlib.Path('/repair/binding.json').read_text())
root=pathlib.Path('/opt/eva/src/eva')
expected_code={};executed={}
for relative,digest in cfg['sources'].items():
    p=root/relative
    assert p.resolve()==p and hashlib.sha256(p.read_bytes()).hexdigest()==digest
    expected_code[str(p)]=compile(p.read_bytes(),str(p),'exec',dont_inherit=True)
# Never consume pre-existing packaged bytecode for a source replacement.
sys.dont_write_bytecode=True
sys.pycache_prefix='/tmp/eva-repair-fresh-source'
def audit(event,args):
    if event=='exec' and args and args[0].co_filename in expected_code:
        code=args[0];digest=hashlib.sha256(marshal.dumps(code)).hexdigest()
        # marshal encodings can vary with string interning/reference flags.
        # Code-object equality compares the compiled code/constants instead.
        assert code==expected_code[code.co_filename]
        executed[pathlib.Path(code.co_filename).relative_to(root).as_posix()]=digest
sys.addaudithook(audit)
result={'contract':'EvaRuntimeRepairCaseResult/v1','target_id':cfg['target_id'],
        'criteria_sha256':cfg['criteria_sha256'],'case_id':cfg['case_id'],
        'outcome':None,'executed_sources':{}}
with contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
    try:
        call=cfg['call']
        module=importlib.import_module(call['module'])
        function=vars(module)[call['function']]
        path=call['module'].removeprefix('eva.').replace('.', '/')+'.py'
        if (path not in executed or not isinstance(function,types.FunctionType)
                or function.__code__.co_filename != str(root/path)):
            raise ValueError('repair call must name a function defined in the verified source')
        value=function(*call['args'],**call['kwargs'])
        # The expected value and oracle are never mounted in this container.
        encoded=json.dumps(value,allow_nan=False,separators=(',',':'))
        assert len(encoded.encode())<=16384
        result['outcome']={'kind':'value','value':json.loads(encoded)}
    except Exception as error:
        t=type(error)
        def _frames(exc):
            items=[];trace=exc.__traceback__
            while trace is not None:
                p=pathlib.Path(trace.tb_frame.f_code.co_filename).resolve()
                if p.is_relative_to(root):
                    items.append({'path':p.relative_to(root).as_posix(),
                        'function':trace.tb_frame.f_code.co_name+':'+str(trace.tb_lineno)})
                trace=trace.tb_next
            return items
        primary=_frames(error);causes=[];seen={id(error)};cur=error
        while len(causes)<8:
            nxt=cur.__cause__
            if nxt is None and not getattr(cur,'__suppress_context__',False):
                nxt=cur.__context__
            if nxt is None or id(nxt) in seen:break
            seen.add(id(nxt));causes.append(_frames(nxt));cur=nxt
        chained=[f for g in reversed(causes) for f in g]
        if chained:
            kp=primary[-max(8,16-len(chained)):]
            kc=chained[-(16-len(kp)):] if len(kp)<16 else []
            combined=kc+kp
        else:
            combined=primary[-16:]
        frames=[]
        for f in combined:
            if not frames or frames[-1]!=f:frames.append(f)
        result['outcome']={'kind':'error','error_type_sha256':hashlib.sha256(
            (t.__module__+'.'+t.__qualname__).encode()).hexdigest(),'frames':frames[-16:]}
result['executed_sources']=executed
print(json.dumps(result,separators=(',',':')))
'''


def validate_repair_candidate(target, value):
    """Validate exact multi-file proposal bytes; no model-selected host paths."""
    from eva.operations.runtime_repair_target import repairable_source
    return native_engine().repair_candidate(
        target, value, repairable_source, canonical_json_bytes, MAX_REPAIR_SOURCE_BYTES, MAX_REPAIR_TOTAL_SOURCE_BYTES
    )


def _repair_call(source, sources):
    """Parse the v1 two-statement driver into data. No driver is mounted or imported."""
    try:
        body = ast.parse(source, filename="independent-repair-driver.py").body
    except (SyntaxError, RecursionError) as exc:
        raise ValueError("invalid repair driver syntax") from exc
    match body:
        case [
            ast.ImportFrom(module=str(module), level=0, names=[ast.alias(name=name, asname=None)]),
            ast.FunctionDef(name="run", decorator_list=[], returns=None, type_params=[],
                args=ast.arguments(posonlyargs=[], args=[], vararg=None, kwonlyargs=[], kwarg=None),
                body=[ast.Return(value=ast.Call(func=ast.Name(id=callee), args=args, keywords=keywords))]),
        ] if name == callee and module.startswith("eva."):
            path = module.removeprefix("eva.").replace(".", "/") + ".py"
        case _:
            raise ValueError("repair driver must return one imported product function call")
    from eva.application.self_repair import repairable_source
    if not repairable_source(path) or path not in sources:
        raise ValueError("repair driver module outside bound sources")
    if any(kw.arg is None for kw in keywords) or len({kw.arg for kw in keywords}) != len(keywords):
        raise ValueError("repair driver requires distinct named arguments")
    try:
        call = {"module": module, "function": name,
                "args": [ast.literal_eval(arg) for arg in args],
                "kwargs": {kw.arg: ast.literal_eval(kw.value) for kw in keywords}}
        canonical_json_bytes(call)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("repair driver arguments must be JSON literals") from exc
    return call


def validate_repair_oracle(target, value):
    """Independent expected outcomes remain host-side, outside candidate execution."""
    return native_engine().repair_oracle(target, value, _repair_call, canonical_json_bytes)


def _case_result(result, *, target, criteria_sha256, case_id):
    return native_engine().repair_case(result, target, criteria_sha256, case_id)


def _sandbox_case(executor, image, target, case, sources, runner, file_id, overrides=None):
    """Mount only the literal call and source pins. Expected outcomes stay on the host."""
    criteria = target["criteria"]["sha256"]
    binding = {"target_id": target["target_id"], "sources": sources,
               "call": _repair_call(case["driver_source"], sources),
               "criteria_sha256": criteria, "case_id": case["id"]}
    bindfile = runner.parent / ("binding-" + file_id + ".json")
    bindfile.write_bytes(canonical_json_bytes(binding))
    bindfile.chmod(0o444)
    mounts = [(runner, "/repair/runner.py"), (bindfile, "/repair/binding.json")]
    if overrides:
        mounts.extend((path, "/opt/eva/src/eva/" + name) for name, path in overrides.items())
    result = executor._container(image, ("/usr/local/bin/python", "/repair/runner.py"), extra_mounts=tuple(mounts))
    return _case_result(result, target=target, criteria_sha256=criteria, case_id=case["id"])


def _matches(outcome, expected):
    return native_engine().repair_matches(outcome, expected)


def reproduces_original_failure(target, outcome):
    """Bind a role-specific repair to the observed frame in its selected source."""
    return native_engine().repair_failure(target, outcome)


class RuntimeRepairEvaluator:
    def __init__(self, targets, config, *, executor=ComponentEvaluator):
        if not isinstance(config, EvaluationConfig):
            raise ValueError('trusted existing evaluator limits required')
        self.targets, self.config, self.executor = targets, config, executor

    def evaluate(self, identity, candidate):
        target = self.targets.current(identity)
        candidate = validate_repair_candidate(target, candidate)
        services = repair_services(target)
        _, criteria = _artifact(target['criteria'])
        native = native_engine()
        native.repair_criteria(target, identity, criteria)
        oracle_path, oracle_cases = _artifact(criteria['oracle'])
        oracle_raw = oracle_path.read_bytes()
        oracle_cases = validate_repair_oracle(target, oracle_cases)
        # The host producer's durable, separate work receipt is required; a
        # developer cannot present an arbitrary local test as independent work.
        _, independent = _artifact(criteria['independent_work'])
        report = native.repair_comparison(target, identity, candidate, independent, oracle_raw)
        eligible = True
        with tempfile.TemporaryDirectory(prefix='eva-runtime-repair-') as temporary:
            directory = Path(temporary);directory.chmod(0o755)
            runner = directory/'runner.py';runner.write_text(_RUNNER);runner.chmod(0o444)
            proposed = {}
            for index,entry in enumerate(candidate['files']):
                source = directory/('candidate-'+str(index)+'.py')
                source.write_text(entry['candidate_content']);source.chmod(0o444)
                proposed[entry['path']] = source
            cache = {}
            for service in services:
                self.targets.current(identity)
                runtime = target['installation'][service]
                executor = self.executor(replace(self.config, image=runtime['image']))
                legs = {}
                for leg in ('baseline','candidate'):
                    changed = leg == "candidate"
                    sources = native.repair_sources(target, candidate, changed)
                    results = []
                    for case in oracle_cases["cases"]:
                        self.targets.current(identity)
                        key = (runtime["image"], leg, case["id"])
                        if key not in cache:
                            cache[key] = _sandbox_case(
                                executor, runtime["image"], target, case, sources, runner,
                                canonical_sha256(list(key)), proposed if changed else None,
                            )
                        results.append(cache[key])
                    legs[leg], passed = native.repair_leg(target, candidate, oracle_cases, results, changed, False)
                    eligible = eligible and passed
                report['services'][service] = legs
        self.targets.current(identity)
        report['state'] = 'awaiting_independent_review' if eligible else 'baseline_retained'
        return report

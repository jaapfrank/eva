"""Use only synthetic state and callbacks, never real devices or services."""
import pytest

from eva.application.restricted_steps import run_steps
from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub


@pytest.mark.parametrize("bad_step", [
    "if False: ctx.unlisted()",
    "return isinstance(1, params['type'])",
    "return isinstance(1, (int, object))",
    "return params.__class__",
    "import os",
    "return (lambda: {})()",
    "params['n'] = 1",
    "def nested(): return 123",
    "return getattr(ctx, 'set_state')({})",
])
def test_bad_capability_never_changes_state_or_calls_http(tmp_path, monkeypatch, bad_step):
    hub = UniversalIntegrationHub(tmp_path / "rt")
    monkeypatch.setattr(hub, "execute_service", lambda *a, **k: pytest.fail("unexpected HTTP call"))
    source = ("def run_capability(ctx, params):\n"
              "    ctx.set_state({'changed': True})\n"
              "    ctx.http_json('GET', '/')\n    " + bad_step)
    with pytest.raises(ValueError):
        hub._run_isolated_capability(capability_id="example", service_id="fixture", source_code=source, params={})
    assert not (hub.capability_state_dir / "example.json").exists()


def test_independent_worker_reuses_state_and_limits_iterations(tmp_path):
    hub = UniversalIntegrationHub(tmp_path / "rt")
    def run(body):
        return hub._run_isolated_capability(
            capability_id="example", service_id="", params={"value": 21},
            source_code="def run_capability(ctx, params):\n    " + body,
        )
    assert run("ctx.set_state({'n': params['value'] * 2})\n    return ctx.get_state()") == {"n": 42}
    assert run("return ctx.get_state()") == {"n": 42}
    with pytest.raises(TimeoutError):
        run("for i in range(100000): pass\n    return {}")


def test_fixed_interpreter_has_no_ambient_namespace():
    with pytest.raises(ValueError, match="unsupported"):
        run_steps("import os")
    with pytest.raises(ValueError, match="unsupported"):
        run_steps("open('file')")
    assert run_steps(
        "from statistics import mean\n"
        "def average(rows): return round(mean([x['n'] for x in rows if x['n'] > 0]), 1)\n"
        "def run_capability(ctx, params): return {'value': average(params['items'])}",
        entry="run_capability", arguments=(None, {"items": [{"n": 1}, {"n": -1}, {"n": 4}]}),
    ) == {"value": 2.5}


def test_skill_checks_fixed_types_locally_and_in_offline_runner():
    import json
    import subprocess
    import sys
    from eva.operations.mcp_plugins.skill_runner import calculation_runner
    from eva.operations.mcp_plugins.skill_contract import validate_capability_python_ast

    code = ("def run_capability(ctx, params):\n"
            "    return {'number': isinstance(params['x'], (float, int)), 'text': isinstance(params['x'], str)}")
    validate_capability_python_ast(code)
    params = {"x": 4.5}
    expected = {"number": True, "text": False}
    assert run_steps(code, entry="run_capability", arguments=(None, params)) == expected
    runner = calculation_runner()
    assert len(runner.encode()) <= 16384
    result = subprocess.run([sys.executable, "-I", "-c", runner], timeout=5, check=True, capture_output=True,
                            input=json.dumps({"source_code": code, "params": params}).encode())
    assert json.loads(result.stdout) == {"rpc": "result", "data": expected}


def test_previously_verified_unsupported_skill_is_not_offered_for_reuse(tmp_path):
    import hashlib
    import json
    from eva.operations.mcp_plugins.skill_maintenance import eligible_for_reuse, search_skills

    def record(code):
        return {"capability_id": "sum_items", "title": "Sum items", "verified": True,
                "python_code": code, "code_sha256": hashlib.sha256(code.encode()).hexdigest(),
                "regression_cases": [{"x": n, "_expect": {"total": n}} for n in (1, 2)]}

    for expr, supported in (("sum([params['x']])", True), ("sum(x for x in [params['x']])", False)):
        rec = record("def run_capability(ctx, params): return {'total': " + expr + "}")
        (tmp_path / "sum_items.json").write_text(json.dumps(rec))
        assert eligible_for_reuse(rec, "sum_items", {}) is supported
        assert bool(search_skills(tmp_path, "sum items", require_proof=True)) is supported


@pytest.mark.parametrize(("entry", "source", "error"), [
    (None, "def print(): pass", "unsupported signature"),
    (None, "def f(*, n=1): pass", "unsupported signature"),
    (None, "from .x import y", "relative import"),
    (None, "print(x.strip)", "only calls to approved methods are allowed"),
    (None, "if True: return 1", "return outside a function"),
    (None, "try: pass\nexcept Exception: pass", "unsupported handler"),
    (None, "raise ValueError() from None", "unsupported exception"),
    (None, "while False: pass", "unsupported syntax While"),
    (None, "x = y = 1", "multiple assignments"),
    (None, "x = [a for a in b for c in d]", "unsupported comprehension"),
    (None, "a = f'{n!r}'", "unsupported conversion"),
    (None, "print(x.bad())\nimport other", "unsupported import other"),
    ("organ_probe", "def organ_probe(ctx): pass", "entry point arguments differ"),
    ("organ_probe", "def organ_probe(channel):\n    while True: pass\n    else: pass",
     "unsupported loop-else"),
    ("run_capability", "def other(): pass", "missing entry point"),
    ("run_capability", "def run_capability(ctx, params): return isinstance(1, ())",
     "empty type selector"),
])
def test_preflight_preserves_first_rejection(entry, source, error):
    import ast
    from eva.application.restricted_steps import validate_steps

    with pytest.raises(ValueError) as thrown:
        validate_steps(ast.parse(source), entry)
    assert str(thrown.value) == error


def test_preflight_accepts_aliases_and_helpers_but_never_runs_setup_calls():
    import ast
    from eva.application.restricted_steps import validate_steps

    code = ("from statistics import mean as average\n"
            "import json as wire\n"
            "def summarize(values): return average(values)\n"
            "def run_capability(ctx, params): return wire.dumps(summarize(params['x']))")
    assert validate_steps(ast.parse("x = [1, 2]\n" + code), "run_capability") is None
    with pytest.raises(ValueError, match="malformed node"):
        validate_steps(ast.parse("x = ctx.get_state()\n" + code), "run_capability")
    with pytest.raises(KeyError):
        validate_steps(ast.parse(code), "unknown")

"""Use only synthetic state and callbacks, never real devices or services."""
import pytest

from eva.application.restricted_steps import run_steps
from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub


@pytest.mark.parametrize("bad_step", [
    "if False: ctx.unlisted()",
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

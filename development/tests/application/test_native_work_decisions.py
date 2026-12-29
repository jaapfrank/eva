"""Decision boundaries shared by digital work, replay and outcome learning."""
from types import SimpleNamespace

from eva.adapters.connectors.independent_checks import progress_advances
from eva.application.outcome_learning import negative_fields, only_discovery, receipt_failures, service_case


def test_progress_preserves_blockers_and_requires_one_new_finding():
    first = dict(id="1", title="check", state="working")
    second = dict(id="2", title="wait", state="blocked", evidence="offline")
    before = {"1": first, "2": second}
    done = dict(first, state="done", evidence="read back")
    assert progress_advances(before, [second, done])
    assert not progress_advances(before, [second, done], blocked_only=True)
    assert progress_advances(before, [dict(done, state="blocked"), second], blocked_only=True)
    for steps in ([first, second], [done], [done, done], [done, dict(second, id="3")],
                  [done, dict(second, state="done")], [dict(done, evidence=" 	"), second],
                  [dict(done, title="replacement"), second], [first, dict(second, state="done")]):
        assert not progress_advances(before, steps)


def test_service_fields_keep_strict_types_order_and_failure_priority():
    assert service_case(dict(ok=0, success=1, isError=1, returncode=True, status="done")) is None
    assert not service_case(dict(returncode=0)).negative
    failed = dict(ok=False, success=False, isError=True, returncode=2**90, status="FaIlEd")
    assert negative_fields(failed) == ("ok", "success", "isError", "returncode", "status")
    assert service_case(dict(ok=True, status="blocked")).negative
    data = dict(status="verified", result={"ok": True}, operation_result={"success": False},
                proof={"evidence": {"observation": failed}})
    receipt = SimpleNamespace(output=data)
    assert receipt_failures(receipt) == ("success",)
    data["operation_result"] = None
    assert receipt_failures(receipt) == negative_fields(failed)
    data["status"] = "pending"
    assert receipt_failures(receipt) == receipt_failures(None) == ()


def test_inspection_is_not_execution():
    def discovery(name, **args):
        return only_discovery(SimpleNamespace(call=SimpleNamespace(name=name, arguments=args)))

    assert discovery("discover_tools")
    assert discovery("use_vault_service", operation="list_public")
    assert discovery("build_and_run_capability", action="inspect")
    assert not discovery("build_and_run_capability", action="run")
    assert not discovery("use_vault_service", operation="execute")

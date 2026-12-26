"""Real operational timeline capture and local paging, with no external calls."""
import asyncio

from eva.adapters.postgres.connector_results import ConnectorResults, result_capture, _encoded
from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline, external_timeline_scope
from tests.connectors.test_connector_results import setup
from tests.connectors.test_mcp_discovery import TURN
from tests.postgres.test_scheduled_failure_return import database


def test_large_connector_result_survives_actual_timeline_reload(database):
    output = {"text": "first section\n" + "x"*90000 + "last section"}
    adapter, command, calls, _ = setup(output)
    timeline = PostgresOperationalTimeline(database, external_timeline_scope(TURN.tenant_id, TURN.installation_id, "scope"))
    capture = ConnectorResults(timeline, TURN, lambda _: None)
    with result_capture(capture):
        manifest = asyncio.run(adapter.execute(command)).details["invocation_response"]
    assert isinstance(manifest, dict) and isinstance(manifest.get("reader"), dict)
    reader = manifest["reader"]
    assert isinstance(reader, dict) and isinstance(reader["tool_id"], str)
    token = reader["tool_id"]
    loaded = ConnectorResults(PostgresOperationalTimeline(database, timeline._scope_value), TURN, lambda _: None)
    with result_capture(loaded):
        result = asyncio.run(adapter.observe(command, None))
    assert result.evidence["observation"] == manifest
    selection = {"pointer":"/text", "offset":0, "limit":100, "query":"last section"}
    page = loaded.read_recorded(token, selection, "read-last-section")
    reloaded = ConnectorResults(PostgresOperationalTimeline(database, timeline._scope_value), TURN, lambda _: None)
    assert reloaded.read_recorded(token, selection, "read-last-section") == page
    assert page["text"] == "last section" and not page["has_more"]
    assert manifest["byte_length"] == len(_encoded(output))
    assert len(calls) == 1

    # Allow one scoped progress update from the newly inspected local page.
    # This never proves an external effect or authorizes another dispatch.
    import json
    from eva.application.conversation import ConversationActionCall as Call, ConversationActionReceipt as Receipt
    from eva.adapters.connectors.independent_checks import IndependentChecks
    from eva.adapters.connectors.delegated_completion import completed_tool_evidence

    use = "use_connector_tool"
    origin = Receipt(Call("capture", use, {"tool_id": "original", "arguments_json": "{}"}),
                     {"status": "verified", "result": manifest})
    call = Call("read-last-section", use,
        {"tool_id": token, "arguments_json": json.dumps(selection)})
    selection_receipt = Receipt(call, {"status": "verified", "source": "stored_connector_result",
        "external_state_verified": False, "result": page})
    checks = IndependentChecks([origin], {use})
    assert checks.permits(call)
    assert checks.after_check(selection_receipt, completed_tool_evidence) == {"save_work_progress"}
    assert not checks.blocked_only and not completed_tool_evidence([selection_receipt])
    assert not IndependentChecks([origin, selection_receipt], {use}).permits(call)
    assert len(calls) == 1

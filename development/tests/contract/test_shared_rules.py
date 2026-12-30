"""Different wire contracts preserve their own error labels and unknown counters."""
import pytest
from pydantic import TypeAdapter, ValidationError

from eva.contracts.base import CalendarDate, Timestamp
from eva.contracts.delegated_work import DelegatedWorkUsage
from eva.contracts.workboard import WorkBoardUsage


@pytest.mark.parametrize(("model", "contract", "label", "incomplete", "mismatch"), [
    (WorkBoardUsage, "EvaWorkBoardUsage/v1", "workboard",
     "workboard token counters must stay together", "workboard token counters differ"),
    (DelegatedWorkUsage, "DelegatedWorkUsage/v1", "delegated work",
     "delegated work token counters must be present together", "delegated work total tokens differ"),
])
def test_counter_completeness_precedes_arithmetic(model, contract, label, incomplete, mismatch):
    def usage(measurement, **counters):
        return model(contract=contract, schema_version=1, measurement=measurement, **counters)

    assert usage("partial", cost_usd_micros=0).input_tokens is None
    assert usage("partial", input_tokens=0, output_tokens=0, total_tokens=0).cost_usd_micros is None
    for status, values, expected in (
        ("unmeasured", {"input_tokens": 0}, f"unmeasured {label} usage cannot carry values"),
        ("measured", {"input_tokens": 0}, f"measured {label} usage must carry every value"),
        ("partial", {}, f"partial {label} usage must carry a value"),
        ("partial", {"output_tokens": 0}, incomplete),
        ("partial", {"input_tokens": 1, "output_tokens": 1, "total_tokens": 1}, mismatch),
    ):
        with pytest.raises(ValidationError) as raised:
            usage(status, **values)
        assert [e["msg"] for e in raised.value.errors()] == [f"Value error, {expected}"]


@pytest.mark.parametrize(("field", "valid", "malformed", "impossible", "error"), [
    (Timestamp, "2024-02-29T23:59:59Z", "2024-02-29 23:59:59Z", "2024-02-29T24:00:00Z",
     "must be canonical UTC YYYY-MM-DDTHH:MM:SSZ"),
    (CalendarDate, "2024-02-29", "2024-W09-4", "2025-02-29", "must be an ISO 8601 calendar date"),
])
def test_calendar_constraints_precede_iso_parsing(field, valid, malformed, impossible, error):
    adapter = TypeAdapter(field)
    assert adapter.validate_python(valid) == valid
    with pytest.raises(ValidationError) as invalid_shape:
        adapter.validate_python(malformed)
    assert invalid_shape.value.errors()[0]["type"] == "string_pattern_mismatch"
    with pytest.raises(ValidationError) as invalid_time:
        adapter.validate_python(impossible)
    assert invalid_time.value.errors()[0]["msg"] == "Value error, " + error

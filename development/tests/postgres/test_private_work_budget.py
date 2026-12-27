"""A post-call budget overrun must not strand an admitted job."""
from datetime import timedelta

from tests.postgres.test_delegated_delivery_store import NOW
from tests.postgres.test_delegated_work_store import _release, _usage
from tests.postgres.test_scheduled_failure_return import database as database
from tests.postgres.test_private_work_return import setup, start


def test_overrun_is_terminal_with_measured_usage_and_no_second_call(database):
    service, turn, clock = setup(database, "overrun", voice=False)
    spec = start(service, turn)
    queue = service.store
    claim = queue.claim_next(worker_id="worker:budget", release=_release(spec), now=NOW + timedelta(seconds=1))
    assert claim is not None
    call = queue.start_call(claim, now=NOW + timedelta(seconds=2))
    assert call is not None
    tokens = spec.grant.maximum_output_tokens + 1
    usage = _usage().model_copy(update={"output_tokens": tokens, "total_tokens": tokens + 20,
                                        "cost_usd_micros": 40 * tokens + 160})
    queue.record_failure(call, usage=usage, error_code="budget_exceeded", ambiguous=False,
                         error_fingerprint="ab" * 32, now=NOW + timedelta(seconds=3))
    clock[0] = NOW + timedelta(seconds=4)
    saved = queue.load(spec.work_id, **service._owner)
    assert saved.state == "failed" and saved.error_code == "budget_exceeded"
    assert saved.usage == usage and saved.result is None
    assert start(service, turn).work_id == spec.work_id
    assert queue.claim_next(worker_id="worker:budget", release=_release(spec), now=clock[0]) is None

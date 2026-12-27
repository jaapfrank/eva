"""One private message can own several tasks, each with its own attempt history."""
import pytest

from eva.adapters.postgres.delegated_work import DelegatedWorkConflict
from tests.bootstrap.test_initiative_conversation_context import ALIAS, NOW, OWNER, context_service
from tests.bootstrap.test_initiative_work_context import work


@pytest.mark.parametrize("principal", [ALIAS, str(OWNER)])
def test_one_message_keeps_each_execution_but_combines_its_resumes(context_service, principal):
    service, _, _, _ = context_service
    rows = []
    for identifier, execution, generation, state in (
        ("z-first", "one", 1, "ambiguous"),
        ("a-resume", "one", 2, "admitted"),
        ("reading", "two", 1, "call_started"),
        ("complete", "three", 1, "succeeded"),
    ):
        row = work(identifier, principal=principal, conversation=ALIAS)
        row.spec.source_ingress_sha256 = "b" * 64
        row.spec.execution_id = execution
        row.spec.generation = generation
        row.state = state
        if state != "succeeded":
            row.result = None
        rows.append(row)
    service.store.list_owned = lambda **kwargs: rows
    context = service.private_initiative_work_context(now=NOW)
    jobs = {item["work_id"]: item for item in context["jobs"]}
    assert set(jobs) == {"work:a-resume", "work:reading", "work:complete"}
    assert not context["is_execution_permission"] and not context["truncated"]
    for key, job in jobs.items():
        assert job["source_ingress_sha256"] == "b" * 64
        assert job["earlier_attempts"] == job["earlier_uncertain_attempts"] == int(key == "work:a-resume")
        assert "execution_id" not in job


def test_canonical_owner_needs_the_current_exact_telegram_binding(context_service):
    service, authority, _, _ = context_service
    mine = work("mine", principal=str(OWNER), conversation=ALIAS)
    other = work("unrelated", principal=str(OWNER), conversation="telegram:other")
    service.store.list_owned = lambda **kwargs: [other, mine]
    item, = service.private_initiative_work_context(now=NOW)["jobs"]
    assert item["work_id"] == mine.spec.work_id

    def revoke(**kwargs):
        authority["alias"] = None
        return [mine]
    service.store.list_owned = revoke
    with pytest.raises(DelegatedWorkConflict, match="alias changed"):
        service.private_initiative_work_context(now=NOW)
    assert service.private_initiative_work_context(now=NOW)["jobs"] == []

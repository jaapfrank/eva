"""Exercise native Codex queue ownership with synthetic RPC replies. No host process."""
from __future__ import annotations

import queue
from unittest.mock import Mock
from uuid import NAMESPACE_URL, uuid5

import pytest

from eva.adapters.connectors.codex_session import Client, HandoffError, WriterBusy, continue_session
from eva.bootstrap.codex_projects import Binding


PROJECT = Binding("docs", "01908e73-2c56-7000-8000-0123456789ab", r"C:\Test Docs", "Docs")
THREAD = PROJECT.thread_id
ROW = {"id": THREAD, "cwd": PROJECT.cwd, "ephemeral": False, "parentThreadId": None}
TASK = "Controleer de gewijzigde handleiding."
WORK = "work:synthetic:1"
CLIENT = str(uuid5(NAMESPACE_URL, "eva/codex/" + WORK))
RECEIPT = {"clientUserMessageId": CLIENT, "id": "submission"}


def turn(client_id=CLIENT, *, status="completed", completed: int | None = 42, phase="final_answer", text="Klaar.", error=None):
    return {"id": "turn-" + client_id, "status": status, "completedAt": completed, "error": error, "items": [
        {"type": "userMessage", "clientId": client_id},
        {"type": "agentMessage", "phase": "commentary", "text": "Bezig."},
        {"type": "agentMessage", "phase": phase, "text": text},
    ]}


class Session:
    def __init__(self, *, remote=False):
        self.remote = remote
        self.refused = False
        self.calls = []
        self.rows = [[ROW], [ROW]]
        self.resumed = ROW
        self.queues = [[], []]
        self.receipt = RECEIPT
        self.history = []
        self.polls = [[turn()]]
        self.submitted = False

    def params(self, name):
        return [params for method, params in self.calls if method == name]

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == "thread/list":
            assert params["includedThreadIds"] == [THREAD] and params["archived"] is False
            assert params["cwd"] == PROJECT.cwd
            assert params["currentAccountOnly"] is True and params["useStateDbOnly"] is True
            return {"data": self.rows.pop(0)}
        assert params["threadId"] == THREAD
        if method == "thread/turns/list":
            assert params["itemsView"] == "summary" and params["sortDirection"] == "desc"
            return {"data": self.polls.pop(0) if self.submitted else self.history}
        if method == "thread/queue/list":
            return {"data": self.queues.pop(0)}
        if method == "thread/resume":
            assert params == {"threadId": THREAD, "excludeTurns": True}
            if self.remote:
                raise WriterBusy("session open in another client")
            return {"thread": self.resumed}
        if method == "thread/queue/add":
            assert not self.submitted
            self.submitted = True
            return {"queuedSubmission": self.receipt}
        if method == "thread/queue/delete":
            return {"deleted": True}
        if method == "turn/interrupt":
            return {}
        pytest.fail(f"unexpected RPC {method}")

    def run(self, *, check=lambda: None, dispatch=None):
        def claimed():
            self.calls.append(("claimed", {}))
        return continue_session(self, PROJECT, TASK, WORK, check, dispatch or claimed, delay=0)


@pytest.mark.parametrize("remote", [False, True])
def test_one_queue_add_waits_for_matching_final_turn_across_writers(remote):
    session = Session(remote=remote)
    other = turn("other", text="Privé")
    pending = turn(status="interrupted" if remote else "inProgress", completed=None)
    session.polls = [[other], [pending], [other, turn()]]
    assert session.run() == "Klaar."
    assert not session.polls
    (request,) = session.params("thread/queue/add")
    assert request["clientUserMessageId"] == CLIENT
    (item,) = request["input"]
    assert item["type"] == "text" and item["text"].endswith(TASK)
    assert session.params("claimed") == [{}]
    methods = [method for method, _ in session.calls]
    assert methods.index("claimed") < methods.index("thread/queue/add")
    assert not session.params("turn/interrupt") and not session.params("thread/queue/delete")


@pytest.mark.parametrize("rows", [
    [], [ROW, ROW], [{**ROW, "id": "different"}], [{**ROW, "cwd": r"C:\Elsewhere"}],
    [{**ROW, "ephemeral": True}], [{**ROW, "parentThreadId": "parent"}],
    [{**ROW, "attachedToThreadId": "parent"}],
])
def test_wrong_or_missing_binding_never_resumes(rows):
    session = Session()
    session.rows = [rows]
    with pytest.raises(HandoffError):
        session.run()
    assert not session.params("thread/resume") and not session.submitted


@pytest.mark.parametrize("reason", ["pending", "raced", "replay", "duplicate", "moved", "swapped", "interactive"])
def test_revalidate_session_and_queue_before_dispatch(reason):
    session = Session()
    if reason in ("pending", "raced"):
        session.queues[int(reason == "raced")] = [{"id": "other"}]
    if reason in ("replay", "duplicate"):
        session.history = [turn()] * (2 if reason == "duplicate" else 1)
    if reason == "moved":
        session.resumed = {**ROW, "cwd": r"C:\Different"}
    if reason == "swapped":
        session.rows[1] = [{**ROW, "id": "other"}]
    if reason == "interactive":
        session.refused = True
    with pytest.raises(HandoffError):
        session.run()
    assert not session.submitted and not session.params("claimed")
    if reason in ("pending", "replay", "duplicate"):
        assert not session.params("thread/resume")


@pytest.mark.parametrize("receipt", [{**RECEIPT, "clientUserMessageId": "other"}, {**RECEIPT, "id": ""}])
def test_bad_receipt_cannot_trigger_retry_or_delete(receipt):
    session = Session()
    session.receipt = receipt
    with pytest.raises(HandoffError):
        session.run()
    assert len(session.params("thread/queue/add")) == 1
    assert not session.params("thread/queue/delete")


@pytest.mark.parametrize("result", [
    turn(status="failed"), turn(status="interrupted"), turn(error={"message": "privé"}),
    turn(phase="commentary"), turn(text=" "),
])
def test_unconfirmed_final_answer_is_not_success(result):
    session = Session()
    session.polls = [[result]]
    with pytest.raises(HandoffError) as error:
        session.run()
    assert "privé" not in str(error.value)
    assert not session.params("turn/interrupt")


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("running", [False, True])
def test_cancel_only_own_queued_or_locally_running_turn(remote, running):
    session = Session(remote=remote)
    pending = turn(status="interrupted" if remote else "inProgress", completed=None)
    session.polls = [[pending] if running else [turn("other")]]

    def check():
        if session.submitted and not session.polls:
            raise InterruptedError

    with pytest.raises(InterruptedError):
        session.run(check=check)
    delete = {"threadId": THREAD, "queuedSubmissionId": RECEIPT["id"]}
    interrupt = {"threadId": THREAD, "turnId": pending["id"]}
    assert session.params("thread/queue/delete") == ([] if running else [delete])
    assert session.params("turn/interrupt") == ([interrupt] if running and not remote else [])


@pytest.mark.parametrize("stage", ["check", "dispatch"])
def test_failed_authorization_starts_nothing(stage):
    session = Session()
    with pytest.raises(InterruptedError):
        session.run(**{stage: Mock(side_effect=InterruptedError)})
    assert not session.submitted
    if stage == "check":
        assert not session.calls


def test_response_timeout_cannot_silently_repeat_queue_add():
    client = Mock(sequence=0)
    client.responses.get.side_effect = queue.Empty()
    with pytest.raises(HandoffError):
        Client.call(client, "thread/queue/add", threadId=THREAD, clientUserMessageId=CLIENT)
    client.send.assert_called_once_with(id=1, method="thread/queue/add",
                                        params={"threadId": THREAD, "clientUserMessageId": CLIENT})


@pytest.mark.parametrize("method, response, expected", [
    ("thread/resume", {"error": {"code": -32600, "message": "private already has an active writer"}}, WriterBusy),
    ("thread/resume", {"error": {"code": -32600, "message": "private provider mismatch"}}, HandoffError),
    ("thread/read", {"error": {"code": -32600, "message": "private already has an active writer"}}, HandoffError),
    ("thread/read", {"id": 2, "result": {"private": True}}, HandoffError),
    ("thread/read", {"result": None}, HandoffError),
])
def test_correlate_rpc_and_distinguish_writer_conflicts_without_leaking_history(method, response, expected):
    client = Mock(sequence=0)
    client.responses = queue.Queue()
    client.responses.put({"id": 1, **response})
    with pytest.raises(HandoffError) as error:
        Client.call(client, method, threadId=THREAD)
    assert type(error.value) is expected and "private" not in str(error.value)

"""Synthetic index pages only. Listing sessions must never load or resume a chat."""
from __future__ import annotations

from dataclasses import asdict
from uuid import UUID

import pytest

from eva.adapters.connectors.codex_catalog import (
    Catalog,
    Session,
    discover,
    local_folder,
    valid_thread_id,
)
from eva.adapters.connectors.codex_session import HandoffError


def _thread(index=1, **metadata):
    return {"id": str(UUID(int=index)), "name": "Design", "cwd": r"C:\Fixtures\Sketch",
            "source": "appServer", "projectId": "synthetic-project", "status": {"type": "notLoaded"},
            "ephemeral": False, "parentThreadId": None, "attachedToThreadId": None, **metadata}


def _page(*rows, cursor=None):
    return {"data": list(rows), "nextCursor": cursor}


class Index:
    refused = False

    def __init__(self, *pages, projects=None):
        self.projects = iter([_page()] if projects is None else projects)
        self.project_calls = []
        self.pages = iter(pages)
        self.calls = []

    def call(self, method, **params):
        if method == "project/list":
            assert set(params) == {"cursor", "limit"}
            self.project_calls.append(params)
            response = next(self.projects)
            if isinstance(response, BaseException):
                raise response
            return response
        assert method == "thread/list"
        assert params["currentAccountOnly"] is True
        assert params["useStateDbOnly"] is True
        assert params["archived"] is False
        assert params["includeAttachedThreads"] is False
        assert 0 < params["limit"] <= 100
        assert not any(key.startswith("subAgent") for key in params["sourceKinds"])
        assert "includedThreadIds" not in params
        self.calls.append(params)
        return next(self.pages)


def test_current_catalog_keeps_distinct_chats_and_ignores_content():
    first = _thread(preview="private preview", turns=[{"text": "private transcript"}], gitInfo={"branch": "private"})
    second = _thread(2, name="Render", status={"type": "active"}, source="vscode")
    other = _thread(3, name=None, cwd="d:/Studio/Prenten", status={"type": "idle"}, source="cli",
                    projectId=None, preview="never a title")
    index = Index(_page(first, second, cursor="page-2"), _page(first, other))
    result = discover(index)
    assert not result.truncated
    assert [s.thread_id for s in result.sessions] == [first["id"], second["id"], other["id"]]
    assert asdict(result.sessions[0]) == {
        "thread_id": first["id"], "title": "Design", "cwd": first["cwd"], "project_id": "synthetic-project",
        "project_name": None}
    assert result.sessions[2] == Session(other["id"], r"D:\Studio\Prenten", "Prenten", None)
    assert all(value not in repr(result.sessions[0]) + repr(result) for value in (first["id"], first["cwd"], "Design"))
    assert [c["cursor"] for c in index.calls] == [None, "page-2"]
    assert {**index.calls[0], "cursor": "page-2"} == index.calls[1]


@pytest.mark.parametrize("changes", [
    {"ephemeral": True}, {"ephemeral": 0}, {"archived": True}, {"archivedAt": 5},
    {"parentThreadId": "parent"}, {"attachedToThreadId": "parent"},
    {"agentNickname": "Child"}, {"agentRole": "worker"}, {"source": {"subAgent": {"review": {}}}},
    {"source": "subAgent"}, {"source": ["cli"]}, {"source": "web"}, {"source": None},
    {"status": {"type": "systemError"}}, {"status": "idle"}, {"status": None},
    {"environments": [{"environmentId": "remote", "cwd": r"C:\Fixtures\Sketch"}]},
    {"environments": [{"environmentId": "local", "cwd": r"C:\Elsewhere"}]},
    {"environments": {"environmentId": "local"}}, {"environments": [None]},
    {"projectId": 2}, {"projectId": ""}, {"projectId": "a\nb"}, {"name": []},
    {"name": "invisible\u202ename"}, {"name": "a" * 257}, {"name": "\ncommand"},
])
def test_exclude_ineligible_metadata(changes):
    assert discover(Index(_page(_thread(**changes)))) == Catalog((), False)


@pytest.mark.parametrize("value", [
    None, 1, [], "", "relative", r"C:relative", "C:\\", r"C:\Temp\..\Real", r"C:\Temp\.\Real",
    r"C:\Temp\\Real", r"C:\CON.txt", r"C:\Fixtures\aux", r"C:\folder \name", r"C:\trailing.",
    r"\\?\C:\Fixtures", r"\\server\share", r"C:\file:alternate", "X:\nFolder", "/mnt/c/work",
    "C:/" + "a" * 256, "C:/e\u0301",
])
def test_reject_ambiguous_directory(value):
    assert local_folder(value) is None
    assert not discover(Index(_page(_thread(cwd=value)))).sessions


@pytest.mark.parametrize("value", [None, [], 0, "job", str(UUID(int=0)), "0" * 36, str(UUID(int=10)).upper()])
def test_missing_invalid_or_noncanonical_identifier(value):
    assert not valid_thread_id(value)
    assert not discover(Index(_page(_thread(id=value)))).sessions


def test_conflicting_duplicates_invalidate_the_chat_even_if_first_identity_reappears():
    original = _thread()
    moved = _thread(cwd=r"C:\Different")
    assert discover(Index(_page(original, cursor="b"), _page(moved, original))) == Catalog((), True)


@pytest.mark.parametrize("bad", [None, "broken", {"data": None}, {"data": {}}, _page(*[_thread()] * 101)])
def test_bad_pages_never_claim_complete_results(bad):
    assert discover(Index(_page(_thread(), cursor="more"), bad)) == Catalog((), True)


@pytest.mark.parametrize("bad", ["", ["invalid"], "x" * 4097, "\n", "loop"])
def test_stop_on_invalid_or_cyclic_pagination(bad):
    index = Index(_page(_thread(), cursor="loop"), _page(cursor=bad))
    assert discover(index).truncated
    assert len(index.calls) == 2


def test_never_walk_an_unbounded_history():
    index = Index(*(_page(_thread(i), cursor=str(i)) for i in range(1, 21)))
    result = discover(index)
    assert result.truncated and len(result.sessions) == len(index.calls) == 6


def test_interactive_flow_or_server_failure_must_not_fall_back_to_a_different_account():
    index = Index(_page(_thread()))
    index.refused = True
    assert discover(index) == Catalog((), True)

    class Denied:
        def call(self, method, **params):
            raise HandoffError("unavailable")

    with pytest.raises(HandoffError):
        discover(Denied())


def _project(**values):
    return {"id": "synthetic-project", "name": "Drukproef", "roots": [{"path": r"C:\Fixtures\Sketch"}],
            "metadata": {"secret": "unselected metadata"}, **values}


def test_only_enrich_an_exact_project_and_an_eligible_local_root():
    index = Index(_page(_thread(), _thread(2, cwd=r"C:\Fixtures\Sketch\Web"),
                        _thread(3, cwd=r"C:\Fixtures\Sketches"), _thread(4, projectId="other")),
                  projects=[_page(_project(id="different"), cursor="p2"),
                            _page(_project(roots=[{"path": "D:/Scratch"}, {"path": "c:/fixtures/sketch"}]))])
    result = discover(index)
    assert not result.truncated
    assert [s.project_name for s in result.sessions] == ["Drukproef", "Drukproef", None, None]
    assert [c["cursor"] for c in index.project_calls] == [None, "p2"]
    assert "secret" not in repr(asdict(result))
    assert result.sessions[0].title == "Design"


def test_skip_optional_index_without_visible_project_ids():
    index = Index(_page(_thread(projectId=None), _thread(2, parentThreadId="parent")))
    assert len(discover(index).sessions) == 1
    assert not index.project_calls


@pytest.mark.parametrize("index_pages", [
    [_page(_project(name="not\nplain"))], [_page(_project(name=""))], [_page(_project(roots=[]))],
    [_page(_project(roots=[{"path": r"C:\Elsewhere\..\Fixtures\Sketch"}]))],
    [_page(_project(roots=[{"path": r"C:\Fixtures\Sketch\Web"}]))],
    [_page(_project(id="SYNTHETIC-PROJECT"))], [_page(_project(), _project(name="Renamed"))],
    [_page(_project(roots=[None]))], [_page(_project(roots={}))], [None],
    [_page(_project(), cursor="more"), _page(cursor="more")],
    [HandoffError("older server")], [OSError("unavailable")],
])
def test_optional_label_unavailable_or_inconsistent_falls_back_to_thread(index_pages):
    index = Index(_page(_thread()), projects=index_pages)
    result = discover(index)
    assert not result.truncated and len(index.project_calls) >= 1
    assert result.sessions == (Session(_thread()["id"], r"C:\Fixtures\Sketch", "Design", "synthetic-project"),)

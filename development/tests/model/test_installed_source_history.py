"""Archive exact older installed source pages only behind saved work and authority."""
from copy import deepcopy
from dataclasses import replace
import json
import pytest
from eva.adapters.model.pydantic_conversation import PydanticConversationModel as Model
from eva.application.conversation import ConversationActionCall, ConversationActionReceipt, ConversationConflict
from eva.contracts.canonical_json import canonical_sha256
from tests.model.test_catalogue_model_view import _working_note, _checkpoint_ha_read, _context_archive_route
from tests.model.test_authored_artifact_context import _latest, _raw


def source():
    content = "# Original historical source code\n" * 150
    return ConversationActionReceipt(ConversationActionCall("source", "read_own_component_source",
        {"path":"application/example.py","start_line":1,"resource_path":""}),
        {"status":"verified","scope":"source_read","component_step":2,"operation_result":{
            "kind":"python","path":"application/example.py","source_sha256":"a"*64,
            "start_line":1,"total_lines":200,"content":content,"next_line":151}})


def test_exact_old_page_can_be_read_from_existing_authorized_archive():
    from tests.connectors.test_connector_results import ConnectorResults, TURN
    old=source();checkpoint=_working_note("saved",1,"Observed the installed implementation.")
    history=(old,checkpoint,_latest());frozen=_raw(history)
    assert old in Model._receipt_context_selection(history)[0]
    selected,overview=Model._receipt_context_selection(history,archive_discovery_reads=True)
    assert selected==(checkpoint,history[-1])
    index=json.loads(overview.split("\n",1)[1]);row=index['historical_discovery_reads'][0]
    assert row['receipt']==old.output and row['call']['arguments']==old.call.arguments
    assert row['source_receipt_sha256']==canonical_sha256(old.output)
    assert row['installed_source_history'] is True
    _,_,timeline,_,stopped,authorize=_checkpoint_ha_read()
    route=_context_archive_route(timeline,authorize)
    note=Model._archive_read_overview(TURN,overview,route.archive_model_context)
    manifest=json.loads(note.split("\n",1)[1]);capture=ConnectorResults(timeline,TURN,authorize)
    args={'pointer':'/historical_discovery_reads/0/receipt/operation_result/content','offset':0,'limit':200,'query':None}
    assert capture.read(manifest['reader']['tool_id'],args)['text']==old.output['operation_result']['content'][:200]
    assert len(note)<len(overview) and _raw(history)==frozen
    stopped[0]=True
    with pytest.raises(ConversationConflict):capture.read(manifest['reader']['tool_id'],args)


@pytest.mark.parametrize('case',['failed','proposal','saved','target','path','range','hash','resource','latest','after_checkpoint','no_checkpoint'])
def test_current_artifacts_errors_and_unbound_pages_remain_literal(case):
    old=source();out=deepcopy(old.output);args=dict(old.call.arguments)
    if case=='failed':out['status']='failed'
    if case=='proposal':out['scope']='unexecuted_proposal'
    if case=='saved':args['path']=out['operation_result']['path']='saved_artifact_'+'a'*64+'.py'
    if case=='target':out['operation_result']['source_target']={}
    if case=='path':out['operation_result']['path']='another.py'
    if case=='range':out['operation_result']['next_line']=20
    if case=='hash':out['operation_result']['source_sha256']='invalid'
    if case=='resource':args['resource_path']='scripts/example.py'
    old=replace(old,call=replace(old.call,arguments=args),output=out)
    checkpoint=_working_note('saved',1,'Keep current work.')
    history=((checkpoint,old) if case=='latest' else (checkpoint,old,_latest()) if case=='after_checkpoint'
             else (old,_latest()) if case=='no_checkpoint' else (old,checkpoint,_latest()))
    assert old in Model._receipt_context_selection(history,archive_discovery_reads=True)[0]


def directory():
    return ConversationActionReceipt(ConversationActionCall("directory", "read_own_component_source",
        {"path": "application", "start_line": 1, "resource_path": ""}),
        {"status": "verified", "scope": "source_read", "component_step": 1, "operation_result": {
            "kind": "directory", "path": "application", "next_line": 101, "truncated": True,
            "entries": [{"kind": "python", "path": f"application/example_{i:03}.py"} for i in range(100)]}})


def test_archive_older_directory_with_exact_paths_and_revocable_reader():
    from tests.connectors.test_connector_results import ConnectorResults, TURN
    page = directory()
    history = (page, _working_note("saved", 1, "Located relevant source."), _latest())
    frozen = _raw(history)
    assert Model._receipt_context_selection(history)[0] == history
    selected, overview = Model._receipt_context_selection(history, archive_discovery_reads=True)
    assert selected == history[1:]
    _, _, timeline, _, stopped, authorize = _checkpoint_ha_read()
    route = _context_archive_route(timeline, authorize)
    note = Model._archive_read_overview(TURN, overview, route.archive_model_context)
    manifest = json.loads(note.split("\n", 1)[1])
    capture = ConnectorResults(timeline, TURN, authorize)
    args = {"pointer": "/historical_discovery_reads/0/receipt/operation_result/entries/9/path",
            "offset": 0, "limit": 200, "query": None}
    result = capture.read(manifest["reader"]["tool_id"], args)
    assert result["text"] == "application/example_009.py"
    assert _raw(history) == frozen and len(note) < len(str(page.output))
    stopped[0] = True
    with pytest.raises(ConversationConflict):
        capture.read(manifest["reader"]["tool_id"], args)


@pytest.mark.parametrize("case", ["path", "trailing", "child", "order", "duplicate", "type", "extra", "saved",
                                  "cursor", "short", "wrong_kind", "file", "missing", "no_progress", "latest"])
def test_unproven_or_still_needed_directory_stays_visible(case):
    page = directory()
    result = page.output["operation_result"]
    assert isinstance(result, dict)
    entries = result["entries"]
    assert isinstance(entries, list) and isinstance(entries[0], dict)
    if case == "path":
        result["path"] = "other"
    elif case == "trailing":
        result["path"] = page.call.arguments["path"] = "application/.."
    elif case == "child":
        entries[0]["path"] = "application/a/other.py"
    elif case == "order":
        entries.reverse()
    elif case == "duplicate":
        entries[1] = entries[0]
    elif case == "type":
        page.call.arguments["start_line"] = True
    elif case == "extra":
        entries[0]["details"] = "private"
    elif case == "saved":
        page.call.arguments["resource_path"] = "artifact"
    elif case == "cursor":
        result["next_line"] = 102
    elif case == "short":
        entries.pop()
    elif case == "wrong_kind":
        entries[0]["kind"] = "link"
    elif case == "file":
        entries[0]["path"] = "application/a.txt"
    elif case == "missing":
        result["entries"] = []
    saved = _working_note("saved", 1, "Located relevant source.")
    history = ((saved, page) if case == "latest" else (page, _latest()) if case == "no_progress"
               else (page, saved, _latest()))
    assert page in Model._receipt_context_selection(history, archive_discovery_reads=True)[0]


def test_real_directory_reader_preserves_root_and_final_page(tmp_path):
    from eva.application.component_improvements import read_component, installed_source_page
    for i in range(101):
        (tmp_path / f"part_{i:03}.py").touch()
    for start in (1, 101):
        args = {"path": "", "start_line": start}
        result = read_component(tmp_path, **args)
        assert installed_source_page(args, {**directory().output, "operation_result": result})


def test_mixed_source_index_points_back_to_each_original_page():
    from tests.connectors.test_connector_results import TURN
    from tests.model.test_historical_execution_context import _discovery
    history = (_discovery(), directory(), source(), _working_note("saved", 1, "Located both."), _latest())
    selected, overview = Model._receipt_context_selection(history, archive_discovery_reads=True)
    assert selected == history[-2:]
    _, _, timeline, _, _, authorize = _checkpoint_ha_read()
    route = _context_archive_route(timeline, authorize)
    note = Model._archive_read_overview(TURN, overview, route.archive_model_context)
    index = json.loads(note.split("\n", 1)[1])
    assert index["installed_pages"] == [[1, "application", 1, 101], [2, "application/example.py", 1, 151]]
    assert "Original historical source code" not in note
    assert len(note.encode()) < len(overview.encode()) // 4


def test_tiny_directory_does_not_trigger_a_larger_archive():
    page = directory()
    result = page.output["operation_result"]
    assert isinstance(result, dict)
    result.update(entries=[{"kind": "directory", "path": "application/small"}], truncated=False, next_line=None)
    history = (page, _working_note("saved", 1, "Located relevant source."), _latest())
    assert Model._receipt_context_selection(history, archive_discovery_reads=True) == (history, "")


def test_partial_map_accounts_for_older_pages_in_the_same_archive():
    from tests.connectors.test_connector_results import TURN
    pages = []
    for i in range(28):
        page = source()
        result = page.output["operation_result"]
        assert isinstance(result, dict)
        result["path"] = page.call.arguments["path"] = "application/" + "x" * 100 + f"{i}.py"
        pages.append(replace(page, call=replace(page.call, call_id=f"source_{i}")))
    history = (*pages, _working_note("saved", 1, "Located sources."), _latest())
    _, overview = Model._receipt_context_selection(history, archive_discovery_reads=True)
    _, _, timeline, _, _, authorize = _checkpoint_ha_read()
    route = _context_archive_route(timeline, authorize)
    note = Model._archive_read_overview(TURN, overview, route.archive_model_context)
    index = json.loads(note.split("\n", 1)[1])
    omitted = index["older_pages_omitted"]
    assert omitted > 0 and len(index["installed_pages"]) + omitted == len(pages)
    assert index["installed_pages"][0][0] == omitted and "Zoek" in note
    assert len(json.loads(overview.split("\n", 1)[1])["historical_discovery_reads"]) == len(pages)

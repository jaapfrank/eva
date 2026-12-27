"""Presentation is data from the caller, scoped to one card in a temporary board."""
import json

import pytest

from eva.operations.wall_dashboard import WallDashboardStore


def test_manual_roundtrip_changes_only_requested_card(tmp_path):
    store = WallDashboardStore(tmp_path / "wall-dashboard-config.json")
    before = store.load()["widgets"]
    assert all("presentation" not in w for w in before)
    edit = {"actie": "beheer_widget", "widget": "calendar"}
    data = {".widget-title": {"font-weight": "600", "color": "#556677"}}
    result = store.handle_mcp_tool({**edit, "stijl_json": json.dumps(data)})
    assert result["opgeslagen"] and not result["weergave_bevestigd"]
    reopened = WallDashboardStore(store.config_path)
    reopened.handle_mcp_tool({**edit, "stijl_json": ""})
    after = reopened.handle_mcp_tool({"actie": "overzicht"})["wandscherm"]["widgets"]
    assert after == [{**w, "presentation": data, "presentation_id": result["widget"]["presentation_id"]}
                     if w["type"] == "calendar" else w for w in before]
    undo = reopened.handle_mcp_tool({**edit, "stijl_json": json.dumps(result["vorige_opmaak"])})
    assert undo["vorige_opmaak"] == data
    restored = reopened.load()["widgets"]
    assert next(w for w in restored if w["type"] == "calendar").pop("presentation_id") != result["widget"]["presentation_id"]
    assert restored == before


@pytest.mark.parametrize("value", [
    "not json", "[]", '{"a":{"color":"url(https://example.org)"}}', '{"html *":{"color":"red"}}',
    '{"a":{"position":"fixed"}}', '{"a[title]":{"display":"grid"}}', '{"a":{}}',
    '{"body, .x":{"font-style":"italic"}}', '{"a":{"color":5}}',
])
def test_bad_input_never_partially_commits(tmp_path, value):
    store = WallDashboardStore(tmp_path / "wall-dashboard-config.json")
    result = store.handle_mcp_tool({"actie": "beheer_widget", "widget": "calendar", "titel": "Demo", "stijl_json": value})
    assert not result["ok"] and not store.config_path.exists()


def test_counts_only_current_revision_and_only_after_device_receipt(tmp_path):
    from types import SimpleNamespace
    from eva.operations.widget_presentation import report

    store = WallDashboardStore(tmp_path / "wall-dashboard-config.json")
    service = SimpleNamespace(_wall_dashboard_store=lambda slug: store)
    edit = {"actie": "beheer_widget", "widget": "calendar", "stijl_json": '{".widget-title":{"font-weight":"600"}}'}
    widget = store.handle_mcp_tool(edit)["widget"]
    event = {"revision": widget["presentation_id"], "widget": "calendar", "counts": [0]}
    def read():
        return store.handle_mcp_tool({"actie": "overzicht"})["schermcontrole"]["calendar"]

    assert not read()["ontvangen"]
    assert not report(service, {**event, "counts": ["text"]})["ok"]
    assert report(service, event)["ok"] and not read()["alle_selectoren_geraakt"]
    assert report(service, {**event, "counts": [1]})["ok"] and read()["alle_selectoren_geraakt"]
    store.handle_mcp_tool({"actie": "beheer_widget", "widget": "calendar", "zichtbaar": "nee"})
    assert not read()["ontvangen"]
    undo = store.handle_mcp_tool({**edit, "zichtbaar": "ja", "stijl_json": "{}"})
    assert not report(service, event)["ok"] and not read()["ontvangen"]
    assert report(service, {**event, "revision": undo["widget"]["presentation_id"], "counts": []})["ok"]
    assert read()["gewist"] and not read()["alle_selectoren_geraakt"]

import json

from tools.report_model_requests import summarize


def row(group=1, index=1, phase=0, **changes):
    return json.dumps(dict(dict(event="eva_model_transport", request_group=group, request_index=index,
                                 phase_index=phase, model="gpt-6.3-astra", route="sdk", input_tokens=100, output_tokens=5,
                                 cached_input_tokens=20, duration_ms=10, content="CANARY"), **changes))


def test_cache_weighted_only_by_covered_input_and_valid_values():
    result = summarize([row(), row(2, cached_input_tokens=None, input_tokens=10000),
                        row(3, input_tokens=300, cached_input_tokens=0), row(4, cached_input_tokens=True),
                        row(5, cached_input_tokens=101), row(6, input_tokens=None, duration_ms=-1)])
    total = result["all"]
    assert total["requests"] == 6 and total["usage_known"] == 5 and total["duration_known"] == 5
    assert total["input_tokens"] == 10600 and total["output_tokens"] == 25
    assert total["cache_known"] == 2 and total["cache_hits"] == 1
    assert total["cache_measured_input_tokens"] == 400 and total["cache_read_percent"] == 5
    assert result["follow_up"]["cache_hits"] is result["follow_up"]["duration_ms_sum"] is None
    assert "CANARY" not in json.dumps(result)


def test_interleaving_retry_gap_threshold_and_duplicates():
    result = summarize([row(), row(2), row(3), row(4), row(5), row(1, 2, input_tokens=200),
                        row(1, 3, 1, input_tokens=1699, tools_changed=0), row(1, 3, 1),
                        row(2, 2, 1, input_tokens=1600, tools_changed=1), row(3, 3, 1),
                        row(4, 2, 1, model="other"), row(5, 2, 1, input_tokens=None), row(1, 4, 1)])
    assert result["phase_one_pairs"] == 2 and result["growth_below_1500"] == 1
    assert result["maximum_growth_tokens"] == 1500 and result["duplicate_or_out_of_order"] == 1
    assert result["follow_up"]["catalog_compared"] == 2 and result["follow_up"]["catalog_changed"] == 1


def test_legacy_and_invalid_records_never_invent_zero_measurements():
    result = summarize(["noise", "{eva_model_transport", row(request_group=None), row(phase=True),
                        row(input_tokens=0, cached_input_tokens=0)])
    assert result["unscoped_records"] == 2
    assert result["maximum_growth_tokens"] is result["all"]["cache_read_percent"] is None
    assert result["all"]["cached_input_tokens"] == 0 and result["all"]["cache_known"] == 1


def test_retry_cannot_replace_unknown_first_request_and_history_is_bounded():
    result = summarize([row(), row(1, 2, 1, input_tokens=None), row(1, 3, 1)])
    assert result["phase_one_pairs"] == 0
    assert result["follow_up"]["usage_known"] == 1
    assert summarize(row(i) for i in range(1027))["groups_evicted"] == 3


def test_growth_and_hit_must_apply_to_the_same_first_follow_up_not_to_a_retry():
    lines = [row(i) for i in range(5)]
    lines += [
        row(0, 2, 1, tools_changed=0, input_tokens=1599, cached_input_tokens=0),
        row(0, 3, 1, tools_changed=0, cached_input_tokens=80),
        row(1, 2, 1, tools_changed=0, input_tokens=1600, cached_input_tokens=220),
        row(2, 2, 1, tools_changed=1, tool_set_changed=1, input_tokens=1599, cached_input_tokens=1200),
        row(3, 2, 1, tools_changed=1, tool_set_changed=1, cached_input_tokens=None),
        row(4, 2, 1, tools_changed=1, tool_set_changed=1, cached_input_tokens=101),
    ]
    by = summarize(lines)["phase_one_by_catalog"]
    same = by["unchanged"]
    assert same["requests"] == same["cache_known"] == 2
    assert same["cache_hits"] == same["growth_below_1500"] == 1
    assert same["cache_hit_and_growth_below_1500"] == 0
    assert same["cache_read_percent"] == round(22000 / 3199, 2)
    changed = by["membership_changed"]
    assert changed["requests"] == 3 and changed["cache_known"] == 1
    assert changed["cache_hit_and_growth_below_1500"] == 1
    assert changed["maximum_growth_tokens"] == 1499
    assert by["unknown"]["cache_hit_and_growth_below_1500"] is None


def test_catalog_comparison_partition_and_content_free_unknowns():
    lines = [row(i, model="gpt-6-sol") for i in range(9)]
    flags = [
        {"tools_changed": 1, "tool_set_changed": 0, "tool_order_changed": 1},
        {"tools_changed": 1, "tool_set_changed": 0, "tool_order_changed": 0},
        {"tools_changed": 1, "tool_set_changed": 0}, {"tools_changed": True},
        {"tools_changed": 0, "tool_set_changed": 1}, {"tools_changed": 1, "tool_set_changed": "CANARY"},
        {"tools_changed": 1, "tool_set_changed": 1, "tool_order_changed": 1},
    ]
    lines.extend(row(i, 2, 1, model="gpt-6-sol", cached_input_tokens=None, **change) for i, change in enumerate(flags))
    lines.extend([row(7, 3, 1, model="gpt-6-sol"), row(8, 2, 1)])
    report = summarize(lines)
    by = report["phase_one_by_catalog"]
    assert by["order_changed"]["requests"] == by["definition_changed"]["requests"] == 1
    assert by["unknown"]["requests"] == 5
    assert by["unknown"]["cache_hit_and_growth_below_1500"] is None
    assert report["phase_one_pairs"] == sum(b["requests"] for b in by.values()) == 7
    assert "CANARY" not in json.dumps(report)


def test_cache_coverage_below_the_limit_cannot_be_borrowed_from_high_growth():
    result = summarize([row(1), row(2), row(1, 2, 1, tools_changed=0, cached_input_tokens=None),
                        row(2, 2, 1, tools_changed=0, input_tokens=1600, cached_input_tokens=80)])
    same = result["phase_one_by_catalog"]["unchanged"]
    assert same["cache_known"] == 1 and same["growth_below_1500"] == 1
    assert same["cache_known_below_1500"] == 0
    assert same["cache_hit_and_growth_below_1500"] is None


def test_a_phase_regression_cannot_generate_another_first_transition():
    result = summarize([row(), row(index=2, phase=1), row(index=3), row(index=4, phase=1)])
    assert result["phase_one_pairs"] == 1
    assert result["duplicate_or_out_of_order"] == 1
    assert result["initial"]["requests"] == 1 and result["follow_up"]["requests"] == 2


def test_route_change_does_not_count_as_a_cache_result_for_the_same_route():
    records = [
        row(), row(index=2, phase=1, route="research", tools_changed=0),
        row(2), row(2, 2, 1, model="gpt-6-sol"),
        row(3), row(3, 2, 1, tools_changed=0, input_tokens=1300),
        row(4, route="direct"), row(4, 2, 1, route="direct", tools_changed=0, input_tokens=1700),
        row(5, route="sdk", model="gpt-6-sol"),
    ]
    report = summarize(records)
    assert report["phase_one_pairs"] == 2 and report["growth_below_1500"] == 1
    assert report["phase_one_exclusions"] == {"route_change": 1, "model_change": 1, "unknown": 0}
    assert report["all"]["requests"] == 9
    parts = {(part["model"], part["route"]): part for part in report["by_model_route"]}
    sdk = parts["gpt-6.3-astra", "sdk"]
    assert sdk["initial"]["requests"] == 3 and sdk["follow_up"]["requests"] == 1
    assert sdk["initial"]["duration_ms_sum"] == 30
    assert sdk["phase_one"]["cache_hit_and_growth_below_1500"] == 1
    assert parts["gpt-6.3-astra", "direct"]["phase_one"]["maximum_growth_tokens"] == 1600
    assert parts["gpt-6.3-astra", "research"]["phase_one"]["requests"] == 0
    assert parts["gpt-6-sol", "sdk"]["follow_up"]["requests"] == 1
    assert sum(part["phase_one"]["requests"] for part in parts.values()) == report["phase_one_pairs"]


def test_unknown_routes_and_models_are_never_printed_or_paired():
    lines = []
    for i, patch in enumerate([{"model": "CANARY"}, {"route": "CANARY"}, {"model": None},
                               {"route": None}, {"model": ["CANARY"]}, {"route": {"CANARY": 3}}]):
        lines += [row(i, 1, 0, **patch), row(i, 2, 1, **patch)]
    report = summarize(lines)
    assert "CANARY" not in json.dumps(report)
    assert report["phase_one_pairs"] == 0 and report["phase_one_exclusions"]["unknown"] == 6
    assert report["all"]["requests"] == report["unclassified_requests"] == 12
    assert not report["by_model_route"]


def test_real_measurement_dispatches_do_not_substitute_retry_after_route_change():
    from eva.application.request_measurement import RequestMeasurement, request_phase, request_series

    records = []

    def dispatch(route):
        meter = RequestMeasurement({"model": "gpt-6.3-astra", "tools": []}, route=route)
        meter.usage(100, 8, 75)
        meter.finish()
        records.append(json.dumps(dict(event="eva_model_transport", **meter.observation())))

    with request_series():
        with request_phase():
            dispatch("sdk")
        with request_phase():
            dispatch("research")
            dispatch("sdk")
    report = summarize(records)
    assert report["phase_one_exclusions"]["route_change"] == 1
    assert report["phase_one_pairs"] == 0
    assert report["follow_up"]["cache_hits"] == 2
    assert all(part["phase_one"]["cache_hits"] is None for part in report["by_model_route"])


def test_measurement_coverage_legacy_invalid_and_zero_are_distinct():
    report = summarize([row(), row(2, instruction_characters=True), row(3, instruction_characters=0),
                        row(4, instruction_characters=-1), row(5, instruction_characters=123),
                        row(6, event="eva_model_phase", completed=True, requests=1),
                        row(7, event="eva_model_turn", completed_phases=2, requests=1)])
    assert report["all"]["instructions_known"] == 2
    assert report["all"]["instruction_characters_sum"] == 123
    assert report["follow_up"]["instruction_characters_sum"] is None
    assert report["model_phases"]["initial"]["phases"] == report["completed_turns"]["turns"] == 0


def test_completed_transport_is_scoped_to_complete_conversation_requests():
    turn = row(1, event="eva_model_turn", requests=3, completed_phases=2)
    result = summarize([
        row(1), row(2), row(2, 2, 1, input_tokens=9999), row(1, 2, 0), row(1, 3, 1, input_tokens=300),
        turn, turn, row(3), row(3, 3, 1), row(3, event="eva_model_turn", requests=3, completed_phases=2),
        row(4, event="eva_model_turn", requests=1, completed_phases=1), row(5), row(5, 2),
        row(5, event="eva_model_turn", requests=1, completed_phases=1),
    ])
    linked = result["completed_turn_transport"]
    assert linked["matched_turns"] == 1 and linked["unmatched_turns"] == 3
    assert linked["initial"]["requests"] == 2 and linked["initial"]["duration_ms_sum"] == 20
    assert linked["follow_up"]["requests"] == 1 and linked["follow_up"]["input_tokens"] == 300
    assert linked["phase_one"]["maximum_growth_tokens"] == 200
    assert linked["phase_one"]["cache_hit_and_growth_below_1500"] == 1
    assert result["maximum_growth_tokens"] == 9899
    assert "CANARY" not in json.dumps(result)


def test_incomplete_or_evicted_turn_never_borrows_a_measurement():
    turn = row(event="eva_model_turn", requests=2, completed_phases=2)
    report = summarize([row(), *(row(i) for i in range(2, 1026)), row(1, 2, 1), turn])
    linked = report["completed_turn_transport"]
    assert (linked["matched_turns"], linked["unmatched_turns"]) == (0, 1)
    assert linked["phase_one"]["cache_hits"] is None
    assert linked["initial"]["duration_ms_sum"] is None
    assert linked["follow_up"]["cache_read_percent"] is None


def test_conflicting_dispatches_or_impossible_completed_phase_counts_are_unmatched():
    report = summarize([
        row(1, input_tokens=9999), row(1, input_tokens=111),
        row(1, event="eva_model_turn", requests=1, completed_phases=1),
        row(2), row(2, 2, 0), row(2, event="eva_model_turn", requests=2, completed_phases=2),
        row(3), row(3, 2, 0), row(3, event="eva_model_turn", requests=2, completed_phases=1),
    ])
    linked = report["completed_turn_transport"]
    assert linked["unmatched_turns"] == 2 and linked["matched_turns"] == 1
    assert linked["initial"]["input_tokens"] == 200

"""Rank fixed development evidence; never approve semantic benefit or installation."""
from __future__ import annotations

from eva.application.task_runtime import engine


WORK_STRATEGY_EVALUATION_PATH = "bootstrap/delegated_digital_runner.py"


def make_scoped_component_evaluation_binding(*, task_id, draft_step, evaluation_step,
        evaluation_call_id, spec_sha256, source_ingress_sha256, draft_thread_id,
        draft_event_payload_sha256, path, baseline_sha256, candidate_sha256, suite_sha256):
    """Bind an existing scoped action and immutable draft; this hash grants no authority."""
    return engine().component_binding(locals())


def validate_development_criteria(criteria):
    return engine().development_criteria(criteria)


def compare_development_evaluations(entries):
    """Choose only a measured development winner under identical frozen rules."""
    return engine().development_comparison(entries)

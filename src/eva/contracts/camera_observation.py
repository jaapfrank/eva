"""Shared camera evidence is bounded interpretation, never identity authority."""
from importlib import import_module

from eva.contracts.canonical_json import canonical_json_bytes


def normalize_camera_observation(value: dict) -> dict:
    return import_module("eva_text_rs").camera_evidence(value, canonical_json_bytes)

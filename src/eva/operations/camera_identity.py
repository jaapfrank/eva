"""Separate a potential local match from evidence suitable for a public name."""
from importlib import import_module

_native = import_module("eva_text_rs")
quality = _native.face_quality
correction_quality = _native.face_correction_quality
unit = _native.face_unit
cosine = _native.face_cosine
nearest_cluster = _native.face_cluster
plausible = _native.face_plausible
clear_match = _native.face_clear_match


def confirmed(faces, previous=()):
    return _native.face_confirmed(faces, previous)

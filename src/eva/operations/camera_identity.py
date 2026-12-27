"""Separate a potential local match from evidence suitable for a public name."""
from __future__ import annotations

import math


def _area(box):
    if (not isinstance(box, (list, tuple)) or len(box) != 4
            or any(type(v) is not int or not 0 <= v <= 100_000 for v in box)):
        return 0
    w, h = box[2] - box[0], box[3] - box[1]
    return w*h if min(w, h) > 0 and max(w, h) <= 2 * min(w, h) else 0


def _score(value: object, minimum: float) -> float | None:
    if type(value) is int or type(value) is float:
        if minimum <= value <= 1:
            return value
    return None


def _metrics(face) -> tuple[float, float, float] | None:
    detection = _score(face.get("det_score"), .60)
    sharp = _score(face.get("sharpness"), .42)
    pose = _score(face.get("frontal_pose"), .45)
    if detection is None or sharp is None or pose is None:
        return None
    return detection, sharp, pose


def quality(face):
    """Only measured single faces can take part in a burst comparison."""
    if not isinstance(face, dict):
        return 0.0
    area = _area(face.get("bbox"))
    metrics = _metrics(face)
    if area < 1400 or not metrics:
        return 0.0
    detection, sharp, pose = metrics
    # ArcFace aligns to a 112x112 input. A sharp edge in a tiny distant box
    # is not as useful for a correction as a genuinely detailed face.
    resolution = min(1.0, math.sqrt(area) / 112)
    return (.35*detection + .35*sharp + .30*pose) * math.sqrt(resolution)


def plausible(face):
    if not isinstance(face, dict):
        return False
    score, margin = face.get("similarity_ppm"), face.get("margin_ppm")
    return (face.get("status") == "known_candidate"
            and isinstance(face.get("person_label"), str) and bool(face["person_label"].strip())
            and quality(face) > 0
            and type(score) is int and 340_000 <= score <= 1_000_000
            and type(margin) is int and 65_000 <= margin <= 2_000_000)


def clear_match(face):
    # Same single-frame similarity and separation required by presence fusion.
    return (plausible(face) and face["similarity_ppm"] >= 460_000
            and face["margin_ppm"] >= 90_000)


def confirmed(faces, previous=()):
    """Two weak matches do not establish an identity, even with the same label."""
    if len(faces) != 1 or not plausible(faces[0]):
        return None
    current = faces[0]
    if not isinstance(current.get("member_id"), str) or not current["member_id"].strip():
        return None
    if current.get("role") not in ("gezin", "gezinshoofd", "familie_extern", "bekende"):
        return None
    visitor = current["role"] not in ("gezin", "gezinshoofd")
    if previous:
        if len(previous) != 1 or not plausible(previous[0]):
            return None
        prior = previous[0]
        if not all(current.get(key) == prior.get(key) for key in ("member_id", "person_label", "role")):
            return None
        if visitor:
            return current if clear_match(current) and clear_match(prior) else None
        return current if clear_match(current) or clear_match(prior) else None
    if visitor and current["similarity_ppm"] < 600_000:
        return None
    return current if clear_match(current) else None

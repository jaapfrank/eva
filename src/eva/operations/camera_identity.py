"""Separate a potential local match from evidence suitable for a public name."""
from __future__ import annotations

import math


def _area(box):
    if (not isinstance(box, (list, tuple)) or len(box) != 4
            or any(type(v) is not int or not 0 <= v <= 100_000 for v in box)):
        return 0
    w, h = box[2] - box[0], box[3] - box[1]
    return w*h if min(w, h) > 0 and max(w, h) <= 2 * min(w, h) else 0


def _metrics(face, default):
    detection, sharp, pose = (face.get(k, default) for k in ("det_score", "sharpness", "frontal_pose"))
    if (type(detection) not in (int, float) or type(sharp) not in (int, float)
            or type(pose) not in (int, float)
            or not (.60 <= detection <= 1 and .42 <= sharp <= 1 and .45 <= pose <= 1)):
        return None
    return detection, sharp, pose


def quality(face):
    """Only measured single faces can take part in a burst comparison."""
    if not isinstance(face, dict):
        return 0.0
    area = _area(face.get("bbox"))
    metrics = _metrics(face, 0)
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
    score, margin = face.get("similarity_ppm"), face.get("margin_ppm", 1_000_000)
    return (face.get("status") == "known_candidate"
            and isinstance(face.get("person_label"), str) and bool(face["person_label"].strip())
            and ("bbox" not in face or _area(face["bbox"]) >= 1400)
            and type(score) is int and 340_000 <= score <= 1_000_000
            and type(margin) is int and margin >= 65_000
            and _metrics(face, 1) is not None)


def clear_match(face):
    # Same single-frame similarity and separation required by presence fusion.
    return (plausible(face) and face["similarity_ppm"] >= 460_000
            and face.get("margin_ppm", 1_000_000) >= 90_000)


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
    if visitor and (not quality(current) or "margin_ppm" not in current):
        return None
    if previous:
        if len(previous) != 1 or not plausible(previous[0]):
            return None
        prior = previous[0]
        if (not all(current.get(key) == prior.get(key) for key in ("member_id", "person_label", "role"))
                or not all(quality(face) and "margin_ppm" in face for face in (current, prior))):
            return None
        if visitor:
            return current if clear_match(current) and clear_match(prior) else None
        return current if clear_match(current) or clear_match(prior) else None
    if visitor and current["similarity_ppm"] < 600_000:
        return None
    return current if clear_match(current) else None

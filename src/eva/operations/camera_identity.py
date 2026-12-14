"""Separate a potential local match from evidence suitable for a public name."""
from __future__ import annotations


def plausible(face):
    box = face.get("bbox")
    if box is not None and (len(box) != 4 or box[2] <= box[0] or box[3] <= box[1]
                            or (box[2] - box[0]) * (box[3] - box[1]) < 1400):
        return False
    return (face.get("status") == "known_candidate" and bool(face.get("person_label"))
            and int(face.get("similarity_ppm") or 0) >= 340_000
            and int(face.get("margin_ppm", 1_000_000)) >= 65_000
            and float(face.get("det_score", 1)) >= 0.60
            and float(face.get("sharpness", 1)) >= 0.42
            and float(face.get("frontal_pose", 1)) >= 0.45)


def clear_match(face):
    # Same single-frame similarity and separation required by presence fusion.
    return (plausible(face) and int(face["similarity_ppm"]) >= 460_000
            and int(face.get("margin_ppm", 1_000_000)) >= 90_000)


def confirmed(faces, previous=()):
    """Never address an entire group by the name of the highest scoring face."""
    if len(faces) != 1 or not plausible(faces[0]):
        return None
    current = faces[0]
    visitor = current.get("role") not in {"gezin", "gezinshoofd"}
    if visitor and not all(k in current for k in ("member_id", "margin_ppm", "bbox", "sharpness", "frontal_pose", "det_score")):
        return None
    if len(previous) == 1 and previous[0].get("status") == "known_candidate":
        prior = previous[0]
        if (not current.get("member_id") or current["member_id"] != prior.get("member_id")
                or current.get("person_label") != prior.get("person_label")):
            return None
        if visitor:
            return current if clear_match(current) and clear_match(prior) else None
        if plausible(prior):
            return current
    if visitor and int(current["similarity_ppm"]) < 600_000:
        return None
    return current if clear_match(current) else None

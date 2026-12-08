"""One wall-board privacy condition for the screen and scoped spoken reads."""
from collections.abc import Mapping
from pathlib import Path
import os


def wall_calendar_privacy_active(
    runtime_root: Path,
    model_providers_dir: Path,
    state: Mapping[str, object],
    *,
    strict: bool,
) -> bool:
    from eva.application.holostage import HoloStageManager
    from eva.operations.ha_headless_pairing import is_headless_ha_blocked

    if bool(state.get("guest_mode_active")) or is_headless_ha_blocked(runtime_root):
        return True
    if os.name == "nt" and not strict:
        return False
    try:
        return bool(HoloStageManager(model_providers_dir).biometrics.is_privacy_shield_active()[0])
    except Exception:
        # Keep the existing visual-board fallback. A voice read, unlike a
        # screen update, requires a definite decision from the privacy guard.
        return strict

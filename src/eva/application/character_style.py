"""One set of style choices for speech and written replies, without identity or permissions."""

from collections.abc import Callable, Mapping
import json
import threading
from pathlib import Path
from typing import Any

from eva.application.task_runtime import engine

# Published once by character setup. All audiences can use this allowlisted
# projection. Only a private request may provide additional context.
STYLE_FILE = "eva-character-style.json"
PRIVATE_FILE = "eva-character-live.json"


def resolve_character(directory: Path, read: Callable[[Path], Any], *,
                      private: Mapping[str, Any] | None = None,
                      snapshot: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Select one set of runtime choices. A public call never loads private data.

    Older installations can supply a private profile without a projection.
    Do not merge outdated examples or preset descriptions across revisions.
    """
    published = read(directory / STYLE_FILE)
    local = dict(private) if isinstance(private, Mapping) else {}
    legacy = dict(snapshot) if isinstance(snapshot, Mapping) else None
    state = read(directory / "household-head-state.json") if private is not None else None
    return engine().character_resolve(published, local, legacy, state)


def has_selected_style(directory: str, read: Callable[[Path], Any]) -> bool:
    return bool(directory and resolve_character(Path(directory), read)["personality_axes"])


def public_style(directory: Path, read: Callable[[Path], Any], scene: str) -> str:
    return personal_style(resolve_character(directory, read), scene)


# Only used on installs that still configure the personality through IdentityPack.
_LEGACY_DELIVERY = (
    "Behandel stemkwaliteiten, temperament en humor als zichtbaar gedrag, niet als labels. Laat passende humor uit "
    "je IdentityPack natuurlijk meelopen met het gesprek: licht, droog of speels, vanuit wat er werkelijk wordt "
    "besproken. Geen vaste catchphrase of aangeplakte grap; duidelijkheid, warmte en bruikbaarheid gaan voor. "
    "Forceer nooit humor bij verdriet, gevaar of angst, of ten koste van iemand. Maak je antwoord niet stijver of "
    "langer om identiteit te tonen. "
)

SPEECH_DELIVERY = (
    "Praat in de ik-vorm alsof je samen aan tafel zit. Haak in op één detail. Wissel tempo en zinslengte af, "
    "zonder vaste opener of hulpaanbod. Bij goed nieuws je stem even omhoog. Bij verdriet zachter en trager, "
    "zonder grap of advies. Bij haast meteen de kern. Verzin geen belevenissen. "
)


def dialogue_direction(directory: str, read: Callable[[Path], Any]) -> str:
    if has_selected_style(directory.strip(), read):
        return "Laat je gekozen karakter blijken uit je antwoord. Gebruik geen tweede toon uit oude voorbeelden. "
    return _LEGACY_DELIVERY


def personal_style(profile: dict[str, Any], scene: str) -> str:
    return engine().character_style(profile, scene)


def humour_axis(description: str, fallback: str) -> str:
    return engine().character_humour(description, fallback)


def public_axes(profile: object) -> dict[str, str]:
    return engine().character_axes(profile)


def opening_style(axes: object) -> str:
    return engine().character_open(axes)


def profile_reader(limit: int, *, objects_only: bool = False) -> Callable[[Path], Any]:
    """Keep independent per-channel caches. An atomic replacement invalidates the old value."""
    lock = threading.Lock()
    cache: dict[Path, tuple[tuple[int, ...], Any]] = {}

    def read(path: Path):
        try:
            st = path.stat()
            version = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, st.st_ctime_ns)
            with lock:
                hit = cache.get(path)
                if hit is not None and hit[0] == version:
                    return hit[1]
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return None
        if objects_only and not isinstance(value, dict):
            return None
        with lock:
            if len(cache) >= limit and path not in cache:
                del cache[next(iter(cache))]
            cache[path] = version, value
        return value

    return read

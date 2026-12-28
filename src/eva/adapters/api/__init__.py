"""Channel-neutral HTTP adapter for the Living Core."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .app import MemoryRecallRuntime, RuntimeHealth, create_app

__all__ = ["MemoryRecallRuntime", "RuntimeHealth", "create_app"]


def __getattr__(name: str):
    """Keep the core dashboard and routes out of wall-only processes."""
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from . import app

    return getattr(app, name)

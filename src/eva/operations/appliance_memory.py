"""Local opt-ins for appliance memory use. Keep the vendor image intact."""
from pathlib import Path


def _enabled(root: Path, name: str) -> bool:
    flag = root / name
    return flag.is_file() and not flag.is_symlink()


def postgres_cache_mb(root: Path, default_mb: int) -> int:
    return min(64, default_mb) if _enabled(root, "postgres-cache-64mb") else default_mb


def hindsight_allocator_env(root: Path) -> tuple[str, ...]:
    """Return large temporary buffers to Linux without capping resident models."""
    if not _enabled(root, "hindsight-allocator-trim"):
        return ()
    return (
        '      MALLOC_ARENA_MAX: "2"',
        '      MALLOC_MMAP_THRESHOLD_: "131072"',
        '      MALLOC_TRIM_THRESHOLD_: "131072"',
    )

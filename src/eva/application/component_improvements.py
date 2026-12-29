"""Read packaged implementation and draft a patch without changing running code."""
from pathlib import Path

from eva.application.task_runtime import engine


_INSTALLED_ROOT = Path(__file__).resolve().parents[1]


def _active_sources(root: Path):
    # Worktrees and independent review copies must keep their own exact bytes.
    from eva.operations.aide2_source import ACTIVE_SOURCES
    return ACTIVE_SOURCES if root == _INSTALLED_ROOT else {}


def component_source(root, relative):
    engine().component_path(relative)
    target = root / relative
    for part in [target, *target.parents]:
        if part == root:
            break
        if part.is_symlink():
            raise ValueError("component source cannot follow symbolic links")
    active = _active_sources(root).get(relative)
    if active is not None:
        # Only the trusted loader can replace an exact module, never a caller.
        if (not relative.endswith(".py") or active.resolve(strict=True) != active
                or active.parts[-len(Path(relative).parts):] != Path(relative).parts):
            raise ValueError("active component differs or uses a symbolic link")
        return active
    target = target.resolve(strict=True)
    if not target.is_relative_to(root.resolve(strict=True)):
        raise ValueError("component source escapes installed package")
    return target


class UnsupportedComponentSource(ValueError):
    """A safe installed path is outside the component reader's file contract."""


def _readable_source(target: Path) -> bool:
    return target.suffix == ".py" and target.is_file() and target.stat().st_size <= 1_048_576


def read_component(root, path, start_line=1):
    target = component_source(root, path)
    if type(start_line) is not int or start_line < 1:
        raise ValueError("source line must be positive")
    if target.is_dir():
        entries = {p.relative_to(root).as_posix(): p for p in target.iterdir()
                   if not p.is_symlink() and p.name != "__pycache__"}
        for name in _active_sources(root):
            if (root / name).parent == target:
                try:
                    entries[name] = component_source(root, name)
                except (OSError, ValueError):
                    entries.pop(name, None)  # Never advertise a stale base copy.
        children = [{"path": name, "kind": "directory" if child.is_dir() else "python"}
                    for name, child in sorted(entries.items()) if child.is_dir() or _readable_source(child)]
        end = start_line + 99
        return {"kind": "directory", "path": path, "entries": children[start_line - 1:end],
                "truncated": len(children) > end, "next_line": end + 1 if len(children) > end else None}
    if not _readable_source(target):
        raise UnsupportedComponentSource("component source must be a bounded Python file")
    raw = target.read_bytes()
    return read_component_content(path, raw, start_line=start_line)


def read_component_content(path, raw, *, start_line=1):
    """Read a host-resolved source; the caller owns artifact authority."""
    return engine().component_content(path, raw, start_line)


def draft_component(root, arguments, *, parent=None):
    target = component_source(root, arguments["path"])
    if target.suffix != ".py" or not target.is_file() or target.stat().st_size > 65536:
        raise ValueError("drafts support Python components up to 64 KiB")
    return draft_component_content(arguments, target.read_bytes(), parent=parent)


def draft_component_content(arguments, raw, *, parent=None, source_target=None):
    """Draft against exact host-resolved bytes using the same lineage rules."""
    return engine().component_draft(arguments, raw, parent, source_target)


def prepare_component_release(draft, report):
    """Bind a reviewable installation input; process success is not measured gain."""
    return engine().component_release(draft, report)


def bind_selected_release(package, selection):
    """Freeze the exact measured winner; selection is not final approval."""
    return engine().component_bind_release(package, selection)


def installed_source_page(arguments, output) -> bool:
    """Only recognize bounded, literal pages of the installed reader in historical context."""
    return engine().installed_source_page(arguments, output)

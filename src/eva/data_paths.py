"""Runtime data locations shared by host and isolated deployments."""

from __future__ import annotations

import os
from pathlib import Path


LEGACY_RUNTIME_ROOT = Path("/var/lib/eva2-local")
LEGACY_WIZARD_WORKSPACE = Path("/var/lib/eva2-appliance")
_SUBSCRIPTION_STATE = "subscription-llm-state.json"


def configured_data_dir() -> Path | None:
    raw = os.environ.get("EVA_DATA_DIR", "").strip()
    if not raw:
        return None
    configured = Path(raw)
    if not configured.is_absolute():
        raise ValueError("EVA_DATA_DIR must be an absolute installation directory")
    resolved = configured.resolve()
    if resolved == Path(resolved.anchor):
        raise ValueError("EVA_DATA_DIR cannot be the filesystem root")
    return resolved


def runtime_data_dir(*, legacy_override: str | None = None) -> Path:
    return configured_data_dir() or (Path(legacy_override) if legacy_override else LEGACY_RUNTIME_ROOT)


def wizard_workspace(runtime_root: Path | None = None) -> Path:
    isolated = configured_data_dir()
    if isolated is None:
        return LEGACY_WIZARD_WORKSPACE
    return (runtime_root if runtime_root is not None else isolated) / "wizard"


def wizard_codex_auth_file(runtime_root: Path) -> Path:
    if configured_data_dir() is not None:
        return runtime_root / "private" / "codex" / "auth.json"
    return Path.home() / ".codex" / "auth.json"


def appliance_state_candidates(runtime_root: Path, *, include_legacy_workspace: bool = True) -> tuple[Path, ...]:
    if configured_data_dir() is not None:
        # Do not search sibling volumes or known host paths from an isolated installation.
        return (wizard_workspace(runtime_root) / "appliance-state.json",)
    names = ("eva2-appliance", "workspace") if include_legacy_workspace else ("eva2-appliance",)
    return tuple(runtime_root.parent / name / "appliance-state.json" for name in names)


def model_provider_dir() -> Path:
    explicit = os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY", "").strip()
    return Path(explicit) if explicit else runtime_data_dir() / "work" / "model-providers"


def core_model_provider_dir() -> Path:
    explicit = os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY", "").strip()
    if explicit:
        return Path(explicit)
    isolated = configured_data_dir()
    if isolated is not None:
        return isolated / "work" / "model-providers"
    return Path("/var/lib/eva/work/model-providers")


def subscription_state_file() -> Path:
    """Honor explicit settings; never fall back to another install in isolated mode."""
    explicit = [
        Path(raw) for key in ("EVA_SUBSCRIPTION_LLM_STATE_FILE", "EVA_SUBSCRIPTION_STATE_FILE")
        if (raw := os.environ.get(key, "").strip())
    ]
    if os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY", "").strip():
        explicit.append(model_provider_dir() / _SUBSCRIPTION_STATE)
    if configured_data_dir() is not None:
        # No read or write to a host/tmp fallback if the selected volume is not ready.
        return explicit[0] if explicit else model_provider_dir() / _SUBSCRIPTION_STATE

    for path in explicit:
        try:
            if path.is_file():
                return path
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if os.access(path.parent, os.W_OK):
                return path
        except OSError:
            continue

    candidates = [
        LEGACY_RUNTIME_ROOT / "work" / "model-providers" / _SUBSCRIPTION_STATE,
        Path("/var/lib/eva/work/model-providers") / _SUBSCRIPTION_STATE,
        Path("/var/lib/eva/work") / _SUBSCRIPTION_STATE,
    ]
    for path in candidates:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    for path in candidates:
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if os.access(path.parent, os.W_OK):
                return path
        except OSError:
            continue
    return candidates[0]


def ha_runtime_paths(root: Path, url: str, token_file: str, *, camera: bool = False) -> tuple[str, str]:
    """Resolve missing service paths. Leave token handling to the authorized caller."""
    path = root / "runtime.env"
    if (not url or not token_file) and path.is_file() and not (camera and path.is_symlink()):
        from eva.adapters.local_tokenizer import native_text
        raw = path.read_text(encoding="utf-8", errors="replace" if camera else "ignore")
        values = native_text().runtime_settings(raw, "camera" if camera else "ha")
        url = url or values.get("EVA_HOME_ASSISTANT_URL", "")
        token_file = token_file or values.get("EVA_HOME_ASSISTANT_TOKEN_FILE", "")
    if not token_file:
        path = root / "secrets" / "home-assistant-token"
        if path.is_file():
            token_file = str(path)
    return url, token_file

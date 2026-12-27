"""On-demand school view for paired wall displays. Never include a record in kiosk HTML."""
from datetime import UTC, datetime
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

_PATH = "/internal/v1/appliance/wall-dashboard/school"
_SCRIPT = f'<script defer src="{_PATH}.js"></script>'
_HEADERS = {"Cache-Control": "private, no-store", "Vary": "Cookie",
            "X-Content-Type-Options": "nosniff", "Cross-Origin-Resource-Policy": "same-origin"}


def _display(service, request, cookie):
    from eva.bootstrap.school_day import school_config
    try:
        cfg = school_config()
        if not cfg or cfg.get("wall") is not True:
            return None
        key = service._session_key_sha256(request.cookies[cookie])
        with service._lock:
            device = service._paired_devices.get(key)
            if device is not None:
                grants = cfg.get("display_grants")
                if (device.form_factor == "main_display" and isinstance(grants, list)
                        and device.grant_id in grants):
                    return cfg
                return None
            # Before device grants existed, these sessions had no form factor.
            # Only explicitly enrolled session digests may use this fallback.
            approved = cfg.get("legacy_displays")
            if (isinstance(approved, list) and key in approved
                    and " EvaUnifiDisplay/" in request.headers.get("user-agent", "")):
                return cfg
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        pass
    return None


def _require_student(service, cfg):
    from eva.application.household_head_settings import HouseholdHeadSettings
    from eva.bootstrap.school_day import active_student
    from eva.operations.wall_dashboard import wall_guest

    if wall_guest(service, service._load_state()):
        raise HTTPException(403, headers=_HEADERS)
    now = datetime.now(UTC)
    settings = service._model_providers_dir()
    if not active_student(HouseholdHeadSettings(settings).status(now=now)["members"], cfg):
        raise HTTPException(403, headers=_HEADERS)
    return settings


def _read(service, cfg):
    settings = _require_student(service, cfg)
    now = datetime.now(UTC)
    body = _overview(settings, cfg, now)
    if _require_student(service, cfg) != settings:
        raise HTTPException(403, headers=_HEADERS)
    return body


def _overview(settings, cfg, now):
    from eva.bootstrap.school_day import snapshot, visible_grades

    member = settings, cfg["principal"], cfg["student"], None, cfg["binding"]
    doc = snapshot(member, now)
    if not doc:
        # A profile lock can outlive the browser. Do not infer an active login.
        root = Path(cfg["directory"])
        profile = root / "profile"
        if (doc == {} and cfg.get("sync") is True and root.is_absolute() and not root.is_symlink()
                and not root.stat().st_mode & 0o077 and profile.is_dir() and not profile.is_symlink()
                and (profile / "SingletonLock").is_symlink()):
            return {"available": False, "reason": "profile_locked"}
        return {"available": False}
    return {"available": True, "student": doc["student"], "checked_at": doc["checked_at"],
            "sections": doc["sections"], "lessons": doc.get("lessons", []),
            "work": doc.get("work", []), "grades": visible_grades(cfg, doc, now)}


def install_wall_school(app, service, require_session, same_origin, cookie, assets):
    def authorize(request):
        require_session(request)
        same_origin(request)
        cfg = _display(service, request, cookie)
        if not cfg or request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
            raise HTTPException(403, headers=_HEADERS)
        return cfg

    @app.get(_PATH + ".js")
    def school_script(request: Request):
        cfg = authorize(request)
        # During migration the operator can retire unused legacy enrollments.
        # Record only the list position, never a cookie, digest or school data.
        legacy = cfg.get("legacy_displays", [])
        key = service._session_key_sha256(request.cookies[cookie])
        slot = legacy.index(key) if isinstance(legacy, list) and key in legacy else "managed"
        print("Eva school display script requested", slot, flush=True)
        return FileResponse(assets / "eva-school.js", media_type="application/javascript", headers=_HEADERS)

    @app.get(_PATH)
    def school(request: Request):
        cfg = authorize(request)
        try:
            body = _read(service, cfg)
        except (OSError, KeyError, TypeError, ValueError, AttributeError):
            body = {"available": False}
        if authorize(request) != cfg:
            raise HTTPException(403, headers=_HEADERS)
        return JSONResponse(body, headers=_HEADERS)

    def page(request, html):
        if _display(service, request, cookie):
            return html.replace("</head>", _SCRIPT + "</head>", 1)
        return html

    return page

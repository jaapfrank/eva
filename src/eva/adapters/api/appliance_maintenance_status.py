"""Expose only an installation-level busy bit to the native host updater."""

from collections.abc import Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from eva.adapters.api.dashboard_access import DashboardAccess
from eva.contracts.appliance_maintenance_status import CORE_MAINTENANCE_STATUS_PATH


def install_appliance_maintenance_status(
    app: FastAPI, *, access: DashboardAccess, is_active: Callable[[], bool],
) -> None:
    @app.get(CORE_MAINTENANCE_STATUS_PATH, include_in_schema=False)
    def maintenance_work_active(request: Request) -> JSONResponse:
        access.require_local_work(request)
        headers = {"Cache-Control": "no-store"}
        try:
            active = is_active()
        except Exception as exc:
            raise HTTPException(503, "Core work status unavailable", headers=headers) from exc
        if not isinstance(active, bool):
            raise HTTPException(503, "Core work status unavailable", headers=headers)
        return JSONResponse({"active": active}, headers=headers)

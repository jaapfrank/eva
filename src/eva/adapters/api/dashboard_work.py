"""Thin owner dashboard adapter for the existing delegated-work lifecycle."""
from posixpath import normpath
from urllib.parse import unquote

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from eva.adapters.api.dashboard_initiatives import require_private_view
from eva.application.task_runtime import engine


DASHBOARD_WORK_RETURN_PREFIX = "/internal/v1/dashboard/work/return"


def is_private_work_path(path: str) -> bool:
    # ASGI has already decoded the browser path. Treat a further decoding
    # consistently with the upstream HTTP server before forwarding it.
    clean = normpath(unquote(path))
    return (
        clean == "/internal/v1/dashboard/work"
        or clean.startswith("/internal/v1/dashboard/work/")
        or clean == "/internal/v1/dashboard/conversation/work"
        or clean.startswith("/internal/v1/dashboard/owned-packages/")
    )


def install_dashboard_work(app, *, access, runtime):
    from eva.adapters.api.dashboard_agentmail import install_dashboard_agentmail
    install_dashboard_agentmail(app, access=access, runtime=runtime)

    def check(request, route, payload, operation=""):
        if route == "return":
            access.require_local_work_return(request, operation=operation)
        else:
            access.require_local_work(request)
        try:
            return engine().dashboard_work_request(route, operation, payload, bool(request.query_params))
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    def shielded(halt):
        try:
            require_private_view()
        except HTTPException:
            if not halt:
                raise
            return True
        return False

    def invoke(request, route, payload, operation="", **options):
        work_id, halt = check(request, route, payload, operation)
        operation = operation if route == "operation" else route
        hidden = shielded(halt)
        call = getattr(runtime, "dashboard_delegated_work", None)
        if not callable(call):
            raise HTTPException(503, "owner work unavailable")
        try:
            result = call(operation, work_id, **options)
        except ValueError as error:
            raise HTTPException(422, "invalid owner work request") from error
        except Exception as error:
            raise HTTPException(503, "owner work unavailable") from error
        if not isinstance(result, dict):
            raise HTTPException(503, "owner work response unavailable")
        hidden_after = shielded(halt)
        status, result = engine().dashboard_work_response(operation, result, hidden or hidden_after)
        return JSONResponse(result, status_code=status, headers={"Cache-Control": "no-store"})

    @app.post(DASHBOARD_WORK_RETURN_PREFIX + "/{operation}")
    def work_return(request: Request, operation: str, payload: dict):
        check(request, "return", payload, operation)
        require_private_view()
        try:
            result = runtime.dashboard_delegated_work("return_"+operation, **payload)
        except Exception:
            raise HTTPException(403, "private return unavailable") from None
        require_private_view()
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/internal/v1/dashboard/conversation/work")
    def conversation_work(request: Request):
        check(request, "conversation", {})
        require_private_view()
        from eva.bootstrap.dashboard_work_context import conversation_jobs
        try: result = conversation_jobs(runtime)
        except Exception: raise HTTPException(503, "conversation work unavailable") from None
        require_private_view()
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/internal/v1/dashboard/work/traces")
    def traces(request: Request, payload: dict):
        check(request, "traces", payload)
        if request.headers.get("origin") not in {None, str(request.base_url).rstrip("/")}:
            raise HTTPException(403, "conversation history origin differs")
        require_private_view()
        from eva.bootstrap.dashboard_learning import conversation_history
        try:
            result = conversation_history(runtime)
        except Exception:
            raise HTTPException(503, "private history unavailable") from None
        require_private_view()
        return JSONResponse(result, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.post("/internal/v1/dashboard/work/context")
    def context(request: Request, payload: dict):
        check(request, "context", payload)
        if request.headers.get("origin") not in {None, str(request.base_url).rstrip("/")}:
            raise HTTPException(403, "work context origin differs")
        require_private_view()
        from eva.bootstrap.dashboard_work_context import work_context
        try: result = work_context(runtime, payload["work_id"])
        except LookupError: raise HTTPException(404, "work context unavailable") from None
        except Exception: raise HTTPException(503, "work context unavailable") from None
        require_private_view()
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/internal/v1/dashboard/work/projects")
    def projects(request: Request, payload: dict):
        check(request, "projects", payload)
        if request.headers.get("origin") not in {None, str(request.base_url).rstrip("/")}:
            raise HTTPException(403, "project context origin differs")
        require_private_view()
        from eva.bootstrap.dashboard_projects import project_overview
        try:
            result = project_overview(runtime)
        except Exception:
            raise HTTPException(503, "project overview unavailable") from None
        require_private_view()
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/internal/v1/dashboard/work/privacy")
    def work_privacy(request: Request, payload: dict):
        """Check the current binding without fetching, claiming or acknowledging work."""
        check(request, "privacy", payload)
        if request.headers.get("origin") not in {None, str(request.base_url).rstrip("/")}:
            raise HTTPException(403, "work origin differs")
        require_private_view()
        from eva.bootstrap.dashboard_work_context import owner_turn
        try:
            owner_turn(runtime)
        except Exception:
            raise HTTPException(403, "private view unavailable", headers={"Cache-Control": "no-store"}) from None
        require_private_view()
        return JSONResponse({"state": "private"}, headers={"Cache-Control": "no-store"})

    @app.get("/internal/v1/dashboard/work")
    def jobs(request: Request):
        return invoke(request, "list", {})

    @app.post("/internal/v1/dashboard/work/search")
    def search_jobs(request: Request, payload: dict):
        return invoke(request, "search", payload, search=payload)

    @app.post("/internal/v1/dashboard/work/revise_digital")
    def revise(request: Request, payload: dict):
        return invoke(request, "revise_digital", payload, revision=payload)

    @app.post("/internal/v1/dashboard/work/{operation}")
    def operation(request: Request, operation: str, payload: dict):
        return invoke(request, "operation", payload, operation)

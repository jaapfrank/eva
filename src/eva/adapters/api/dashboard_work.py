"""Thin owner dashboard adapter for the existing delegated-work lifecycle."""
from posixpath import normpath
from time import monotonic
from urllib.parse import unquote

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from eva.adapters.api.dashboard_initiatives import require_private_view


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

    def invoke(operation, work_id=None, search=None, revision=None):
        halt = operation in {"stop", "stop_related", "schedule_cancel", "schedule_cancel_chain"}
        shielded = False
        try:
            require_private_view()
        except HTTPException:
            if not halt:
                raise
            shielded = True
        call = getattr(runtime, "dashboard_delegated_work", None)
        if not callable(call):
            raise HTTPException(503, "owner work unavailable")
        try:
            result = call(operation, work_id, **({"search": search} if search is not None else {}),
                          **({"revision": revision} if revision is not None else {}))
        except ValueError as error:
            raise HTTPException(422, "invalid owner work request") from error
        except Exception as error:
            raise HTTPException(503, "owner work unavailable") from error
        if not isinstance(result, dict):
            raise HTTPException(503, "owner work response unavailable")
        status = 404 if result.get("status") == "not_found" else 200
        try:
            require_private_view()
        except HTTPException:
            if not halt:
                raise
            shielded = True
        if shielded:
            status = 200
            # A stop can still be requested. Neither its outcome nor its work is public.
            result = {"operation": operation, "private_view": False}
        return JSONResponse(result, status_code=status, headers={"Cache-Control": "no-store"})

    @app.post("/internal/v1/dashboard/work/spoken")
    def spoken_work(request: Request, payload: dict):
        """One private lookup. A miss cannot start a conversation, tool or model."""
        access.require_local_work(request)
        text = payload.get("text")
        if request.query_params or set(payload) != {"text"} or not isinstance(text, str) or not 1 <= len(text) <= 400:
            raise HTTPException(422, "invalid spoken request")
        require_private_view()
        from eva.bootstrap.dashboard_work_context import _validate_current, owner_turn
        from eva.bootstrap.delegated_work_commands import wall_task_reply
        try:
            started = monotonic()
            service, turn = owner_turn(runtime, text)
            admitted = monotonic()
            answer = wall_task_reply(runtime, turn)
            read = monotonic()
            _validate_current(runtime, service, turn)
        except Exception:
            raise HTTPException(503, "private work unavailable") from None
        require_private_view()
        try:
            print(f"eva_spoken_work grant_ms={round((admitted - started) * 1000)} "
                  f"lookup_ms={round((read - admitted) * 1000)} "
                  f"recheck_ms={round((monotonic() - read) * 1000)} found={bool(answer)}", flush=True)
        except (OSError, ValueError):
            pass
        return JSONResponse({"text": answer}, headers={"Cache-Control": "no-store"})

    @app.post(DASHBOARD_WORK_RETURN_PREFIX + "/{operation}")
    def work_return(request: Request, operation: str, payload: dict):
        access.require_local_work_return(request, operation=operation)
        import re
        if (request.query_params or operation not in {"poll", "ack", "history"}
                or (operation in {"poll", "history"} and payload != {})
                or (operation == "ack" and (set(payload) != {"work_id", "operation_id"}
                    or not isinstance(payload["work_id"], str)
                    or not 1 <= len(payload["work_id"]) <= 240
                    or not isinstance(payload["operation_id"], str)
                    or re.fullmatch(r"[0-9a-f]{64}", payload["operation_id"]) is None))):
            raise HTTPException(422, "invalid private return request")
        require_private_view()
        try:
            result = runtime.dashboard_delegated_work("return_"+operation, **payload)
        except Exception:
            raise HTTPException(403, "private return unavailable") from None
        require_private_view()
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/internal/v1/dashboard/conversation/work")
    def conversation_work(request: Request):
        access.require_local_work(request)
        if request.query_params: raise HTTPException(422, "conversation scope is server-bound")
        require_private_view()
        from eva.bootstrap.dashboard_work_context import conversation_jobs
        try: result = conversation_jobs(runtime)
        except Exception: raise HTTPException(503, "conversation work unavailable") from None
        require_private_view()
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/internal/v1/dashboard/work/traces")
    def traces(request: Request, payload: dict):
        access.require_local_work(request)
        if request.query_params or payload:
            raise HTTPException(422, "conversation scope is server-bound")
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
        access.require_local_work(request)
        if request.query_params or set(payload) != {"work_id"} or not isinstance(payload["work_id"], str) or not 1 <= len(payload["work_id"]) <= 240:
            raise HTTPException(422, "work context request is invalid")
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
        access.require_local_work(request)
        if request.query_params or payload:
            raise HTTPException(422, "project selection is server-bound")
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
        access.require_local_work(request)
        if request.query_params or payload:
            raise HTTPException(422, "work scope is server-bound")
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
        access.require_local_work(request)
        if request.query_params:
            raise HTTPException(422, "work scope is server-bound")
        return invoke("list")

    @app.post("/internal/v1/dashboard/work/search")
    def search_jobs(request: Request, payload: dict):
        access.require_local_work(request)
        if (request.query_params or not {"query"} <= set(payload) <= {"query", "before_work_id"}
                or not isinstance(payload["query"], str) or not 1 <= len(payload["query"].strip()) <= 200
                or ("before_work_id" in payload and (
                    not isinstance(payload["before_work_id"], str)
                    or not 1 <= len(payload["before_work_id"]) <= 240))):
            raise HTTPException(422, "invalid owner work search")
        return invoke("search", search=payload)

    @app.post("/internal/v1/dashboard/work/revise_digital")
    def revise(request: Request, payload: dict):
        access.require_local_work(request)
        if (request.query_params or set(payload) != {"work_id", "instruction"}
                or not isinstance(payload["work_id"], str)
                or not 1 <= len(payload["work_id"]) <= 240
                or not isinstance(payload["instruction"], str)
                or not 1 <= len(payload["instruction"].strip()) <= 2000):
            raise HTTPException(422, "invalid owner correction")
        return invoke("revise_digital", revision=payload)

    @app.post("/internal/v1/dashboard/work/{operation}")
    def operation(request: Request, operation: str, payload: dict):
        access.require_local_work(request)
        key = "schedule_id" if operation in {"schedule_cancel", "schedule_cancel_chain"} else "work_id"
        if (request.query_params or operation not in {"stop_related", "related", "get", "result", "stop", "resume", "schedule_cancel", "schedule_cancel_chain"}
                or set(payload) != {key}
                or not isinstance(payload[key], str)
                or not 1 <= len(payload[key]) <= 256):
            raise HTTPException(422, "invalid owner work request")
        return invoke(operation, payload[key])

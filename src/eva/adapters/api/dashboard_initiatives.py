"""Authenticated owner routes for Eva's self-chosen work."""
from urllib.parse import quote
from eva.application.task_runtime import engine
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response


def _public_review_status(page, runtime):
    """Keep operator evidence in the journal. Both dashboard endpoints expose only status."""
    from eva.bootstrap.private_followup import private_followup_check
    check = private_followup_check(getattr(runtime, "_private_followup_store", None))
    return engine().dashboard_reviews(dict(page), check)


def require_private_view():
    from eva.bootstrap.private_followup import guest_present
    try:
        private = not guest_present()
    except Exception:
        private = False
    if not private:
        raise HTTPException(403, "private view unavailable", headers={"Cache-Control": "no-store"})


def install_dashboard_initiatives(app, *, access, runtime):
    def invoke(name, *args):
        call = getattr(runtime, name, None)
        if not callable(call):
            raise HTTPException(503, "owner initiatives unavailable")
        try:
            return call(*args)
        except LookupError as error:
            raise HTTPException(404, "initiative unavailable") from error
        except ValueError as error:
            raise HTTPException(422, "invalid initiative request") from error
        except Exception as error:
            raise HTTPException(503, "owner initiatives unavailable") from error

    @app.get("/internal/v1/dashboard/privacy")
    def dashboard_privacy(request: Request):
        """Check the same access as history without fetching any personal data."""
        access.require(request)
        if request.query_params:
            raise HTTPException(422, "dashboard scope is server-bound")
        require_private_view()
        return JSONResponse({"state": "private"}, headers={"Cache-Control": "no-store"})

    @app.get("/internal/v1/dashboard/initiatives/state")
    def housemate_state(request: Request):
        access.require(request)
        require_private_view()
        if request.query_params:
            raise HTTPException(422, "housemate overview scope is server-bound")
        from eva.bootstrap.dashboard_housemate import housemate_state as project
        try:
            result = project(runtime)
        except Exception:
            raise HTTPException(503, "owner housemate overview unavailable") from None
        require_private_view()
        return JSONResponse(result, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.get("/internal/v1/dashboard/initiatives/history")
    def history(request: Request):
        access.require(request)
        require_private_view()
        if request.query_params:raise HTTPException(422,"initiative history scope is server-bound")
        from eva.bootstrap.dashboard_learning import initiative_history
        try:result=_public_review_status(initiative_history(runtime), runtime)
        except Exception:raise HTTPException(503,"initiative history unavailable") from None
        require_private_view()
        return JSONResponse(result,headers={"Cache-Control":"no-store","X-Content-Type-Options":"nosniff"})

    @app.get("/internal/v1/dashboard/initiatives")
    def initiatives(request: Request):
        access.require(request)
        require_private_view()
        if request.query_params:
            raise HTTPException(422, "initiative scope is server-bound")
        result = _public_review_status(invoke("dashboard_initiatives"), runtime)
        require_private_view()
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    def require_owner(request):
        access.require(request)
        if access.token is None:
            raise HTTPException(403, "owner authentication required", headers={"Cache-Control": "no-store"})

    def private_call(name, *args):
        require_private_view()
        result = invoke(name, *args)
        require_private_view()
        return result

    def mutate(request, payload, operation):
        require_owner(request)
        native = engine()
        try:
            method, args, private = native.dashboard_mutation(operation, payload, bool(request.query_params))
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        result = (private_call if private else invoke)(method, *args)
        if operation == "command":
            # A stop can be requested while a guest is present. Never expose
            # evidence or trial history from the stored receipt.
            if not isinstance(result, dict):
                raise HTTPException(503, "household provision receipt unavailable")
            result = native.dashboard_provision_receipt(result)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/internal/v1/dashboard/household-provisions")
    def household_provisions(request: Request):
        require_owner(request)
        if request.query_params:
            raise HTTPException(422, "household provision scope is server-bound")
        return JSONResponse(private_call("dashboard_household_provisions"),
                            headers={"Cache-Control": "no-store"})

    @app.post("/internal/v1/dashboard/household-provisions/register")
    def register_household_provision(request: Request, payload: dict):
        return mutate(request, payload, "register")

    @app.post("/internal/v1/dashboard/household-provisions/command")
    def household_provision_command(request: Request, payload: dict):
        return mutate(request, payload, "command")

    @app.get("/internal/v1/dashboard/household-provisions/versions")
    def household_provision_versions(request: Request):
        require_owner(request)
        if request.query_params:
            raise HTTPException(422, "household provision scope is server-bound")
        return JSONResponse(private_call("dashboard_household_provision_version_choices"),
                            headers={"Cache-Control": "no-store"})

    @app.get("/internal/v1/dashboard/household-provisions/{provision_id}/history")
    def household_provision_history(request: Request, provision_id: str):
        require_owner(request)
        if request.query_params or not 1 <= len(provision_id) <= 160 or not provision_id.strip():
            raise HTTPException(422, "invalid household provision history request")
        return JSONResponse(private_call("dashboard_household_provision_version_history", provision_id),
                            headers={"Cache-Control": "no-store"})

    @app.post("/internal/v1/dashboard/household-provisions/versions/stage")
    def stage_household_provision_version(request: Request, payload: dict):
        return mutate(request, payload, "stage")

    @app.post("/internal/v1/dashboard/household-provisions/versions/change")
    def change_household_provision_version(request: Request, payload: dict):
        return mutate(request, payload, "change")

    @app.post("/internal/v1/dashboard/household-provisions/versions/undo")
    def undo_household_provision_version(request: Request, payload: dict):
        return mutate(request, payload, "undo")

    @app.post("/internal/v1/dashboard/household-provisions/trial/authorize")
    def authorize_household_provision_trial(request: Request, payload: dict):
        return mutate(request, payload, "authorize")

    @app.post("/internal/v1/dashboard/household-provisions/trial/evaluate")
    def evaluate_household_provision_trial(request: Request, payload: dict):
        return mutate(request, payload, "evaluate")

    @app.post("/internal/v1/dashboard/household-provisions/trial/acknowledge")
    def acknowledge_household_provision_trial(request: Request, payload: dict):
        return mutate(request, payload, "acknowledge")

    @app.post("/internal/v1/dashboard/initiatives/review/abandon")
    def abandon_review(request: Request, payload: dict):
        return mutate(request, payload, "abandon")

    @app.post("/internal/v1/dashboard/initiatives/stop")
    def stop(request: Request, payload: dict):
        return mutate(request, payload, "stop")

    @app.get("/internal/v1/dashboard/initiatives/{intent_id}/artifact")
    def artifact(request: Request, intent_id: str):
        access.require(request)
        require_private_view()
        if request.query_params:
            raise HTTPException(422, "initiative scope is server-bound")
        result = invoke("dashboard_initiative_artifact", intent_id)
        if not isinstance(result, dict):
            raise HTTPException(503, "initiative artifact unavailable")
        require_private_view()
        return Response(result["content"], media_type="text/markdown", headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(result["filename"], safe=""),
            "X-Content-SHA256": result["sha256"],
        })

    @app.post("/internal/v1/dashboard/initiatives/feedback")
    def feedback(request: Request, payload: dict):
        return mutate(request, payload, "feedback")

    @app.post("/internal/v1/dashboard/initiatives/revoke")
    def revoke(request: Request, payload: dict):
        return mutate(request, payload, "revoke")

    @app.post("/internal/v1/dashboard/initiatives/mandate/revise")
    def revise(request: Request, payload: dict):
        return mutate(request, payload, "revise")

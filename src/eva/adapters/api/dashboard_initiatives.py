"""Authenticated owner routes for Eva's self-chosen work."""
from urllib.parse import quote
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response


def _public_review_status(page, runtime):
    """Keep operator evidence in the journal. Both dashboard endpoints expose only status."""
    def review(value):
        if value is None:
            return None
        blocker = value.get("blocker")
        if blocker not in (None, "background_budget", "model_admission", "initiative_mandate_unavailable",
                           "review_preparation_failed", "review_needs_help"):
            blocker = "unavailable"
        fields = ("state", "phase", "updated_at", "intent_id", "thread_id", "revision",
                  "source_payload_sha256", "payload_sha256")
        status = {**{key: value[key] for key in fields if key in value}, "reason": None, "blocker": blocker}
        if value.get("state") == "silence" and value.get("phase") == "will_decided":
            if "source_at" in value:
                status["source_at"] = value["source_at"]
            if value.get("silence_cause") in ("private_unchanged", "household_empty"):
                status["silence_cause"] = value["silence_cause"]
        return status

    from eva.bootstrap.private_followup import private_followup_check
    result = dict(page)
    result["private_check"] = private_followup_check(getattr(runtime, "_private_followup_store", None))
    if "latest_review" in page:
        result["latest_review"] = review(page["latest_review"])
    if "review_lanes" in page:
        result["review_lanes"] = {
            name: {key: review(lane[key]) for key in ("latest_review", "unresolved_review") if key in lane}
            for name, lane in page["review_lanes"].items() if name in ("private", "household")
        }
    return result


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

    @app.get("/internal/v1/dashboard/household-provisions")
    def household_provisions(request: Request):
        require_owner(request)
        if request.query_params:
            raise HTTPException(422, "household provision scope is server-bound")
        return JSONResponse(private_call("dashboard_household_provisions"),
                            headers={"Cache-Control": "no-store"})

    @app.post("/internal/v1/dashboard/household-provisions/register")
    def register_household_provision(request: Request, payload: dict):
        require_owner(request)
        if (request.query_params or set(payload) != {"request_id"}
                or not isinstance(payload["request_id"], str)
                or not 1 <= len(payload["request_id"]) <= 160
                or not payload["request_id"].strip()):
            raise HTTPException(422, "invalid household provision registration")
        # Source, household, evidence and verifier callbacks belong to the host.
        return JSONResponse(private_call("dashboard_register_household_provision",
                                   payload["request_id"]),
                            headers={"Cache-Control": "no-store"})

    @app.post("/internal/v1/dashboard/household-provisions/command")
    def household_provision_command(request: Request, payload: dict):
        require_owner(request)
        import re
        fields = {"provision_id", "action", "expected_revision", "binding_sha256", "request_id"}
        if (request.query_params or set(payload) != fields
                or not isinstance(payload["action"], str)
                or payload["action"] not in {"adopt", "pause", "resume", "reject", "retire", "stop"}
                or type(payload["expected_revision"]) is not int
                or payload["expected_revision"] < 1
                or not isinstance(payload["binding_sha256"], str)
                or re.fullmatch("[0-9a-f]{64}", payload["binding_sha256"]) is None
                or any(not isinstance(payload[key], str)
                       or not 1 <= len(payload[key]) <= 160 or not payload[key].strip()
                       for key in ("provision_id", "request_id"))):
            raise HTTPException(422, "invalid household provision command")
        # A verified owner can still halt work, even if a guest arrived.
        # The stored receipt includes private evidence and trial history.
        call = invoke if payload["action"] in {"stop", "pause"} else private_call
        result = call("dashboard_household_provision_command", payload["provision_id"],
            payload["action"], payload["expected_revision"], payload["binding_sha256"], payload["request_id"])
        if not isinstance(result, dict):
            raise HTTPException(503, "household provision receipt unavailable")
        public = ("contract", "provision_id", "revision", "status", "in_flight_effect_may_complete")
        return JSONResponse({key: result[key] for key in public if key in result},
                            headers={"Cache-Control": "no-store"})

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

    def version_mutation(request, payload, selector, method):
        require_owner(request)
        import re
        fields = {"provision_id", "expected_revision", "binding_sha256", "request_id"}
        if selector is not None:
            fields.add(selector)
        if (request.query_params or set(payload) != fields
                or type(payload["expected_revision"]) is not int or payload["expected_revision"] < 1
                or any(not isinstance(payload[key], str) or not 1 <= len(payload[key]) <= 160
                       or not payload[key].strip() for key in ("provision_id", "request_id"))
                or any(not isinstance(payload[key], str)
                       or re.fullmatch("[0-9a-f]{64}", payload[key]) is None
                       for key in (["binding_sha256", selector] if selector else ["binding_sha256"]))):
            raise HTTPException(422, "invalid household provision version request")
        # Selection identifiers resolve existing reviewed host records. No caller
        # source, evaluation, principal, installation or delivery assertion.
        args = [payload["provision_id"]]
        if selector is not None:
            args.append(payload[selector])
        args.extend([payload["expected_revision"], payload["binding_sha256"], payload["request_id"]])
        return JSONResponse(private_call(method, *args), headers={"Cache-Control": "no-store"})

    @app.post("/internal/v1/dashboard/household-provisions/versions/stage")
    def stage_household_provision_version(request: Request, payload: dict):
        return version_mutation(request, payload, "choice_id", "dashboard_stage_household_provision_version")

    @app.post("/internal/v1/dashboard/household-provisions/versions/change")
    def change_household_provision_version(request: Request, payload: dict):
        return version_mutation(request, payload, "version_id", "dashboard_change_household_provision_version")

    @app.post("/internal/v1/dashboard/household-provisions/versions/undo")
    def undo_household_provision_version(request: Request, payload: dict):
        return version_mutation(request, payload, None, "dashboard_undo_household_provision_version")

    def trial_mutation(request, payload, action):
        require_owner(request)
        import re
        extra = {"authorize": ("expires_at_epoch", "max_effects"),
                 "evaluate": ("working", "useful", "feedback"),
                 "acknowledge": ("notice_id", "nonce")}[action]
        fields = {"provision_id", "expected_revision", "binding_sha256", "request_id", *extra}
        if (request.query_params or set(payload) != fields
                or type(payload["expected_revision"]) is not int or payload["expected_revision"] < 1
                or any(not isinstance(payload[key], str) or not 1 <= len(payload[key]) <= 160
                       or not payload[key].strip() for key in ("provision_id", "request_id"))
                or not isinstance(payload["binding_sha256"], str)
                or re.fullmatch("[0-9a-f]{64}", payload["binding_sha256"]) is None):
            raise HTTPException(422, "invalid household provision trial request")
        if action == "authorize":
            valid = (type(payload["expires_at_epoch"]) is int and payload["expires_at_epoch"] > 0
                     and type(payload["max_effects"]) is int and 1 <= payload["max_effects"] <= 16)
        elif action == "evaluate":
            valid = (type(payload["working"]) is bool and type(payload["useful"]) is bool
                     and isinstance(payload["feedback"], str) and bool(payload["feedback"].strip())
                     and len(payload["feedback"]) <= 1000)
        else:
            valid = all(isinstance(payload[key], str) and re.fullmatch("[0-9a-f]{64}", payload[key])
                        for key in extra)
        if not valid:
            raise HTTPException(422, "invalid household provision trial choices")
        method = {"authorize": "dashboard_authorize_household_provision_trial",
                  "evaluate": "dashboard_evaluate_household_provision_trial",
                  "acknowledge": "dashboard_acknowledge_household_provision_trial_notice"}[action]
        return JSONResponse(private_call(method, payload["provision_id"], *(payload[key] for key in extra),
            payload["expected_revision"], payload["binding_sha256"], payload["request_id"]),
            headers={"Cache-Control": "no-store"})

    @app.post("/internal/v1/dashboard/household-provisions/trial/authorize")
    def authorize_household_provision_trial(request: Request, payload: dict):
        return trial_mutation(request, payload, "authorize")

    @app.post("/internal/v1/dashboard/household-provisions/trial/evaluate")
    def evaluate_household_provision_trial(request: Request, payload: dict):
        return trial_mutation(request, payload, "evaluate")

    @app.post("/internal/v1/dashboard/household-provisions/trial/acknowledge")
    def acknowledge_household_provision_trial(request: Request, payload: dict):
        return trial_mutation(request, payload, "acknowledge")

    @app.post("/internal/v1/dashboard/initiatives/review/abandon")
    def abandon_review(request: Request, payload: dict):
        require_owner(request)
        if (request.query_params or set(payload) != {"thread_id", "expected_revision"}
                or not isinstance(payload["thread_id"], str) or not payload["thread_id"].strip()
                or len(payload["thread_id"]) > 256 or type(payload["expected_revision"]) is not int
                or payload["expected_revision"] < 1):
            raise HTTPException(422, "invalid private review recovery request")
        require_private_view()
        result = invoke("dashboard_abandon_private_review", payload["thread_id"], payload["expected_revision"])
        require_private_view()
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/internal/v1/dashboard/initiatives/stop")
    def stop(request: Request, payload: dict):
        require_owner(request)
        if request.query_params or set(payload) != {"intent_id"}:
            raise HTTPException(422, "invalid initiative stop request")
        return JSONResponse(invoke("dashboard_stop_initiative", payload["intent_id"]),
                            headers={"Cache-Control": "no-store"})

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
        require_owner(request)
        if request.query_params or set(payload) != {"intent_id", "feedback"}:
            raise HTTPException(422, "invalid initiative feedback")
        return JSONResponse(private_call("dashboard_initiative_feedback", payload["intent_id"], payload["feedback"]),
                            headers={"Cache-Control": "no-store"})

    @app.post("/internal/v1/dashboard/initiatives/revoke")
    def revoke(request: Request, payload: dict):
        require_owner(request)
        if request.query_params or payload:
            raise HTTPException(422, "initiative mandate scope is server-bound")
        return JSONResponse(invoke("dashboard_revoke_initiative_mandate"),
                            headers={"Cache-Control": "no-store"})

    @app.post("/internal/v1/dashboard/initiatives/mandate/revise")
    def revise(request: Request, payload: dict):
        require_owner(request)
        if request.query_params or set(payload) != {"expected_sha256", "candidate_sha256"}:
            raise HTTPException(422, "invalid initiative mandate revision")
        return JSONResponse(private_call("dashboard_revise_initiative_mandate",
            payload["expected_sha256"], payload["candidate_sha256"]),
            headers={"Cache-Control": "no-store"})

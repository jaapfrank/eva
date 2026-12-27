"""Read the owner's real initiative, reflection and component-action history."""
from datetime import UTC, datetime
import hashlib
import re
import sqlalchemy as sa
from eva.adapters.postgres.operational_timeline import operational_events as events, PostgresOperationalTimeline
from eva.contracts.canonical_json import canonical_sha256


def _data(row):
    if canonical_sha256(row.payload) != bytes(row.payload_sha256).hex():
        raise RuntimeError("learning record integrity differs")
    data=row.payload.get("data")
    if not isinstance(data,dict):raise RuntimeError("learning record is invalid")
    return data


def _principals(service):
    ids={str(service.owner_principal_id)}
    loader=service._private_bridge_principal_loader
    alias=loader() if loader is not None else None
    if alias:ids.add(alias)
    return ids


def _reflections(conn, owner, hashes, principals):
    e=events.c
    rows=conn.execute(sa.select(events).where(e.tenant_id==owner._scope.tenant_id,
        e.installation_id==owner._scope.installation_id,e.event_type=="MEMORY_REFLECTION_COMPLETED",
        e.payload["data"]["principal_sha256"].astext.in_(hashes)).order_by(e.occurred_at.desc(),e.thread_id).limit(21)).all()
    people = {hashlib.sha256(p.encode()).hexdigest(): p for p in principals}
    observations = []
    for row in rows[:20]:
        data = _data(row)
        digest = data.get("after_content_sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            digest = None
        observations.append((row, data, people[data["principal_sha256"]], digest))

    # Fetch at most one matching context per measured person and style.
    keys = {(person, digest) for _, _, person, digest in observations if digest is not None}
    latest = {}
    if keys:
        actor = e.payload["data"]["principal_id"].astext
        style = e.payload["data"]["style_mirror_sha256"].astext
        rank = sa.func.row_number().over(partition_by=(actor, style), order_by=e.occurred_at.desc())
        ranked = sa.select(e.payload, e.payload_sha256, e.occurred_at, rank.label("position")).where(
            e.tenant_id == owner._scope.tenant_id, e.installation_id == owner._scope.installation_id,
            e.event_type == "CONVERSATION_MODEL_MEMORY_CONTEXT",
            sa.tuple_(actor, style).in_(sorted(keys)), e.occurred_at > observations[-1][0].occurred_at,
        ).subquery()
        for bound in conn.execute(sa.select(ranked).where(ranked.c.position == 1)):
            evidence = _data(bound)
            latest[evidence["principal_id"], evidence["style_mirror_sha256"]] = bound.occurred_at

    result = []
    for row, d, person, digest in observations:
        used = latest.get((person, digest))
        last = used.isoformat() if used is not None and used > row.occurred_at else None
        result.append({"id":row.thread_id,"at":row.occurred_at.isoformat(),"disposition":d.get("disposition"),
            "source_fact_count":d.get("source_fact_count"),"changed":digest is not None and digest!=d.get("before_content_sha256"),
            "content_sha256":digest,"later_context_at":last,
            "meaning":"Latere contextbinding bewijst aangeboden geheugen, geen bewezen gedragsverbetering."})
    return result,len(rows)>20


def _repair_updates(conn, owner, proposals, now):
    """Match retained submissions to their own admission and current host checkpoint."""
    if not proposals:
        return
    from eva.adapters.postgres.operational_timeline import operational_checkpoints as checkpoints
    from eva.adapters.postgres.self_repair import latest_repair_sequence
    e, c = events.c, checkpoints.c
    scope = (e.tenant_id == owner._scope.tenant_id, e.installation_id == owner._scope.installation_id)
    identity = canonical_sha256({"tenant_id": owner._tenant_id, "installation_id": owner._installation_id,
                                 "principal_id": str(owner._owner)})
    def digest(value):
        return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value)

    incidents = {}
    for row in conn.execute(sa.select(events).where(*scope, e.thread_id.in_(proposals),
            e.sequence == 1, e.event_type == "RUNTIME_REPAIR_REQUEST_ADMITTED")):
        card, submission, record, target_id = proposals[row.thread_id]
        admission = _data(row)
        request = admission.get("request")
        if (not isinstance(request, dict) or admission.get("request_sha256") != canonical_sha256(request)
                or admission.get("spec_sha256") != record["repair_spec_sha256"]
                or admission.get("call_id") != record.get("call_id") or request.get("action") != "submit"
                or request.get("task_id") != card["work_id"] or request.get("scope_sha256") != identity
                or not re.fullmatch(r"self-repair:[0-9a-f]{64}", str(request.get("incident_id")))):
            continue
        incidents.setdefault(request["incident_id"], []).append((card, submission, target_id))
    if not incidents:
        return
    query = sa.select(events, c.phase, c.status).join_from(events, checkpoints, sa.and_(
        c.tenant_id == e.tenant_id, c.installation_id == e.installation_id,
        c.thread_id == e.thread_id, e.sequence == latest_repair_sequence(c))).where(
        *scope, e.thread_id.in_(incidents), e.occurred_at <= now,
        e.event_type.in_(("SELF_REPAIR_INSTALLED_BEHAVIOR_VERIFIED", "SELF_REPAIR_REMAINS_OPEN")))
    for row in conn.execute(query):
        data = _data(row)
        for card, submission, target_id in incidents[row.thread_id]:
            if row.occurred_at < submission:
                continue
            if row.event_type == "SELF_REPAIR_INSTALLED_BEHAVIOR_VERIFIED":
                proof = data.get("proof")
                if (row.phase != "repair_repaired" or row.status != "completed" or not isinstance(proof, dict)
                        or proof.get("target_id") != target_id or proof.get("candidate_sha256") != card["candidate_sha256"]
                        or not digest(data.get("source_binding_sha256")) or not proof.get("review_task_id")
                        or not all(digest(proof.get(key)) for key in ("application_receipt_sha256",
                            "installed_behavior_sha256", "independent_review_sha256", "comparison_sha256"))):
                    continue
                card.update(state="completed", applied=True,
                    meaning="Geïnstalleerd en technisch gecontroleerd. Het effect in de praktijk is nog niet aangetoond.")
            elif (row.phase == "repair_investigating" and row.status == "waiting_for_proof"
                    # Open decisions identify the incident, not a particular candidate.
                    and digest(data.get("handoff_sha256")) and len(incidents[row.thread_id]) == 1):
                state, reason = data.get("outcome"), data.get("reason_code")
                if state == "baseline_retained":
                    message = ("De vorige versie is teruggezet en gecontroleerd." if reason == "recovered"
                               else "De bestaande versie is behouden.")
                elif state == "cancelled":
                    message = "Het herstel is gestopt."
                elif state == "rejected":
                    message = "Het herstelvoorstel is afgewezen."
                elif state == "blocked":
                    message = ("Deze wijziging valt buiten de toestemming voor automatische installatie."
                               if reason == "outside_automatic_installation_scope" else "Het herstel is geblokkeerd.")
                else:
                    continue
                card.update(state=state, reference_retained=state == "baseline_retained",
                            meaning=message + " De fout staat nog open.")
            else:
                continue
            card.update(stage="application_status", at=row.occurred_at.isoformat())


def _component_records(conn, owner, works, principals):
    from eva.operations.runtime_repair_target import submitted_local_proposal
    mapping = {}
    retained = {}
    proposals = {}
    now = datetime.now(UTC)
    for work in works[:64]:
        spec=work.spec;source=getattr(spec,"source",None)
        if source is None or not hasattr(spec,"execution_id") or source.principal_id not in principals:continue
        if (source.tenant_id,source.installation_id)!=(owner._tenant_id,owner._installation_id):continue
        if source.audience.kind!="private_person" or source.audience.principal_id!=source.principal_id:continue
        if (getattr(getattr(spec, "origin", None), "kind", None) == "eva_initiative"
                and work.retention_until > now and work.stop_requested_at is None
                and "manage_own_runtime_repair" in spec.grant.capability_ids):
            retained[spec.sha256] = spec.work_id
        for step in range(min(256,spec.grant.maximum_tool_calls+1)):
            thread="component-draft:"+canonical_sha256({"execution":spec.execution_id,"source":source.model_dump(mode="json"),"step":step})
            mapping[thread]=spec.work_id
    if not mapping:return [],False
    e = events.c
    selected = e.thread_id.in_(mapping)
    if retained:
        # Physical slots can span multiple generations of the same execution.
        selected = sa.or_(selected, e.payload["data"]["repair_spec_sha256"].astext.in_(retained))
    rows=conn.execute(sa.select(events).where(e.tenant_id==owner._scope.tenant_id,
        e.installation_id==owner._scope.installation_id,e.event_type=="COMPONENT_ACTION_RECORDED",
        selected).order_by(e.occurred_at.desc(),e.thread_id).limit(65)).all()
    stages={"draft_own_component_improvement":"candidate","evaluate_own_component_improvement":"evaluation",
        "compare_own_component_improvements":"selection","prepare_own_component_release":"review",
        "apply_reviewed_component_improvement":"application_request","get_reviewed_component_application":"application_status"}
    result=[]
    for row in rows[:64]:
        d=_data(row);stage=stages.get(str(d.get("name")))
        if d.get("name") == "manage_own_runtime_repair":
            work_id = retained.get(d.get("repair_spec_sha256"))
            if not work_id:
                continue
            receipt = submitted_local_proposal(d)
            if receipt is not None and row.sequence == 2:
                result.append({"id": row.thread_id, "at": row.occurred_at.isoformat(),
                    "work_id": work_id, "stage": "review", "state": "waiting", "path": "",
                    "candidate_sha256": receipt["candidate_sha256"], "reference_retained": False,
                    "applied": False, "meaning": "Herstelvoorstel bewaard. Er is nog geen bevestigde installatie."})
                proposals[row.thread_id] = (result[-1], row.occurred_at, d, receipt["target_id"])
            continue
        if stage is None:continue
        output=d.get("output",{});report=output.get("operation_result",{});
        if output.get("status")!="verified" or not isinstance(report,dict):raise RuntimeError("component receipt is invalid")
        package=report.get("package",report);package=package if isinstance(package,dict) else {}
        state=report.get("state") or report.get("decision")
        state=state if isinstance(state,str) and len(state)<=160 else None
        result.append({"id":row.thread_id,"at":row.occurred_at.isoformat(),"work_id":mapping[row.thread_id],
            "stage":stage,"state":state,"path":str(package.get("path",package.get("relative_path","")))[:240],
            "candidate_sha256":package.get("candidate_sha256"),"reference_retained":state in {"reference_retained","tie_reference_retained","baseline_retained"},
            "applied":stage=="application_status" and report.get("state")=="completed" and report.get("installed") is True,
            "meaning":"Opgeslagen ontvangstbewijs op dit tijdstip; voorstel, beoordeling en installatie zijn afzonderlijke feiten."})
    _repair_updates(conn, owner, proposals, now)
    if proposals:
        result.sort(key=lambda card: card["at"], reverse=True)
    return result,len(rows)>64 or len(works)>64


def _work_steps(conn, owner, works, traces, now):
    """Match only signed private digital work. A result and its delivery are separate events."""
    from eva.adapters.postgres.delegated_work_delivery import PostgresDelegatedWorkDeliveryStore as Delivery
    from eva.contracts.delegated_digital_work import DelegatedDigitalWorkSpec
    from itertools import groupby

    by_id = {item["id"]: item for item in traces}
    deliveries = {}
    for work in sorted(works[:64], key=lambda w: w.created_at):
        spec = work.spec
        if (type(spec) is not DelegatedDigitalWorkSpec or spec.audience != "private"
                or spec.owner_principal_id != str(owner._owner) or spec.principal_binding_id != str(owner._binding)
                or work.retention_until <= now):
            continue
        s = spec.source
        if (s.tenant_id, s.installation_id) != (owner._tenant_id, owner._installation_id):
            continue
        item = by_id.get(canonical_sha256([s.tenant_id, s.installation_id, s.principal_id,
                                           s.conversation_id, s.message_id]))
        if item is None:
            continue
        def step(at, status):
            return dict(at=at.isoformat(), kind="work", status=status, index=spec.generation, action="")
        item["steps"].append(step(work.created_at, "admitted"))
        if work.call_started_at:
            item["steps"].append(step(work.call_started_at, "call_started"))
        if work.state not in ("admitted", "call_started"):
            item["steps"].append(step(work.updated_at, work.state))
        deliveries[Delivery._delivery_thread(spec.work_id)] = item, spec
        if work.state in ("failed", "needs_help", "ambiguous"):
            item["next_step"] = "Bekijk de fout bij Werk en controleer het externe resultaat vóór een nieuwe poging."
        elif work.state in ("admitted", "call_started"):
            item["next_step"] = "Bekijk de voortgang bij Werk. Start de opdracht niet nogmaals."
    if not deliveries:
        return
    e = events.c
    result = conn.execute(sa.select(events).where(e.tenant_id == owner._scope.tenant_id,
        e.installation_id == owner._scope.installation_id, e.thread_id.in_(deliveries),
        e.sequence <= 2).order_by(e.thread_id, e.sequence))
    for thread, rows in groupby(result, key=lambda row: row.thread_id):
        item, spec = deliveries[thread]
        claim, *rest = rows
        data = _data(claim)
        if (claim.sequence != 1 or claim.event_type != "DELEGATED_DELIVERY_CLAIMED"
                or data.get("work_id") != spec.work_id or data.get("owner_principal_id") != str(owner._owner)
                or data.get("principal_binding_id") != str(owner._binding) or "artifact_sha256" in data):
            continue
        row = rest[0] if rest else claim
        status = "delivery_claimed"
        if row.event_type == "DELEGATED_DELIVERY_ACKNOWLEDGED" and _data(row).get("receipt"):
            status = "delivery_acknowledged"
        elif row.event_type == "DELEGATED_DELIVERY_AMBIGUOUS" and _data(row).get("error_code"):
            status = "delivery_ambiguous"
            item["next_step"] = "Controleer het ontvangende kanaal. Het resultaat is mogelijk al bezorgd."
        item["steps"].append(dict(at=row.occurred_at.isoformat(), kind="work", status=status,
                                  index=spec.generation, action=""))


def _check_history_owner(owner, service, turn):
    if (owner._owner != service.owner_principal_id or owner._binding != service.principal_binding_id
            or owner._tenant_id != turn.tenant_id or owner._installation_id != turn.installation_id):
        raise ValueError("private history authority differs")


def _recheck_history_access(runtime, service, turn, principals, owner):
    from uuid import UUID
    from eva.bootstrap.dashboard_work import require_dashboard_grant

    service.validate_authority(turn)
    # Keep the binding and principal locked through the final alias and grant checks.
    with owner._engine.begin() as conn:
        owner._authorize(conn, datetime.now(UTC))
        if _principals(service) != principals:
            raise RuntimeError("private alias changed during history read")
        require_dashboard_grant(runtime, service, turn.tenant_id, turn.installation_id,
                                UUID(turn.principal_id), UUID(turn.conversation_id.removeprefix("dashboard:")))


def conversation_history(runtime):
    from eva.bootstrap.conversation_trace import traces
    from eva.bootstrap.dashboard_work_context import owner_turn
    from eva.bootstrap.outcome_replay import _private_sources

    service, turn = owner_turn(runtime)
    owner = runtime._owner_initiatives()
    _check_history_owner(owner, service, turn)
    principals = _principals(service)
    works = service.store.list_owned(**service._owner, limit=64)
    with owner._engine.begin() as conn:
        current = datetime.now(UTC).replace(microsecond=0)
        owner._authorize(conn, current)
        private = _private_sources(conn, owner, principals, current)
        rows = traces(conn, owner, principals, current, private)
        _work_steps(conn, owner, works, rows, current)
    _recheck_history_access(runtime, service, turn, principals, owner)
    return {"traces": rows}


def initiative_history(runtime):
    from eva.bootstrap.dashboard_work_context import owner_turn
    service,turn=owner_turn(runtime);owner=runtime._owner_initiatives();now=datetime.now(UTC).replace(microsecond=0)
    _check_history_owner(owner, service, turn)
    principals=_principals(service);hashes={hashlib.sha256(p.encode()).hexdigest() for p in principals}
    works=service.store.list_owned(**service._owner,limit=65)
    page=owner.page(now=now,include_result_preview=True)
    timeline=PostgresOperationalTimeline(owner._engine,owner._scope)
    with owner._engine.begin() as conn:
        owner._authorize(conn,now)
        for card in page["cards"]:
            thread="intent:"+card["intent_id"];timeline.load(thread);history=timeline.events(thread)
            first=history[0];adoption=first.payload["data"]
            if first.event_type!="PERSONAL_INTENT_ADOPTED" or not isinstance(adoption,dict) or adoption.get("principal_id")!=str(owner._owner):raise RuntimeError("initiative history owner differs")
            outcome=next((e for e in reversed(history) if e.event_type in {"PERSONAL_INITIATIVE_COMPLETED","PERSONAL_PROTOTYPE_COMPLETED"}),None)
            card["adopted_at"]=first.occurred_at.isoformat()
            card["result_at"]=None if outcome is None else outcome.occurred_at.isoformat()
            card["work_id"]=None
            if outcome is not None:
                detail = outcome.payload["data"]
                identifier = detail.get("work_id") if isinstance(detail, dict) else None
                if identifier and any(w.spec.work_id==identifier for w in works):card["work_id"]=identifier
            card["feedback_later_use"]="Geen afzonderlijke latere gedragstoepassing bij deze bijdrage geregistreerd."
            feedback = next((item for item in reversed(history)
                if item.event_type == "PERSONAL_INITIATIVE_FEEDBACK"), None)
            card["feedback_application"] = _feedback_application(conn, owner, timeline, card, feedback, now)
            if card["feedback_application"] is not None:
                application = card["feedback_application"]
                labels = {"unknown": "onbekend", "positive": "positief", "negative": "negatief", "mixed": "gemengd"}
                card["feedback_later_use"] = (
                    "Feedback meegewogen in latere afweging: " + application["adjustment"] + " "
                    + " · ".join(label + ": " + labels[application[key]] for key, label in
                        (("usefulness", "Nut"), ("timing", "Timing"), ("nuisance", "Hinder")))
                    + ". Dit is Eva’s afweging; het bewijst nog geen verbetering.")

        reflections,reflection_truncated=_reflections(conn,owner,hashes,principals)
        components,component_truncated=_component_records(conn,owner,works,principals)
    mirrors=[];memory=runtime._memory;bank=memory._bank_id(owner._tenant_id,owner._installation_id)
    for principal in sorted(principals):
        try:content=memory._recall_style_mirror(bank,principal);state="available" if content else "absent"
        except Exception:content=None;state="unavailable"
        mirrors.append({"state":state,"content":content,"meaning":"Afgeleide communicatiestijl, geen nieuw zelfstandig getoetst feit."})
    def recheck_owner():
        _recheck_history_access(runtime, service, turn, principals, owner)

    recheck_owner()
    from eva.data_paths import core_model_provider_dir
    from eva.operations.mcp_plugins.skill_maintenance import owner_report
    from eva.operations.aide2_decisions import owner_report as decision_report, scope_key
    scopes = [scope_key(turn.tenant_id, turn.installation_id, p) for p in principals]
    result = {**page,"contract":"EvaOwnerInitiativeHistory/v1","learning":{
        "core_learning":decision_report(core_model_provider_dir(), scopes=scopes),
        "aide2":owner_report(core_model_provider_dir()),"reflections":reflections,
        "reflections_truncated":reflection_truncated,"current_styles":mirrors,"components":components,
        "components_truncated":component_truncated,"meaning":"Echte opgeslagen registraties; een reflectie of voorstel is geen bewezen verbetering. Geen modelproef gestart door deze pagina."}}
    recheck_owner()
    return result


def _feedback_application(conn, owner, timeline, card, feedback, now):
    """Read an actual later private decision bound to the current feedback event."""
    if feedback is None:
        return None
    from eva.application.human_understanding import validate_feedback_application
    if canonical_sha256(feedback.payload) != feedback.payload_sha256:
        raise RuntimeError("initiative feedback integrity differs")
    source = {"intent_id": card["intent_id"], "owner_feedback": feedback.payload["data"]["feedback"],
        "owner_feedback_sha256": feedback.payload_sha256}
    e = events.c
    prefix = "sensory:initiative-review:" + hashlib.sha256(str(owner._owner).encode()).hexdigest()[:24] + ":"
    rows = conn.execute(sa.select(events).where(e.tenant_id == owner._scope.tenant_id,
        e.installation_id == owner._scope.installation_id, e.thread_id.startswith(prefix),
        e.event_type.in_(("WILL_DECIDED", "PROACTIVE_EXPRESSION_PREPARED")),
        e.occurred_at >= feedback.occurred_at, e.occurred_at <= now,
        e.payload["data"]["feedback_application"]["intent_id"].astext == card["intent_id"],
        e.payload["data"]["feedback_application"]["feedback_sha256"].astext == feedback.payload_sha256,
    ).order_by(e.occurred_at.desc()).limit(1)).all()
    if not rows:
        return None
    row = rows[0]
    data = _data(row)
    history = timeline.events(row.thread_id)
    owner._validate_review_source(row.thread_id, history[0], household=False)
    application = validate_feedback_application(data["feedback_application"], source=source)
    return {**application, "decided_at": row.occurred_at.isoformat(),
        "decision_sha256": bytes(row.payload_sha256).hex(),
        "disposition": data["disposition"], "meaning": "provisional_decision_link_not_proven_improvement"}

//! Selection and presentation for the current private owner. Historical
//! requests describe retained work; they never supply execution authority.
use super::runner::default_attr;
use super::*;
use pyo3::exceptions::{PyException, PyOSError, PyRuntimeError};
const STORE: &str = "eva.adapters.postgres.delegated_work";
const TIMELINE: &str = "eva.adapters.postgres.operational_timeline";

fn owner_error<T>(py: Python<'_>, msg: &str) -> PyResult<T> {
    failure(py, STORE, "DelegatedWorkConflict", msg)
}
fn same_scope(service: &Obj<'_>, turn: &Obj<'_>, msg: &str) -> PyResult<bool> {
    let scope = turn.py().import(TIMELINE)?.call_method1(
        "external_timeline_scope",
        (turn.getattr("tenant_id")?, turn.getattr("installation_id")?, msg),
    )?;
    scope.eq(service.getattr("conversation_scope")?)
}
fn private(turn: &Obj<'_>) -> PyResult<bool> {
    let audience = turn.getattr("audience")?;
    Ok(audience.getattr("kind")?.eq("private_person")?
        && audience.getattr("principal_id")?.eq(turn.getattr("principal_id")?)?)
}
#[pyfunction]
fn delegation_available(service: &Obj<'_>, turn: &Obj<'_>) -> PyResult<bool> {
    let py = service.py();
    if !private(turn)? {
        return Ok(false);
    }
    let principal = turn.getattr("principal_id")?;
    if principal.ne(service.getattr("owner_principal_id")?.str()?)? {
        let loader = service.getattr("_private_bridge_principal_loader")?;
        if loader.is_none() {
            return Ok(false);
        }
        let alias = match loader.call0() {
            Ok(alias) => alias,
            Err(e)
                if e.is_instance_of::<PyOSError>(py)
                    || e.is_instance_of::<PyValueError>(py)
                    || e.is_instance_of::<PyRuntimeError>(py) =>
            {
                return Ok(false)
            }
            Err(e) => return Err(e),
        };
        if alias.is_none() || alias.ne(principal)? {
            return Ok(false);
        }
    }
    same_scope(service, turn, "delegated owner scope is required")
}
#[pyfunction]
fn delegation_identity<'p>(service: &Obj<'p>, turn: &Obj<'p>, request: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = turn.py();
    let legacy = service.call_method1("command_key", (turn,))?;
    let key = if request.eq(&legacy)? {
        legacy.extract::<String>()?
    } else {
        let id = dict!(py,"tenant"=>turn.getattr("tenant_id")?,"installation"=>turn.getattr("installation_id")?,
            "owner"=>turn.getattr("principal_id")?,"conversation"=>turn.getattr("conversation_id")?,
            "message"=>turn.getattr("message_id")?,"request"=>request);
        canonical(&id)?
    };
    let uuid = py.import("uuid")?;
    uuid.call_method1("uuid5", (uuid.getattr("NAMESPACE_URL")?, key))
}
fn timestamp<'p>(instant: &Obj<'p>) -> PyResult<Obj<'p>> {
    instant.py().import("eva.contracts.timestamps")?.call_method1("parse_utc_timestamp", (instant,))
}
fn list<'p>(service: &Obj<'p>, limit: u8) -> PyResult<Obj<'p>> {
    let kw = service.getattr("_owner")?;
    kw.set_item("limit", limit)?;
    kw.set_item("active_first", true)?;
    service.getattr("store")?.call_method("list_owned", (), Some(kw.cast::<PyDict>()?))
}
fn context<'p>(jobs: Vec<Obj<'p>>, now: &Obj<'p>) -> PyResult<Obj<'p>> {
    now.py()
        .import("eva.application.work_context")?
        .call_method1("work_context_metadata", (PyTuple::new(now.py(), jobs)?, now))
}
#[pyfunction]
fn delegation_active<'p>(service: &Obj<'p>, turn: &Obj<'p>) -> PyResult<Obj<'p>> {
    if !service.call_method1("available_for", (turn,))?.is_truthy()? {
        return owner_error(turn.py(), "delegated work requires its private owner scope");
    }
    let rows = list(service, 21)?;
    let now = service.call_method0("now")?;
    let mut retained = Vec::new();
    for row in rows.try_iter()? {
        let row = row?;
        if row.getattr("retention_until")?.gt(&now)? {
            retained.push(row)
        }
    }
    let data = context(retained, &now)?;
    data.set_item("truncated", rows.len()? > 20)?;
    if !turn.getattr("reply_context")?.is_none() {
        let reply = service.call_method1("replied_work", (turn,))?;
        if reply.len()? == 1 {
            data.set_item("reply_work_id", reply.get_item(0)?.getattr("spec")?.getattr("work_id")?)?
        }
    }
    Ok(data)
}
#[pyfunction]
fn delegation_initiatives<'p>(service: &Obj<'p>, turn: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = service.py();
    service.call_method1("validate_authority", (turn,))?;
    let initiatives = service.call_method1("_initiative_store", (turn,))?;
    let kw = dict!(py,"now"=>service.call_method0("now")?,"limit"=>3,"include_result_preview"=>true);
    let page = initiatives.call_method("page", (), Some(&kw))?;
    let mut cards = Vec::new();
    for card in page.get_item("cards")?.try_iter()? {
        let card = card?;
        let item = PyDict::new(py);
        for k in ["intent_id", "status", "phase", "updated_at", "has_artifact"] {
            item.set_item(k, card.get_item(k)?)?;
        }
        item.set_item("title", clipped(&card.get_item("title")?, 160)?)?;
        item.set_item("motivation", clipped(&card.get_item("motivation")?, 240)?)?;
        let feedback = card.get_item("feedback")?;
        item.set_item(
            "feedback",
            feedback.is_instance_of::<PyString>().then(|| clipped(&feedback, 320)).transpose()?,
        )?;
        if card.get_item("has_artifact")?.is_truthy()? {
            for k in ["result_preview", "result_truncated"] {
                item.set_item(k, card.get_item(k)?)?
            }
        }
        cards.push(item)
    }
    service.call_method1("validate_authority", (turn,))?;
    let now = service.call_method0("now")?;
    let at = timestamp(&turn.getattr("occurred_at")?)?;
    let before = if at.lt(&now)? { at } else { now };
    let contacts = initiatives.call_method("recent_private_contacts", (), Some(&dict!(py,"now"=>before)))?;
    service.call_method1("validate_authority", (turn,))?;
    Ok(dict!(py,"initiatives"=>cards,"limited"=>page.get_item("truncated")?,
        "recent_private_contacts"=>contacts,"as_of"=>service.call_method0("now")?.call_method0("isoformat")?))
}

// Group by ingress *and* execution. Siblings in a single turn must remain
// separate. Older generations contribute uncertainty, never extra results.
struct History<'p> {
    work: Obj<'p>,
    key: Obj<'p>,
    attempts: usize,
    uncertain: usize,
}
fn uncertain(work: &Obj<'_>) -> PyResult<bool> {
    let state = work.getattr("state")?;
    Ok(state.eq("call_started")? || state.eq("ambiguous")?)
}
fn history<'p>(
    service: &Obj<'p>,
    now: &Obj<'p>,
    alias: &Obj<'p>,
    rows: &Obj<'p>,
) -> PyResult<Vec<History<'p>>> {
    let py = service.py();
    let owner = service.getattr("owner_principal_id")?.str()?;
    let dashboard = format!("dashboard:{}", service.getattr("principal_binding_id")?);
    let by_id = PyDict::new(py);
    let mut groups: Vec<History<'p>> = Vec::new();
    for work in rows.try_iter()? {
        let work = work?;
        let spec = work.getattr("spec")?;
        let source = default_attr(&spec, "source")?;
        if source.is_none()
            || !default_attr(&spec, "origin")?.is_none()
            || !private(&source)?
            || !same_scope(service, &source, "initiative work source scope required")?
        {
            continue;
        }
        let principal = source.getattr("principal_id")?;
        let conversation = source.getattr("conversation_id")?;
        let own = principal.eq(&owner)?;
        let direct = own
            && (conversation.eq(&dashboard)?
                || conversation.call_method1("startswith", ("voice:",))?.is_truthy()?);
        let bridge = !alias.is_none() && (own || principal.eq(alias)?) && conversation.eq(alias)?;
        if !direct && !bridge {
            continue;
        }
        let created = spec.getattr("created_at")?;
        let updated = work.getattr("updated_at")?;
        if timestamp(&created)?.gt(now)? || updated.gt(now)? || work.getattr("retention_until")?.le(now)? {
            continue;
        }
        let id = (spec.getattr("source_ingress_sha256")?, default_attr(&spec, "execution_id")?);
        let generation = py.import("builtins")?.call_method1("getattr", (&spec, "generation", 1))?;
        let key = (generation, created, updated, spec.getattr("work_id")?).into_pyobject(py)?.into_any();
        if let Some(index) = by_id.get_item(&id)? {
            let group = &mut groups[index.extract::<usize>()?];
            group.attempts += 1;
            group.uncertain += usize::from(uncertain(&work)?);
            if key.gt(&group.key)? {
                group.work = work;
                group.key = key
            }
        } else {
            by_id.set_item(id, groups.len())?;
            groups.push(History { uncertain: usize::from(uncertain(&work)?), attempts: 1, key, work });
        }
    }
    let cutoff = now.sub(py.import("datetime")?.call_method1("timedelta", (1,))?)?;
    let mut selected: Vec<History<'p>> = Vec::new();
    for mut h in groups {
        let work = &h.work;
        let spec = work.getattr("spec")?;
        let state = work.getattr("state")?;
        let updated = work.getattr("updated_at")?;
        h.uncertain -= usize::from(uncertain(work)?);
        if (state.eq("succeeded")? || state.eq("verified")? || state.eq("stopped")?)
            && updated.lt(&cutoff)?
            && h.uncertain == 0
        {
            continue;
        }
        let active = (state.eq("admitted")? || state.eq("call_started")?)
            && work.getattr("stop_requested_at")?.is_none();
        let bridge = !alias.is_none() && spec.getattr("source")?.getattr("conversation_id")?.eq(alias)?;
        h.key = (active, bridge, spec.getattr("created_at")?, updated).into_pyobject(py)?.into_any();
        let mut i = selected.len();
        for (index, prior) in selected.iter().take(3).enumerate() {
            if h.key.gt(&prior.key)? {
                i = index;
                break;
            }
        }
        if i < 4 {
            selected.insert(i, h);
            selected.truncate(4)
        }
    }
    Ok(selected)
}
#[pyfunction]
fn delegation_history<'p>(service: &Obj<'p>, now: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = service.py();
    if now.getattr("tzinfo")?.is_none()
        || now.call_method0("utcoffset")?.ne(py.import("datetime")?.call_method0("timedelta")?)?
        || now.getattr("microsecond")?.is_truthy()?
    {
        return invalid("initiative work context requires whole-second UTC");
    }
    let store = service.getattr("store")?;
    let validate = || {
        store.call_method(
            "validate_admission_authority",
            (),
            Some(service.getattr("_owner")?.cast::<PyDict>()?),
        )
    };
    validate()?;
    let loader = service.getattr("_private_bridge_principal_loader")?;
    let alias = if loader.is_none() { py.None().into_bound(py) } else { loader.call0()? };
    let rows = list(service, 65)?;
    let groups = history(service, now, &alias, &rows)?;
    let data = context(groups.iter().take(3).map(|h| h.work.clone()).collect(), now)?;
    for (row, h) in data.get_item("jobs")?.try_iter()?.zip(groups.iter()) {
        let row = row?;
        let spec = h.work.getattr("spec")?;
        let chat = spec.getattr("source")?.getattr("conversation_id")?.extract::<String>()?;
        row.set_item("title", clipped(&row.get_item("title")?, 160)?)?;
        row.set_item("spec_sha256", spec.getattr("sha256")?)?;
        row.set_item("source_ingress_sha256", spec.getattr("source_ingress_sha256")?)?;
        row.set_item("source_conversation_kind", chat.split(':').next().unwrap_or_default())?;
        row.set_item("earlier_attempts", h.attempts - 1)?;
        row.set_item("earlier_uncertain_attempts", h.uncertain)?;
    }
    validate()?;
    if !loader.is_none() && loader.call0()?.ne(&alias)? {
        return owner_error(py, "initiative work alias changed during retrieval");
    }
    data.set_item("available", true)?;
    data.set_item("as_of", now.call_method0("isoformat")?)?;
    data.set_item("truncated", groups.len() > 3 || rows.len()? == 65)?;
    data.set_item("source", "current_private_owner_work_store")?;
    data.set_item("is_execution_permission", false)?;
    data.set_item("coverage","Retained private sources: unresolved work and outcomes updated within 24h; older terminal history retained separately.")?;
    Ok(data)
}

fn description(state: &str) -> Option<&'static str> {
    Some(match state{
        "unbound"=>"Geen automatische Telegram-terugmelding gekoppeld.",
        "awaiting_result"=>"Automatische terugmelding wacht op een afgerond resultaat.",
        "ready"=>"Automatische terugmelding staat klaar; bezorging is nog niet bevestigd.",
        "delivery_claimed"=>"Automatische terugmelding is gestart; bezorging is nog niet bevestigd.",
        "delivery_acknowledged"=>"Automatische terugmelding is afgeleverd in je gekoppelde privéchat.",
        "delivery_ambiguous"=>"Bezorging van de automatische terugmelding is onzeker; ik stuur niet automatisch opnieuw. Je kunt het resultaat hier opvragen.",
        "unknown"=>"De status van de automatische terugmelding is onbekend.",
        "blocked"=>"Automatische terugmelding is niet beschikbaar of niet te verifiëren. Je kunt een beschikbaar resultaat hier opvragen.",
        _=>return None
    })
}
#[pyfunction]
fn delegation_status<'p>(service: &Obj<'p>, work: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = service.py();
    let loader = service.getattr("_delivery_status_loader")?;
    let state = if loader.is_none() {
        String::from("unknown")
    } else {
        match loader.call1((work,)) {
            Ok(v) => v
                .extract::<String>()
                .ok()
                .filter(|s| description(s).is_some())
                .unwrap_or_else(|| String::from("unknown")),
            Err(e) if e.is_instance_of::<PyException>(py) => String::from("blocked"),
            Err(e) => return Err(e),
        }
    };
    Ok(dict!(py,"state"=>&state,"description"=>description(&state)))
}
#[pyfunction]
fn delegation_private_status<'p>(service: &Obj<'p>, work: &Obj<'p>, turn: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = service.py();
    let spec = work.getattr("spec")?;
    let delivery = service.call_method1("_delivery_view", (spec.getattr("work_id")?,))?;
    if turn.is_none()
        || (!service.getattr("_delivery_status_loader")?.is_none()
            && delivery.get_item("state")?.ne("unbound")?)
    {
        return Ok(delivery);
    }
    if service.call_method1("available_for", (turn,))?.is_truthy()?
        && turn
            .getattr("conversation_id")?
            .eq(format!("dashboard:{}", service.getattr("principal_binding_id")?))?
        && spec.getattr("audience")?.eq("private")?
        && spec.getattr("owner_principal_id")?.eq(service.getattr("owner_principal_id")?.str()?)?
        && spec.getattr("principal_binding_id")?.eq(service.getattr("principal_binding_id")?.str()?)?
        && spec.getattr("episode_id")?.eq(py
            .import("eva.adapters.postgres.private_work_return")?
            .call_method1("private_episode", (turn,))?)?
        && work.getattr("retention_until")?.gt(service.call_method0("now")?)?
        && work.getattr("stop_requested_at")?.is_none()
        && matches!(
            work.getattr("state")?.extract::<String>().as_deref(),
            Ok("admitted" | "call_started" | "succeeded" | "verified")
        )
    {
        return Ok(dict!(py,"state"=>"private_route_available","description"=>"Deze opdracht hoort bij de terugmeldroute van deze website. Een afgerond resultaat kan hier worden opgehaald zolang de pagina open is. Dit bevestigt geen aflevering.").into_any());
    }
    Ok(delivery)
}
#[pyfunction]
fn delegation_view<'p>(
    service: &Obj<'p>,
    work: &Obj<'p>,
    include: bool,
    turn: &Obj<'p>,
) -> PyResult<Dict<'p>> {
    let py = service.py();
    let spec = work.getattr("spec")?;
    let state = work.getattr("state")?;
    let result = work.getattr("result")?;
    let available = !result.is_none() && (state.eq("succeeded")? || state.eq("verified")?);
    let digital = spec.is_instance(&py.import(CONTRACT)?.getattr("DelegatedDigitalWorkSpec")?)?;
    let mut corrections = None;
    let mut progress = None;
    if include && digital {
        let db = service.getattr("store")?.getattr("_engine")?;
        corrections = Some(
            py.import("eva.adapters.postgres.work_corrections")?
                .call_method1("work_corrections", (&db, &spec))?,
        );
        progress = Some(
            py.import("eva.adapters.postgres.background_work_progress")?
                .call_method1("load_work_progress", (&db, &spec))?,
        );
    }
    let delivery = service.call_method1("_private_delivery_view", (work, turn))?;
    if !turn.is_none() && include && available && delivery.get_item("state")?.eq("private_route_available")? {
        let store =
            py.import("eva.adapters.postgres.private_work_return")?.getattr("PrivateWorkReturnStore")?;
        match store.call1((service,)).and_then(|s| s.call_method1("website_transfer", (turn, work))) {
            Ok(v) => delivery.set_item("website_transfer", v)?,
            Err(e) if e.is_instance_of::<PyException>(py) => {
                delivery.set_item("website_transfer", "unknown")?
            }
            Err(e) => return Err(e),
        }
        service.call_method1("validate_authority", (turn,))?;
    }
    let parent = spec.getattr("parent_task_id")?;
    let d = dict!(py,"work_id"=>spec.getattr("work_id")?,"generation"=>spec.getattr("generation")?,
        "parent_work_id"=>parent.call_method1("startswith",("work:",))?.is_truthy()?.then_some(parent),
        "state"=>&state,"title"=>work.getattr("title")?);
    if include {
        d.set_item("task", spec.getattr("task")?)?
    } else {
        d.set_item("task_preview", clipped(&spec.getattr("task")?, 240)?)?
    }
    for k in ["created_at", "deadline"] {
        d.set_item(k, spec.getattr(k)?)?
    }
    d.set_item("call_id", work.getattr("call_id")?)?;
    d.set_item("stop_requested", !work.getattr("stop_requested_at")?.is_none())?;
    let usage = work.getattr("usage")?;
    d.set_item("usage", if usage.is_none() { None } else { Some(usage.call_method0("to_payload")?) })?;
    for k in ["error_code", "error_fingerprint"] {
        d.set_item(k, work.getattr(k)?)?
    }
    let report = default_attr(work, "failure_report")?;
    let checked =
        py.import("eva.application.work_failure_notice")?.call_method1("checked_explanation", (work,))?;
    let explanation = if checked.is_truthy()? {
        checked
    } else {
        py.import("eva.application.work_result_presentation")?.call_method1(
            "work_failure_description",
            (work.getattr("error_code")?, include.then_some(&report)),
        )?
    };
    d.set_item("failure_description", explanation)?;
    d.set_item("failure_report_available", !report.is_none())?;
    d.set_item("result_available", available)?;
    d.set_item("delivery", delivery)?;
    d.call_method1(
        "update",
        (py.import("eva.adapters.postgres.owner_result_mail")?
            .call_method1("mail_status", (service, work))?,),
    )?;
    if include {
        let body = if available {
            let record = attrs(&result, &["output", "output_sha256", "completed_at"])?;
            record.set_item("verified", state.eq("verified")?)?;
            Some(record)
        } else {
            None
        };
        d.set_item("result", body)?;
        d.set_item("progress", progress)?;
        d.set_item("corrections", corrections)?;
    }
    let scope = if digital {
        "private_digital_worker"
    } else if spec
        .is_instance(&py.import("eva.contracts.delegated_work")?.getattr("DelegatedResearchSpec")?)?
    {
        "private_public_research_worker"
    } else {
        "private_tool_free_worker"
    };
    d.set_item("scope", scope)?;
    d.set_item("new_model_run_on_resume", true)?;
    Ok(d)
}

// Database state is read again by the caller after reconciliation. No proof
// from an earlier generation may authorize a second successor.
#[pyfunction]
fn delegation_resume_plan(service:&Obj<'_>,work:&Obj<'_>,operation:&str,corrected:bool,scheduled:bool)
    ->PyResult<(String,bool,bool,bool)>{
    let py=work.py();
    let spec=work.getattr("spec")?;
    let store=service.getattr("store")?;
    let id=spec.getattr("work_id")?;
    let generation=spec.getattr("generation")?.add(1)?;
    let next=py.import("uuid")?.call_method1("uuid5",(store.getattr("scope")?.getattr("installation_id")?,
        format!("{id}:{generation}")))?;
    let next=format!("work:eva-resume:{next}");
    if !spec.get_type().is(&py.import(CONTRACT)?.getattr("DelegatedDigitalWorkSpec")?){
        return Ok((next,false,false,false))
    }
    let stopped=work.getattr("state")?.eq("stopped")?;
    let mut confirmed=false;
    if corrected&&operation=="resume"&&stopped&&!work.getattr("stop_requested_at")?.is_none()
        &&work.getattr("lease_owner")?.is_none()&&work.getattr("lease_expires_at")?.is_none(){
        let notes=py.import("eva.adapters.postgres.work_corrections")?.call_method1(
            "work_corrections",(store.getattr("_engine")?,&spec))?;
        for note in notes.try_iter()?{
            if get(&note?,"work_id")?.eq(&id)?{confirmed=true;break}
        }
    }
    let needs_proof=!confirmed&&(uncertain(work)?||(stopped&&!work.getattr("call_id")?.is_none()));
    let reads=needs_proof&&operation=="resume"&&stopped&&!scheduled&&!corrected;
    Ok((next,confirmed,needs_proof,reads))
}

#[pyfunction]
fn delegation_successor<'p>(service:&Obj<'p>,previous:&Obj<'p>,next:&Obj<'p>,created:&Obj<'p>)->PyResult<Obj<'p>>{
    let py=service.py();
    let spec=previous.getattr("spec")?;
    let research=spec.is_instance(&py.import("eva.contracts.delegated_work")?.getattr("DelegatedResearchSpec")?)?;
    let digital=spec.is_instance(&py.import(CONTRACT)?.getattr("DelegatedDigitalWorkSpec")?)?;
    let args=attrs(&spec,&["episode_id","task"])?;
    args.set_item("work_id",next)?;
    args.set_item("generation",spec.getattr("generation")?.add(1)?)?;
    args.set_item("parent_task_id",spec.getattr("work_id")?)?;
    for key in ["owner_principal_id","principal_binding_id"]{
        args.set_item(key,service.getattr(key)?.str()?)?
    }
    let mut timeout=300;
    let builder=if digital{
        let profile=service.getattr("digital_profile")?;
        if profile.is_none(){return owner_error(py,"digital work resume requires its configured profile")}
        args.set_item("source",wire(&spec.getattr("source")?)?)?;
        for key in ["source_ingress_sha256","execution_id","grant"]{
            args.set_item(key,spec.getattr(key)?)?
        }
        timeout=profile.getattr("timeout_seconds")?.extract::<i64>()?;
        profile.getattr("build_spec")?
    }else if research{
        let profile=service.getattr("research_profile")?;
        if profile.is_none(){return owner_error(py,"research resume requires its configured profile")}
        args.set_item("research",spec.getattr("research")?.call_method0("to_payload")?)?;
        profile.getattr("build_spec")?
    }else{
        py.import("eva.bootstrap.delegated_work_owner_service")?.getattr("build_unadmitted_delegated_work_spec")?
    };
    args.set_item("created_at",created)?;
    let duration=py.import("datetime")?.call_method("timedelta",(),Some(&dict!(py,"seconds"=>timeout)))?;
    args.set_item("deadline",created.add(duration)?)?;
    builder.call((),Some(&args))
}

#[pyfunction]
fn delegation_resume_outcome<'p>(work:&Obj<'p>,corrected:bool,evidence:&Obj<'p>,disposition:&Obj<'p>)->PyResult<Dict<'p>>{
    let unknown=if !evidence.is_none(){false}
        else if uncertain(work)?{true}
        else if work.getattr("state")?.eq("stopped")?&&!work.getattr("call_id")?.is_none(){
            let usage=work.getattr("usage")?;
            corrected||usage.is_none()||usage.getattr("measurement")?.ne("measured")?
                ||usage.getattr("completed_model_responses")?.ne(1)?
        }else{false};
    let msg=if disposition.eq("already_present")?{
        "Gebruik de voortgang van de bestaande hervatting. Er is geen extra poging gestart."
    }else if evidence.is_truthy()?&&get(evidence,"kind")?.eq("verified_reads_before_stop")?{
        "Ga verder met de gecontroleerde leesresultaten van vóór de stop. Controleer of ze nog actueel zijn."
    }else{
        "Een nieuwe begrensde poging. De eerdere uitvoering en het verbruik blijven bewaard."
    };
    let out=dict!(work.py(),"prior_outcome_unknown"=>unknown,"guidance"=>msg);
    if !evidence.is_none(){out.set_item("recovery",evidence)?}
    Ok(out)
}

register!(
    delegation_resume_plan,
    delegation_successor,
    delegation_resume_outcome,
    delegation_available,
    delegation_identity,
    delegation_active,
    delegation_initiatives,
    delegation_history,
    delegation_status,
    delegation_private_status,
    delegation_view
);

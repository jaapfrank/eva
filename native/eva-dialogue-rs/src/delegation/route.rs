//! Validate an owner request once and select its concrete operation. Scheduled
//! and initiative services own their locks and revalidate the actor on mutation.
use super::*;
use pyo3::exceptions::PyLookupError;
const STORE: &str = "eva.adapters.postgres.delegated_work";
const REQUEST: &str = "eva.contracts.delegated_work";

const OWNER_RESULT: &str = "EvaDelegatedWorkOwnerResult/v1";
fn denied<T>(py: Python<'_>, msg: &str) -> PyResult<T> {
    failure(py, STORE, "DelegatedWorkConflict", msg)
}
fn scheduler<'p>(service: &Obj<'p>) -> PyResult<Obj<'p>> {
    service
        .py()
        .import("eva.adapters.postgres.scheduled_work")?
        .call_method1("ScheduledOwnerWork", (service,))
}
fn empty(args: &Obj<'_>, keys: &[&str]) -> PyResult<bool> {
    for k in keys {
        if !args.get_item(*k)?.is_none() {
            return Ok(false);
        }
    }
    Ok(true)
}
fn literal(v: &Obj<'_>, max: usize) -> PyResult<bool> {
    Ok(v.is_instance_of::<PyString>() && (1..=max).contains(&v.len()?))
}
fn load<'p>(service: &Obj<'p>, turn: &Obj<'p>, id: &Obj<'p>) -> PyResult<Obj<'p>> {
    service.call_method1("validate_authority", (turn,))?;
    service.getattr("store")?.call_method("load", (id,), Some(service.getattr("_owner")?.cast::<PyDict>()?))
}
fn view<'p>(service: &Obj<'p>, turn: &Obj<'p>, row: &Obj<'p>, full: bool) -> PyResult<Obj<'p>> {
    service.call_method("_view", (row,), Some(&dict!(turn.py(),"turn"=>turn,"include_result"=>full)))
}
fn predecessor(service: &Obj<'_>, turn: &Obj<'_>, op: &str, prior: &Obj<'_>) -> PyResult<()> {
    if prior.is_none() {
        return Ok(());
    }
    if !matches!(op, "research" | "digital") || !literal(prior, 240)? {
        return invalid("invalid prior work");
    }
    let py = service.py();
    let previous = load(service, turn, prior)?;
    let spec = previous.getattr("spec")?;
    let state = previous.getattr("state")?;
    let stopped = !previous.getattr("stop_requested_at")?.is_none();
    if op == "research" {
        if !spec.is_instance(&py.import(REQUEST)?.getattr("DelegatedResearchSpec")?)?
            || (!stopped && (state.eq("admitted")? || state.eq("call_started")?))
            || previous.getattr("retention_until")?.le(service.call_method0("now")?)?
        {
            return invalid("research follow-up requires a finished attempt or a recorded stop");
        }
    } else {
        let error = "package follow-up requires retained work in the same private conversation";
        if !spec.get_type().is(&py.import(CONTRACT)?.getattr("DelegatedDigitalWorkSpec")?)
            || !matches!(state.extract::<String>().as_deref(), Ok("failed" | "ambiguous" | "succeeded"))
            || stopped
            || previous.getattr("retention_until")?.le(service.call_method0("now")?)?
        {
            return invalid(error);
        }
        let source = spec.getattr("source")?;
        for key in &IDS[..4] {
            if source.getattr(*key)?.ne(turn.getattr(*key)?)? {
                return invalid(error);
            }
        }
    }
    Ok(())
}
fn schedule<'p>(service: &Obj<'p>, turn: &Obj<'p>, op: &str, args: &Obj<'p>) -> PyResult<Obj<'p>> {
    if !empty(args, &["task", "work_id", "research", "intent_id", "feedback", "search"])? {
        return invalid("schedule operation has unrelated arguments");
    }
    service.call_method1("validate_authority", (turn,))?;
    let handler = scheduler(service)?;
    let id = args.get_item("schedule_id")?;
    let task = args.get_item("schedule")?;
    if matches!(op, "schedule_digital" | "schedule_resume") {
        if !id.is_none() {
            return invalid("new schedule cannot have an existing ID");
        }
        let kw = dict!(service.py(),"request_key"=>args.get_item("request_key")?,"request"=>task,"resume"=>op=="schedule_resume");
        return handler.call_method("schedule", (turn,), Some(&kw));
    }
    if !task.is_none() {
        return invalid("schedule control does not accept a new task");
    }
    match op {
        "schedule_cancel_chain" => handler.call_method1("cancel_chain", (id,)),
        "schedule_cancel" => handler.call_method1("cancel", (id,)),
        _ if !id.is_none() => invalid("schedule list does not accept an ID"),
        _ => handler.call_method0("list"),
    }
}
fn initiative<'p>(service: &Obj<'p>, turn: &Obj<'p>, op: &str, args: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = service.py();
    if !empty(args, &["task", "work_id", "research"])? {
        return invalid("initiative operations do not accept task arguments");
    }
    service.call_method1("validate_authority", (turn,))?;
    let store = service.call_method1("_initiative_store", (turn,))?;
    let feedback = args.get_item("feedback")?;
    if op != "initiative_feedback" && !feedback.is_none() {
        return invalid("feedback requires its explicit operation");
    }
    let id = args.get_item("intent_id")?;
    if op == "initiative_list" {
        if !id.is_none() {
            return invalid("initiative listing does not accept an intent id");
        }
        return store.call_method(
            "page",
            (),
            Some(&dict!(py,"now"=>service.call_method0("now")?,"limit"=>8)),
        );
    }
    if !literal(&id, usize::MAX)? {
        return invalid("initiative result requires an intent id");
    }
    let kw = dict!(py,"now"=>service.call_method0("now")?);
    let response = match op {
        "initiative_stop" => store.call_method("stop", (&id,), Some(&kw)),
        "initiative_feedback" => {
            kw.set_item("request_key", args.get_item("request_key")?)?;
            store.call_method("feedback", (&id, feedback), Some(&kw))
        }
        _ => store.call_method("artifact", (&id,), Some(&kw)),
    };
    match response {
        Ok(artifact) if op == "initiative_result" => {
            service.call_method1("validate_authority", (turn,))?;
            Ok(dict!(py,"contract"=>"EvaOwnerInitiativeResult/v1","intent_id"=>id,"status"=>"stored","artifact"=>artifact,"independently_verified"=>false).into_any())
        }
        Err(e) if e.is_instance_of::<PyLookupError>(py) => {
            if op == "initiative_result" {
                return Ok(dict!(py,"contract"=>"EvaOwnerInitiativeResult/v1","intent_id"=>id,
                "status"=>"unavailable","artifact"=>py.None(),"guidance"=>"Geen opgeslagen resultaat beschikbaar voor dit initiatief.").into_any());
            }
            Ok(dict!(py,"status"=>"unavailable","intent_id"=>id,"guidance"=>"Dit initiatief is niet beschikbaar; er is niets gewijzigd.").into_any())
        }
        other => other,
    }
}
fn reject<T>(py: Python<'_>, fields: Vec<&str>, prompt: &str) -> PyResult<T> {
    let class = py.import(CONVERSATION)?.getattr("ConversationActionInputRejected")?;
    Err(PyErr::from_value(class.call((PyTuple::new(py, fields)?,), Some(&dict!(py,"prompt"=>prompt)))?))
}
fn listing<'p>(service: &Obj<'p>, turn: &Obj<'p>, op: &str, args: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = service.py();
    let owner = service.getattr("_owner")?;
    owner.set_item("limit", 21)?;
    let search = args.get_item("search")?;
    let mut cursor = py.None().into_bound(py);
    let output = dict!(py,"contract"=>OWNER_RESULT,"operation"=>op);
    if op == "search" {
        if !empty(args, &["task", "work_id"])?
            || !search.is_instance_of::<PyDict>()
            || !search.contains("query")?
            || search.len()? != if search.contains("before_work_id")? { 2 } else { 1 }
        {
            return invalid("work search fields differ");
        }
        let query = search.get_item("query")?;
        cursor = get(&search, "before_work_id")?;
        let mut errors = Vec::new();
        if !query.is_instance_of::<PyString>() || !literal(&query.call_method0("strip")?, 200)? {
            errors.push("search.query")
        }
        if !cursor.is_none() && !literal(&cursor, 240)? {
            errors.push("search.before_work_id")
        }
        if !errors.is_empty() {
            return reject(py,errors,"De zoekinvoer is ongeldig. Gebruik een zoekterm van 1 tot 200 tekens en laat before_work_id weg bij de eerste zoekpagina.");
        }
        output.set_item("query", query.call_method0("strip")?)?;
        owner.set_item("query", query)?;
        owner.set_item("before_work_id", &cursor)?;
    } else {
        if !empty(args, &["task", "work_id"])? {
            return invalid("list does not accept task or work id");
        }
        owner.set_item("active_first", true)?;
    }
    let rows=match service.getattr("store")?.call_method("list_owned",(),Some(owner.cast::<PyDict>()?)){
        Ok(rows)=>rows,
        Err(e) if !cursor.is_none()&&e.is_instance_of::<PyValueError>(py)&&e.value(py).str()?.to_str()?=="work search cursor is unavailable for this owner"=>{
            return reject(py,vec!["search.before_work_id"],"De zoekcursor is niet beschikbaar. Zoek opnieuw zonder before_work_id; gebruik voor volgende pagina's alleen de teruggegeven next_before_work_id.")
        }
        Err(e)=>return Err(e)
    };
    let mut selected = Vec::new();
    for row in rows.try_iter()?.take(20) {
        selected.push(view(service, turn, &row?, false)?)
    }
    let truncated = rows.len()? > 20;
    output.set_item("jobs", selected)?;
    output.set_item("truncated", truncated)?;
    if op == "search" {
        output.set_item(
            "next_before_work_id",
            if truncated { Some(rows.get_item(19)?.getattr("spec")?.getattr("work_id")?) } else { None },
        )?;
        output.set_item("search_scope", "stored_private_titles_tasks_results")?;
    }
    output.set_item("planning", scheduler(service)?.call_method0("list")?)?;
    Ok(output.into_any())
}
#[pyfunction]
fn delegation_route<'p>(
    service: &Obj<'p>,
    turn: &Obj<'p>,
    op: &str,
    args: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let py = service.py();
    if !service.call_method1("available_for", (turn,))?.is_truthy()? {
        return denied(py, "delegated work requires its private owner scope");
    }
    predecessor(service, turn, op, &args.get_item("prior_work_id")?)?;
    let revision = args.get_item("revision")?;
    let mut previous = None;
    if matches!(op, "revise_digital" | "schedule_resume") {
        let payload = if op == "revise_digital" { revision.clone() } else { args.get_item("schedule")? };
        if payload.is_instance_of::<PyDict>() && get(&payload, "work_id")?.is_instance_of::<PyString>() {
            let row = load(service, turn, &payload.get_item("work_id")?)?;
            let sid = py.import(CONTRACT)?.getattr("CODEX_SESSION")?;
            if row.getattr("spec")?.getattr("grant")?.getattr("capability_ids")?.contains(sid)? {
                return Ok(Some(
                    dict!(py,"status"=>"not_resumable","work"=>view(service,turn,&row,true)?,
                    "guidance"=>"Vraag me privé in welk Codex-gesprek ik verder moet werken.")
                    .into_any(),
                ));
            }
            previous = Some(row);
        }
    }
    if op == "revise_digital" {
        if !empty(
            args,
            &["task", "work_id", "research", "intent_id", "feedback", "schedule", "schedule_id", "search"],
        )? || !revision.is_instance_of::<PyDict>()
            || revision.len()? != 2
            || !revision.contains("work_id")?
            || !get(&revision, "instruction")?.is_instance_of::<PyString>()
            || !literal(&revision.get_item("instruction")?.call_method0("strip")?, 2000)?
        {
            return invalid("digital correction requires a work ID and instruction");
        }
        // Reload after authority validation. The first read only identified a
        // protected session and cannot authorize a later change.
        let row = load(service, turn, &revision.get_item("work_id")?)?;
        if let Some(first) = previous {
            if row
                .getattr("spec")?
                .getattr("grant")?
                .getattr("capability_ids")?
                .ne(first.getattr("spec")?.getattr("grant")?.getattr("capability_ids")?)?
            {
                return denied(py, "delegated work grant changed during correction");
            }
        }
        if !row.getattr("spec")?.is_instance(&py.import(CONTRACT)?.getattr("DelegatedDigitalWorkSpec")?)? {
            return Ok(Some(dict!(py,"status"=>"not_digital","guidance"=>"Deze bijsturing geldt voor digitale opdrachten. Stop ander werk gericht en neem de gewijzigde opdracht opnieuw aan via de passende route.").into_any()));
        }
        return Ok(Some(service.call_method1(
            "_revise",
            (turn, row, revision.get_item("instruction")?, args.get_item("request_key")?),
        )?));
    }
    if !revision.is_none() {
        return invalid("correction arguments require their own operation");
    }
    if matches!(
        op,
        "schedule_digital"
            | "schedule_resume"
            | "schedule_list"
            | "schedule_cancel"
            | "schedule_cancel_chain"
    ) {
        return Ok(Some(schedule(service, turn, op, args)?));
    }
    if !empty(args, &["schedule", "schedule_id"])? {
        return invalid("schedule arguments require a schedule operation");
    }
    if !args.get_item("search")?.is_none() && op != "search" {
        return invalid("search arguments require their own operation");
    }
    if !matches!(
        op,
        "stop_related"
            | "related"
            | "start"
            | "research"
            | "digital"
            | "list"
            | "search"
            | "get"
            | "result"
            | "stop"
            | "resume"
            | "initiative_list"
            | "initiative_result"
            | "initiative_stop"
            | "initiative_feedback"
    ) {
        return invalid("delegated work operation is invalid");
    }
    if !literal(&args.get_item("request_key")?, 2048)? {
        return invalid("delegated work request key is required");
    }
    if op.starts_with("initiative_") {
        return Ok(Some(initiative(service, turn, op, args)?));
    }
    if !empty(args, &["intent_id", "feedback"])? {
        return invalid("initiative arguments require an initiative operation");
    }
    if op == "research" {
        if service.getattr("research_profile")?.is_none() || !empty(args, &["task", "work_id"])? {
            return denied(py, "public background research is not composed");
        }
    } else if !args.get_item("research")?.is_none() {
        return invalid("research arguments require their explicit operation");
    }
    if op == "digital" && service.getattr("digital_profile")?.is_none() {
        return denied(py, "digital background work is not composed");
    }
    if matches!(op, "list" | "search") {
        return Ok(Some(listing(service, turn, op, args)?));
    }
    Ok(None)
}
register!(delegation_route);

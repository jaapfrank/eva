//! Private return destinations and replay decisions. Database reads, current
//! binding lookup and final compare-and-swap all stay in the host transaction.
use super::*;
use pyo3::exceptions::{PyOSError, PyRuntimeError};
const MODULE: &str = "eva.adapters.postgres.delegated_work_delivery";
const CLAIMED: &str = "DELEGATED_DELIVERY_CLAIMED";
const ACK: &str = "DELEGATED_DELIVERY_ACKNOWLEDGED";
fn positive(s: &str) -> bool {
    (1..=16).contains(&s.len()) && !s.starts_with('0') && s.bytes().all(|b| b.is_ascii_digit())
}
fn message<'a>(id: &'a str, chat: &str) -> Option<&'a str> {
    id.strip_prefix(chat)?.strip_prefix(':').filter(|s| positive(s))
}
#[pyfunction]
fn delegation_destination(d: &Obj<'_>) -> PyResult<()> {
    let uuid = d.py().import("uuid")?.getattr("UUID")?;
    let owner = d.getattr("owner_principal_id")?;
    let user = d.getattr("telegram_user_id")?;
    let chat = d.getattr("chat_id")?;
    if !owner.is_instance(&uuid)?
        || !d.getattr("principal_binding_id")?.is_instance(&uuid)?
        || !user.is_exact_instance_of::<PyInt>()
        || user.lt(1)?
        || !chat.extract::<String>().is_ok_and(|s| positive(&s))
        || chat.ne(user.str()?)?
        || d.getattr("channel")?.ne("telegram_private")?
    {
        return invalid("private work destination is invalid");
    }
    for k in IDS {
        let value = d.getattr(format!("origin_{k}"))?;
        if !nonempty(&value)? || value.len()? > 512 {
            return invalid("private work origin is invalid");
        }
    }
    let origin = format!("telegram:{chat}");
    let person = d.getattr("origin_principal_id")?;
    if d.getattr("origin_conversation_id")?.ne(&origin)? || person.ne(owner.str()?)? && person.ne(&origin)? {
        return invalid("private work destination differs from its origin");
    }
    Ok(())
}
#[pyfunction]
fn delegation_message(d: &Obj<'_>) -> PyResult<u64> {
    let id = d.getattr("origin_message_id")?.extract::<String>()?;
    let chat = d.getattr("origin_conversation_id")?.extract::<String>()?;
    message(&id, &chat)
        .and_then(|v| v.parse().ok())
        .ok_or_else(|| PyValueError::new_err("private work origin has no Telegram message identity"))
}
#[pyfunction]
fn delegation_current(d: &Obj<'_>, bindings: &Obj<'_>) -> PyResult<()> {
    let user = d.getattr("telegram_user_id")?;
    let chat = d.getattr("chat_id")?;
    let owner = d.getattr("owner_principal_id")?.str()?;
    let binding = d.getattr("principal_binding_id")?;
    if bindings.call_method1("resolve", (&user, &chat))?.ne(&owner)?
        || bindings.call_method1("resolve_binding_id", (&user, &chat))?.ne(&binding)?
    {
        return invalid("private work destination binding is not current");
    }
    let origin = d.getattr("origin_principal_id")?;
    if origin.ne(&owner)?
        && bindings
            .call_method(
                "private_bridge_principal",
                (),
                Some(&dict!(d.py(),"principal_id"=>owner,"principal_binding_id"=>binding)),
            )?
            .ne(&origin)?
    {
        return invalid("private work origin alias is not current");
    }
    Ok(())
}
#[pyfunction]
fn delegation_operation(delivery: &Obj<'_>) -> PyResult<String> {
    let identity = attrs(delivery, &["work_id", "spec_sha256", "result_sha256"])?;
    identity.set_item("destination", delivery.getattr("destination")?.call_method0("to_payload")?)?;
    let artifact = delivery.getattr("artifact_sha256")?;
    if !artifact.is_none() {
        identity.set_item("artifact_sha256", artifact)?
    }
    Ok(format!("delegated-completion:{}", canonical(&identity)?))
}
#[pyfunction]
fn delegation_claim<'p>(claim: &Obj<'p>) -> PyResult<Dict<'p>> {
    let result = dict!(claim.py(),"work_id"=>claim.getattr("work_id")?,
        "owner_principal_id"=>claim.getattr("owner_principal_id")?.str()?,
        "principal_binding_id"=>claim.getattr("principal_binding_id")?.str()?,
        "claim_id"=>claim.getattr("claim_id")?,"operation_id"=>claim.getattr("operation_id")?,
        "deadline"=>claim.getattr("deadline")?.call_method0("isoformat")?,"revision"=>claim.getattr("revision")?);
    let artifact = claim.getattr("artifact_sha256")?;
    if !artifact.is_none() {
        result.set_item("artifact_sha256", artifact)?;
        result.set_item("representation", "utf8_document/v1")?;
    }
    Ok(result)
}
#[pyfunction]
fn delegation_binding<'p>(spec: &Obj<'p>, dest: &Obj<'p>) -> PyResult<Dict<'p>> {
    if spec.getattr("audience")?.ne("private")?
        || spec.getattr("owner_principal_id")?.ne(dest.getattr("owner_principal_id")?.str()?)?
        || spec.getattr("principal_binding_id")?.ne(dest.getattr("principal_binding_id")?.str()?)?
    {
        return invalid("private destination differs from work owner");
    }
    Ok(
        dict!(spec.py(),"contract"=>"EvaDelegatedWorkDestinationBinding/v1","work_id"=>spec.getattr("work_id")?,
        "spec_sha256"=>spec.getattr("sha256")?,"destination"=>dest.call_method0("to_payload")?),
    )
}
#[pyfunction]
fn delegation_bound<'p>(rows: &Obj<'p>, spec: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    if rows.len()? == 0 {
        return Ok(None);
    }
    if rows.len()? != 1 {
        return invalid("private destination history is invalid");
    }
    let row = rows.get_item(0)?;
    if row.get_item("event_type")?.ne("DELEGATED_PRIVATE_DESTINATION_BOUND")?
        || row.get_item("sequence")?.ne(1)?
        || !integrity(&row)?
    {
        return invalid("private destination event integrity differs");
    }
    let data = get(&row.get_item("payload")?, "data")?;
    if !data.is_instance_of::<PyDict>() {
        return invalid("private destination data is invalid");
    }
    let dest = rows
        .py()
        .import(MODULE)?
        .getattr("PrivateWorkDestination")?
        .call_method1("from_payload", (get(&data, "destination")?,))?;
    if data.ne(delegation_binding(spec, &dest)?)? {
        return invalid("private destination work binding differs");
    }
    Ok(Some(dest))
}
fn origin_matches(dest: &Obj<'_>, turn: &Obj<'_>, fields: &[&str]) -> PyResult<bool> {
    for k in fields {
        if dest.getattr(format!("origin_{k}"))?.ne(turn.getattr(*k)?)? {
            return Ok(false);
        }
    }
    Ok(true)
}
#[pyfunction]
fn delegation_return<'p>(
    connection: &Obj<'p>,
    store: &Obj<'p>,
    work: &Obj<'p>,
    now: &Obj<'p>,
    read: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let py = work.py();
    let scope = store.getattr("scope")?;
    let mut child = work.getattr("spec")?;
    let direct = read.call1((connection, &scope, &child))?;
    if !direct.is_none() {
        return Ok(Some(direct));
    }
    if child.getattr("contract")?.ne("DelegatedDigitalWork/v4")?
        || child.getattr("audience")?.ne("private")?
    {
        return Ok(None);
    }
    let mut current = work.clone();
    while child.getattr("generation")?.gt(1)? {
        let parent =
            store.call_method1("load_delivery_work", (connection, child.getattr("parent_task_id")?))?;
        let prior = parent.getattr("spec")?;
        let generation = prior.getattr("generation")?.add(1)?;
        let key = format!("{}:{generation}", prior.getattr("work_id")?);
        let expected = py.import("uuid")?.call_method1("uuid5", (scope.getattr("installation_id")?, key))?;
        let error = "private return ancestry differs from its original work";
        if prior.getattr("contract")?.ne(child.getattr("contract")?)?
            || prior.getattr("audience")?.ne("private")?
            || child.getattr("work_id")?.ne(format!("work:eva-resume:{expected}"))?
            || child.getattr("parent_task_id")?.ne(prior.getattr("work_id")?)?
            || child.getattr("generation")?.ne(&generation)?
        {
            return invalid(error);
        }
        for k in [
            "owner_principal_id",
            "principal_binding_id",
            "episode_id",
            "execution_id",
            "source",
            "source_ingress_sha256",
            "grant",
            "task",
        ] {
            if child.getattr(k)?.ne(prior.getattr(k)?)? {
                return invalid(error);
            }
        }
        if parent.getattr("retention_until")?.le(now)?
            || parent.getattr("created_at")?.gt(current.getattr("created_at")?)?
            || !matches!(
                parent.getattr("state")?.extract::<String>().as_deref(),
                Ok("failed" | "ambiguous" | "needs_help" | "stopped")
            )
        {
            return invalid(error);
        }
        let dest = read.call1((connection, &scope, &prior))?;
        if !dest.is_none() && origin_matches(&dest, &prior.getattr("source")?, &IDS)? {
            return Ok(Some(dest));
        }
        current = parent;
        child = prior;
    }
    Ok(None)
}
#[pyfunction]
fn delegation_ingress(events: &Obj<'_>, destination: &Obj<'_>) -> PyResult<bool> {
    if !events.is_truthy()? {
        return Ok(false);
    }
    let head = events.get_item(0)?;
    if head.getattr("event_type")?.ne("INGRESS_COMMITTED")? {
        return Ok(false);
    }
    let payload = head.getattr("payload")?;
    let data = get(&payload, "data")?;
    if !data.is_instance_of::<PyDict>()
        || data.contains("content_erasure")?
        || !get(&data, "project_id")?.is_none()
        || head.getattr("payload_sha256")?.ne(canonical(&payload)?)?
    {
        return Ok(false);
    }
    for k in &IDS[2..] {
        if get(&data, k)?.ne(destination.getattr(format!("origin_{k}"))?)? {
            return Ok(false);
        }
    }
    Ok(true)
}
#[pyfunction]
fn delegation_cutoff<'p>(
    turn: &Obj<'p>,
    chat: &Obj<'p>,
    receipt: &Obj<'p>,
    before: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    if !turn.is_none()
        && (turn.getattr("conversation_id")?.ne(chat)?
            || !turn.getattr("project_id")?.is_none()
            || turn.getattr("audience")?.getattr("kind")?.ne("private_person")?
            || turn.getattr("audience")?.getattr("principal_id")?.ne(turn.getattr("principal_id")?)?)
    {
        return Ok(None);
    }
    if !receipt.is_none()
        && (turn.is_none()
            || turn.getattr("reply_context")?.is_none()
            || receipt.ne(turn.getattr("reply_context")?.getattr("source_ref")?)?)
    {
        return Ok(None);
    }
    let mut cutoff = if now.lt(before)? { now } else { before }.clone();
    if !turn.is_none() {
        let at = turn
            .py()
            .import("datetime")?
            .getattr("datetime")?
            .call_method1("fromisoformat", (turn.getattr("occurred_at")?,))?;
        if at.lt(&cutoff)? {
            cutoff = at
        }
    }
    Ok(Some(cutoff))
}
fn check_receipt<'p>(
    store: &Obj<'p>,
    owner: &Dict<'p>,
    turn: &Obj<'p>,
    row: &Obj<'p>,
    chat: &str,
) -> PyResult<Option<Obj<'p>>> {
    let work_id = row.getattr("work_id")?;
    let reference = row.getattr("receipt")?;
    let at = row.getattr("occurred_at")?;
    let pair = store.call_method("_current", (&work_id,), Some(owner))?;
    let work = pair.get_item(0)?;
    let dest = pair.get_item(1)?;
    if dest.is_none()
        || dest.getattr("origin_conversation_id")?.ne(chat)?
        || (!turn.is_none() && !origin_matches(&dest, turn, &IDS[..3])?)
        || !store.call_method1("_context_source_available", (&dest,))?.is_truthy()?
    {
        return Ok(None);
    }
    let result = store.call_method("authorize_delivery", (&work_id,), Some(owner))?;
    let events = store.call_method1("_delivery_events", (&work_id,))?;
    let module = work.py().import(MODULE)?;
    let outcome = module.call_method1("delivery_outcome", (&work,))?;
    if result.is_none() || outcome.is_none() || events.len()? != 2 {
        return Ok(None);
    }
    let claim = events.get_item(0)?;
    let ack = events.get_item(1)?;
    if claim.get_item("event_type")?.ne(CLAIMED)?
        || ack.get_item("event_type")?.ne(ACK)?
        || !integrity(&claim)?
        || !integrity(&ack)?
        || result.getattr("destination")?.ne(&dest)?
        || result.getattr("output")?.ne(outcome.getattr("output")?)?
        || !work
            .py()
            .import("eva.adapters.postgres.work_execution_check")?
            .call_method1(
                "acknowledged_id",
                (&work, &result, get(&claim.get_item("payload")?.get_item("data")?, "operation_id")?),
            )?
            .is_truthy()?
        || ack.get_item("occurred_at")?.ne(&at)?
        || get(&ack.get_item("payload")?.get_item("data")?, "receipt")?.ne(&reference)?
        || !store
            .getattr("_destination_authority")?
            .call_method1("receipt_matches", (&reference, &dest))?
            .is_truthy()?
        || store.call_method("authorize_delivery", (&work_id,), Some(owner))?.ne(&result)?
        || !store.call_method1("_context_source_available", (&dest,))?.is_truthy()?
    {
        return Ok(None);
    }
    Ok(Some(work))
}
#[pyfunction]
fn delegation_acknowledged<'p>(
    store: &Obj<'p>,
    rows: &Obj<'p>,
    turn: &Obj<'p>,
    chat: &str,
    receipt: &Obj<'p>,
    owner: &Obj<'p>,
    binding: &Obj<'p>,
) -> PyResult<Bound<'p, PyTuple>> {
    let py = rows.py();
    if !receipt.is_none() && rows.len()? != 1 {
        return Ok(PyTuple::empty(py));
    }
    let scope = dict!(py,"owner_principal_id"=>owner,"principal_binding_id"=>binding);
    let mut seen = HashSet::new();
    let mut duplicates = HashSet::new();
    let mut ordered: Vec<(Obj, u64, Obj)> = Vec::new();
    for row in rows.try_iter()? {
        let row = row?;
        let Some(id) = row.getattr("receipt")?.extract::<Option<String>>()? else { continue };
        if !seen.insert(id.clone()) {
            duplicates.insert(id);
            continue;
        }
        let Some(number) = message(&id, chat) else { continue };
        let at = row.getattr("occurred_at")?;
        let mut i = ordered.len();
        for (index, (other, other_id, _)) in ordered.iter().enumerate() {
            if at.gt(other)? || (at.eq(other)? && number.parse::<u64>().unwrap_or(0) > *other_id) {
                i = index;
                break;
            }
        }
        ordered.insert(i, (at, number.parse::<u64>().unwrap_or(0), row));
    }
    let mut found = Vec::new();
    for (at, _, row) in ordered {
        if duplicates.contains(&row.getattr("receipt")?.extract::<String>()?)
            || row
                .getattr("thread_id")?
                .ne(store.call_method1("_delivery_thread", (row.getattr("work_id")?,))?)?
        {
            continue;
        }
        match check_receipt(store, &scope, turn, &row, chat) {
            Ok(Some(work)) => {
                found.push((work, at));
                if turn.is_none() || found.len() == 3 {
                    break;
                }
            }
            Ok(None) => (),
            Err(e)
                if e.is_instance_of::<PyValueError>(py)
                    || e.is_instance_of::<PyRuntimeError>(py)
                    || e.is_instance_of::<PyOSError>(py) =>
            {
                store.call_method1(
                    "_record_rejection",
                    ("acknowledged_context", row.getattr("work_id")?, e.value(py)),
                )?;
            }
            Err(e) => return Err(e),
        }
    }
    PyTuple::new(py, found)
}
#[pyfunction]
fn delegation_disposition<'p>(receipt: &Obj<'p>, error: &Obj<'p>) -> PyResult<Dict<'p>> {
    if !receipt.is_none() && (!nonempty(receipt)? || receipt.len()? > 256) {
        return invalid("delivery receipt is invalid");
    }
    if !error.is_none()
        && !error.extract::<String>().is_ok_and(|s| {
            (1..=80).contains(&s.len())
                && s.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b':' | b'-'))
        })
    {
        return invalid("delivery error code is invalid");
    }
    if receipt.is_none() == error.is_none() {
        return invalid("delivery finish requires one disposition");
    }
    Ok(if receipt.is_none() {
        dict!(receipt.py(),"error_code"=>error)
    } else {
        dict!(receipt.py(),"receipt"=>receipt)
    })
}
#[pyfunction]
fn delegation_finish<'p>(
    state: &Obj<'p>,
    events: &Obj<'p>,
    claim: &Obj<'p>,
    now: &Obj<'p>,
    data: &Dict<'p>,
) -> PyResult<Option<(&'static str, Dict<'p>)>> {
    if state.is_none()
        || !events.is_truthy()?
        || get(&events.get_item(0)?.get_item("payload")?, "data")?.ne(claim.call_method0("to_payload")?)?
        || events.get_item(0)?.get_item("event_type")?.ne(CLAIMED)?
    {
        return invalid("delivery claim differs from durable authority");
    }
    for row in events.try_iter()? {
        if !integrity(&row?)? {
            return invalid("delivery event integrity differs");
        }
    }
    if now.lt(events.get_item(0)?.get_item("occurred_at")?)? {
        return invalid("delivery finish predates its claim");
    }
    let phase = if data.contains("receipt")? { "delivery_acknowledged" } else { "delivery_ambiguous" };
    let current = state.get_item("phase")?;
    if current.ne("delivery_claimed")? {
        if current.eq(phase)? && get(&events.get_item(-1)?.get_item("payload")?, "data")?.eq(data)? {
            return Ok(None);
        }
        return invalid("delivery already has a different terminal disposition");
    }
    if now.ge(claim.getattr("deadline")?)? {
        return Ok(Some(("delivery_ambiguous", dict!(claim.py(),"error_code"=>"claim_expired"))));
    }
    Ok(Some((phase, data.clone())))
}

// The owner binding row is locked before this check. Read the stored
// destination only after rejecting foreign and expired work.
#[pyfunction]
fn delegation_retained(work:&Obj<'_>,owner:&Obj<'_>,binding:&Obj<'_>,now:&Obj<'_>)->PyResult<()>{
    let spec=work.getattr("spec")?;
    if spec.getattr("audience")?.ne("private")?
        ||spec.getattr("owner_principal_id")?.ne(owner.str()?)?
        ||spec.getattr("principal_binding_id")?.ne(binding.str()?)?{
        return failure(work.py(),"eva.adapters.postgres.delegated_work","DelegatedWorkNotFound","delegated work is absent")
    }
    if work.getattr("retention_until")?.le(now)?{
        return invalid("private completion result retention has expired")
    }
    Ok(())
}

#[pyfunction]
fn delegation_delivery<'p>(work:&Obj<'p>,destination:&Obj<'p>,artifact_id:&Obj<'p>,artifact:&Obj<'p>)->PyResult<Option<Obj<'p>>>{
    let py=work.py();
    let module=py.import(MODULE)?;
    let spec=work.getattr("spec")?;
    let (result,output,outcome)=if artifact_id.is_none(){
        let result=module.call_method1("delivery_outcome",(work,))?;
        if destination.is_none()||result.is_none(){return Ok(None)}
        let state=if result.is_instance(&module.getattr("WorkFailureNotice")?)?{
            result.getattr("state")?
        }else{PyString::new(py,"completed").into_any()};
        let output=result.getattr("output")?;
        (result,output,state)
    }else{
        let result=work.getattr("result")?;
        if result.is_none()||!matches!(work.getattr("state")?.extract::<&str>().ok(),Some("succeeded"|"verified"))
            ||!work.getattr("stop_requested_at")?.is_none()||destination.is_none()
            ||artifact.is_none()||artifact.getattr("sha256")?.ne(artifact_id)?{
            return invalid("saved result delivery binding changed")
        }
        (result,artifact.getattr("output")?,PyString::new(py,"completed").into_any())
    };
    let digest=canonical(&result.call_method0("to_payload")?)?;
    Ok(Some(module.call_method1("AuthorizedWorkDelivery",
        (destination,spec.getattr("work_id")?,spec.getattr("sha256")?,digest,output,outcome,artifact_id))?))
}

#[pyfunction]
fn delegation_document<'p>(work_id:&Obj<'p>,result:&Obj<'p>,authority:&Obj<'p>,owner:&Obj<'p>,binding:&Obj<'p>,now:&Obj<'p>)->PyResult<Option<Obj<'p>>>{
    if result.is_none(){return Ok(None)}
    let py=result.py();
    let route=result.getattr("binding")?;
    if route.get_item("owner_principal_id")?.ne(owner.str()?)?
        ||route.get_item("principal_binding_id")?.ne(binding.str()?)?{
        return invalid("document completion owner differs")
    }
    if !authority.call_method1("accepts_route",(&route,))?.is_truthy()?{return Ok(None)}
    let module=py.import(MODULE)?;
    let destination=module.getattr("PrivateWorkDestination")?.call_method1("from_payload",(route.get_item("destination")?,))?;
    if destination.getattr("owner_principal_id")?.ne(owner)?||destination.getattr("principal_binding_id")?.ne(binding)?{
        return invalid("document completion destination owner differs")
    }
    authority.call_method("validate",(&destination,),Some(&dict!(py,"now"=>now)))?;
    Ok(Some(module.call_method1("AuthorizedWorkDelivery",(destination,work_id,result.getattr("definition_sha256")?,
        result.getattr("result_sha256")?,result.getattr("output")?,result.getattr("outcome")?))?))
}

// Split on Unicode scalar boundaries. The channel limit counts UTF-16 units,
// while the immutable stored result contract bounds UTF-8 bytes.
#[pyfunction]
fn delegation_messages<'p>(py:Python<'p>,work_id:&str,output:&str)->PyResult<Bound<'p,PyTuple>>{
    if output.trim().is_empty()||output.len()>65536{return invalid("saved result is outside its contract")}
    if work_id.trim().is_empty()||work_id.chars().count()>240{return invalid("work identity is outside its contract")}
    let mut pieces=Vec::new();
    let mut start=0;
    let mut units=0;
    for (i,c) in output.char_indices(){
        let size=c.len_utf16();
        if units+size>3000{
            pieces.push(&output[start..i]);
            start=i;
            units=0;
        }
        units+=size;
    }
    pieces.push(&output[start..]);
    PyTuple::new(py,pieces)
}

#[pyfunction]
fn delegation_send_guard(claim:&Obj<'_>,expected:&Obj<'_>,current:&Obj<'_>,clock:&Obj<'_>)->PyResult<()>{
    if current.is_none()||current.ne(expected)?||current.getattr("operation_id")?.ne(claim.getattr("operation_id")?)?
        ||clock.call0()?.ge(claim.getattr("deadline")?)?{
        return Err(PyRuntimeError::new_err("delivery authorization expired or changed"))
    }
    Ok(())
}

register!(
    delegation_retained,
    delegation_delivery,
    delegation_document,
    delegation_messages,
    delegation_send_guard,
    delegation_destination,
    delegation_message,
    delegation_current,
    delegation_operation,
    delegation_claim,
    delegation_binding,
    delegation_bound,
    delegation_return,
    delegation_ingress,
    delegation_cutoff,
    delegation_acknowledged,
    delegation_disposition,
    delegation_finish
);

//! Validate the external shape before invoking Eva's existing domain constructors.
use super::*;
use pyo3::exceptions::{PyAttributeError, PyKeyError, PyTypeError};

#[pyfunction]
fn dashboard_ndjson(py: Python<'_>, header: &str) -> PyResult<bool> {
    for item in header.split(',') {
        let mut parts = item.split(';');
        if !parts.next().unwrap_or("").trim().eq_ignore_ascii_case("application/x-ndjson") { continue; }
        let mut quality = 1.0;
        for p in parts {
            if let Some((k,v)) = p.split_once('=') {
                if k.trim().eq_ignore_ascii_case("q") {
                    quality = py.get_type::<pyo3::types::PyFloat>().call1((v.trim(),))
                        .and_then(|n| n.extract::<f64>()).unwrap_or(0.0);
                }
            }
        }
        if quality > 0.0 && quality <= 1.0 { return Ok(true); }
    }
    Ok(false)
}

fn wrap(py: Python<'_>, e: PyErr, msg: &'static str, goal: bool) -> PyErr {
    if e.is_instance_of::<PyKeyError>(py) || e.is_instance_of::<PyTypeError>(py)
        || e.is_instance_of::<PyValueError>(py) || (goal && e.is_instance_of::<PyAttributeError>(py)) {
        let err = invalid(msg);
        err.set_cause(py, Some(e));
        err
    } else { e }
}

#[pyfunction]
fn dashboard_memory_input<'p>(payload: &Map<'p>, recall: bool, model: &Obj<'p>, audience: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = payload.py();
    let mut keys = vec!["audience","conversation_id","installation_id","principal_id","tenant_id"];
    let opts: &[&str] = if recall {
        keys.extend(["allowed_privacy_classes","maximum_facts","project_id","query_purpose","query_text",
                     "recall_id","requested_valid_at","scope","subject_ids"]);
        &[]
    } else {
        keys.extend(["content","document_id","evidence_ref","occurred_at","privacy_class","source_ref","trust"]);
        &["project_id"]
    };
    if !shape(payload,&keys,opts)? {
        return Err(invalid(if recall {"memory recall request has unknown or missing fields"}
                           else {"memory retain request has unknown or missing fields"}));
    }
    let args = payload.copy()?;
    if recall {
        for (k,msg) in [("subject_ids","memory recall subject IDs are invalid"),
                        ("allowed_privacy_classes","memory recall privacy classes are invalid")] {
            let seq = get(&args,k)?.cast_into::<PyList>().map_err(|_| invalid(msg))?;
            if !seq.iter().all(|v| v.is_instance_of::<PyString>()) { return Err(invalid(msg)); }
            args.set_item(k,seq.to_tuple())?;
        }
    } else { args.set_item("project_id",get(payload,"project_id")?)?; }
    (|| {
        args.set_item("audience",audience.call1((get(payload,"audience")?,))?)?;
        model.call((),Some(&args))
    })().map_err(|e| wrap(py,e,if recall {"memory recall request is invalid"} else {"memory retain request is invalid"},false))
}

#[pyfunction]
fn dashboard_wire_turn<'p>(payload: &Map<'p>, audience: &Obj<'p>, turn: &Obj<'p>, binding: &Obj<'p>,
                      message: &Obj<'p>, reply: &Obj<'p>) -> PyResult<(Obj<'p>,Bound<'p,PyTuple>)> {
    let py = payload.py();
    let required = ["audience","conversation_id","installation_id","message_id","occurred_at","principal_id","tenant_id","text"];
    if !shape(payload,&required,&["reply_context","observation_binding","project_id","recent_messages"])? {
        return Err(invalid("conversation turn has unknown or missing fields"));
    }
    (|| {
        let args = project(payload,&required)?;
        let raw = get(payload,"observation_binding")?;
        let obs = if raw.is_none() { raw } else {
            let msg = "conversation observation binding is invalid";
            let d = raw.cast::<PyDict>().map_err(|_| invalid(msg))?;
            if !shape(d,&["media_sha256","media_type","observation_id","source_ref","subject_region_sha256"],&[])? {
                return Err(invalid(msg));
            }
            binding.call((),Some(d))?
        };
        args.set_item("observation_binding",obs)?;
        args.set_item("audience",audience.call1((get(payload,"audience")?,))?)?;
        let r = get(payload,"reply_context")?;
        args.set_item("reply_context",if r.is_none() {r} else {reply.call_method1("from_wire",(r,))?})?;
        args.set_item("project_id",get(payload,"project_id")?)?;
        let result = turn.call((),Some(&args))?;
        let mut recent = Vec::new();
        if let Some(history) = payload.get_item("recent_messages")? {
            let seq = history.cast::<PyList>().map_err(|_| invalid("recent conversation context is invalid"))?;
            if seq.len() > 12 { return Err(invalid("recent conversation context is invalid")); }
            for item in seq.iter() {
                let err = || invalid("recent conversation message is invalid");
                let d = item.cast::<PyDict>().map_err(|_| err())?;
                if !shape(d,&["occurred_at","role","text"],&[])? { return Err(err()); }
                recent.push(message.call((),Some(d))?);
            }
        }
        Ok((result,PyTuple::new(py,recent)?))
    })().map_err(|e| wrap(py,e,"conversation turn is invalid",false))
}

fn iso<'p>(value: Obj<'p>) -> PyResult<Obj<'p>> {
    value.py().import("datetime")?.getattr("datetime")?.call_method1("fromisoformat",
        (value.call_method1("replace",("Z","+00:00"))?,))
}

#[pyfunction]
fn dashboard_goal<'p>(raw: &Obj<'p>, goal: &Obj<'p>, condition: &Obj<'p>) -> PyResult<Obj<'p>> {
    let bad = "durable goal request is invalid";
    let args = raw.cast::<PyDict>().map_err(|_| invalid(bad))?;
    if !shape(args,&["created_at","delivery_recipient","description","goal_id","owner_id",
                     "pivot_instruction","primary_instruction","suitability_field","unsuitable_value","wake"],
              &["followup_instruction"])? { return Err(invalid(bad)); }
    if let Some(value) = args.get_item("followup_instruction")? {
        if !valid_text(&value,usize::MAX)? { return Err(invalid("durable goal followup instruction is invalid")); }
    }
    let wake_bad = "durable goal wake request is invalid";
    let wake = get(args,"wake")?.cast_into::<PyDict>().map_err(|_| invalid(wake_bad))?;
    if !shape(&wake,&["deadline","expected_value","field","provider","resource"],&[])? { return Err(invalid(wake_bad)); }
    (|| {
        let args = args.copy()?;
        let wake = wake.copy()?;
        wake.set_item("deadline",iso(get(&wake,"deadline")?)?)?;
        args.set_item("wake",condition.call((),Some(&wake))?)?;
        args.set_item("created_at",iso(get(&args,"created_at")?)?)?;
        args.set_item("followup_instruction",get(&args,"followup_instruction")?)?;
        goal.call((),Some(&args))
    })().map_err(|e| wrap(raw.py(),e,bad,true))
}

#[pyfunction]
fn dashboard_goal_payload<'p>(state: &Obj<'p>) -> PyResult<Map<'p>> {
    let py = state.py();
    let spec = state.getattr("spec")?;
    let optional = |k: &str| {
        let v = state.getattr(k)?;
        if v.is_none() { Ok(v) } else { v.call_method0("to_payload") }
    };
    let d = row!(py,"artifact"=>optional("artifact")?,"cancellation_reason"=>state.getattr("cancellation_reason")?,
        "contract"=>"EvaDurableGoalState/v1", "delivery_reason"=>state.getattr("delivery_reason")?,
        "delivery_status"=>state.getattr("delivery_status")?,"evidence"=>optional("evidence")?,
        "goal"=>spec.call_method0("to_payload")?,"selected_instruction"=>state.getattr("selected_instruction")?,
        "status"=>state.getattr("status")?);
    if !spec.getattr("followup_instruction")?.is_none() {
        d.set_item("contract","EvaDurableGoalState/v2")?;
        d.set_item("first_artifact",optional("first_artifact")?)?;
        d.set_item("completed_steps",state.getattr("completed_steps")?)?;
        d.set_item("total_steps",2)?;
        d.set_item("usage",row!(py,"effect_dispatch_reservations"=>state.getattr("effect_dispatch_reservations")?,
                                "model_tokens"=>py.None(),"cost"=>py.None()))?;
    }
    Ok(d)
}

#[pyfunction]
fn dashboard_goal_arguments<'p>(operation: &str, payload: &Map<'p>, parse: &Obj<'p>) -> PyResult<Map<'p>> {
    let (keys,error): (&[&str],_) = match operation {
        "admit" => (&["goal","installation_id","tenant_id"],"durable goal request differs"),
        "cancel" => (&["goal_id","installation_id","occurred_at","owner_id","reason","tenant_id"],"goal cancellation request differs"),
        "state" => (&["goal_id","installation_id","owner_id","tenant_id"],"goal state request differs"),
        _ => return Err(invalid("unknown goal request")),
    };
    if !shape(payload,keys,&[])? { return Err(invalid(error)); }
    let args = payload.copy()?;
    if operation == "admit" { args.set_item("goal",parse.call1((get(&args,"goal")?,))?)?; }
    if operation == "cancel" { args.set_item("occurred_at",iso(get(&args,"occurred_at")?)?)?; }
    Ok(args)
}

#[pyfunction]
fn dashboard_result<'p>(source: &Obj<'p>, memory: bool) -> PyResult<Map<'p>> {
    let py = source.py();
    if memory {
        let kw = row!(py,"mode"=>"json");
        let facts = PyList::empty(py);
        for item in source.getattr("confirmed_facts")?.try_iter()? {
            facts.append(item?.call_method("model_dump",(),Some(&kw))?)?;
        }
        return Ok(row!(py,"confirmed_facts"=>facts,"contract"=>"EvaInternalMemoryRecallResult/v1",
            "recall"=>source.getattr("recall")?.call_method("model_dump",(),Some(&kw))?));
    }
    let result = row!(py,"contract"=>"EvaProactiveExpressionClaim/v1");
    result.update(source_attrs(source)?.as_mapping())?;
    Ok(result)
}

fn source_attrs<'p>(source: &Obj<'p>) -> PyResult<Map<'p>> {
    attr(source,&["operation_id","retry_count","revision","source_event_id","text","thread_id","urgency"])
}

pub(super) fn register(m: &Bound<'_,PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(dashboard_ndjson,m)?)?;
    m.add_function(wrap_pyfunction!(dashboard_wire_turn,m)?)?;
    m.add_function(wrap_pyfunction!(dashboard_memory_input,m)?)?;
    m.add_function(wrap_pyfunction!(dashboard_goal,m)?)?;
    m.add_function(wrap_pyfunction!(dashboard_goal_payload,m)?)?;
    m.add_function(wrap_pyfunction!(dashboard_goal_arguments,m)?)?;
    m.add_function(wrap_pyfunction!(dashboard_result,m)?)
}

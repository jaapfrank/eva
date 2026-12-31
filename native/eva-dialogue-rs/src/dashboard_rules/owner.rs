//! Public review projection, provision choices and memory request boundaries.
use super::*;

fn review<'p>(value: Obj<'p>) -> PyResult<Obj<'p>> {
    if value.is_none() { return Ok(value); }
    let py = value.py();
    let v = value.cast::<PyDict>()?;
    let status = project(v,&["state","phase","updated_at","intent_id","thread_id","revision",
                              "source_payload_sha256","payload_sha256"])?;
    status.set_item("reason",py.None())?;
    let blocker = get(v,"blocker")?;
    if blocker.is_none() || matches!(blocker.extract::<&str>(), Ok("background_budget" |
        "model_admission" | "initiative_mandate_unavailable" | "review_preparation_failed" | "review_needs_help")) {
        status.set_item("blocker",blocker)?;
    } else { status.set_item("blocker","unavailable")?; }
    if get(v,"state")?.eq("silence")? && get(v,"phase")?.eq("will_decided")? {
        if let Some(at) = v.get_item("source_at")? { status.set_item("source_at",at)?; }
        let cause = get(v,"silence_cause")?;
        if matches!(cause.extract::<&str>(), Ok("private_unchanged" | "household_empty")) {
            status.set_item("silence_cause",cause)?;
        }
    }
    Ok(status.into_any())
}

#[pyfunction]
fn dashboard_reviews<'p>(page: &Map<'p>, check: &Obj<'p>) -> PyResult<Map<'p>> {
    let py = page.py();
    let result = page.copy()?;
    result.set_item("private_check",check)?;
    if let Some(record) = page.get_item("latest_review")? {
        result.set_item("latest_review",review(record)?)?;
    }
    if let Some(lanes) = page.get_item("review_lanes")? {
        let visible = PyDict::new(py);
        for (name,lane) in lanes.cast::<PyDict>()?.iter() {
            if !matches!(name.extract::<&str>(),Ok("private" | "household")) { continue; }
            let out = PyDict::new(py);
            for k in ["latest_review","unresolved_review"] {
                if let Some(r) = lane.cast::<PyDict>()?.get_item(k)? { out.set_item(k,review(r)?)?; }
            }
            visible.set_item(name,out)?;
        }
        result.set_item("review_lanes",visible)?;
    }
    Ok(result)
}

pub(super) fn digest(v: &Obj<'_>) -> bool {
    v.extract::<&str>().is_ok_and(|s| s.len() == 64 && s.bytes().all(|c| matches!(c,b'0'..=b'9'|b'a'..=b'f')))
}

#[pyfunction]
fn dashboard_provision_receipt<'p>(result: &Map<'p>) -> PyResult<Map<'p>> {
    project(result,&["contract","provision_id","revision","status","in_flight_effect_may_complete"])
}

type Action<'p> = (&'static str, Vec<Obj<'p>>, bool);

// Only fixed route names select host methods. The final bool enforces the
// private-view check before AND after reads or writes exposing private evidence.
#[pyfunction]
fn dashboard_mutation<'p>(op: &str, d: &Map<'p>, query: bool) -> PyResult<Action<'p>> {
    let simple: Option<(&str,&[&str],bool,&str)> = match op {
        "register" => Some(("dashboard_register_household_provision",&["request_id"],true,"invalid household provision registration")),
        "abandon" => Some(("dashboard_abandon_private_review",&["thread_id","expected_revision"],true,"invalid private review recovery request")),
        "stop" => Some(("dashboard_stop_initiative",&["intent_id"],false,"invalid initiative stop request")),
        "feedback" => Some(("dashboard_initiative_feedback",&["intent_id","feedback"],true,"invalid initiative feedback")),
        "revoke" => Some(("dashboard_revoke_initiative_mandate",&[],false,"initiative mandate scope is server-bound")),
        "revise" => Some(("dashboard_revise_initiative_mandate",&["expected_sha256","candidate_sha256"],true,"invalid initiative mandate revision")),
        _ => None,
    };
    if let Some((method,keys,private,msg)) = simple {
        if query || !shape(d,keys,&[])? ||
            (op=="register" && !valid_text(&get(d,"request_id")?,160)?) ||
            (op=="abandon" && (!valid_text(&get(d,"thread_id")?,256)? || !positive(&get(d,"expected_revision")?)?)) {
            return Err(invalid(msg));
        }
        return Ok((method,keys.iter().map(|k| get(d,k)).collect::<PyResult<_>>()?,private));
    }
    let command = "invalid household provision command";
    let version = "invalid household provision version request";
    let trial = "invalid household provision trial request";
    let (method,extra,error): (&str,&[&str],_) = match op {
        "command" => ("dashboard_household_provision_command",&["action"],command),
        "stage" => ("dashboard_stage_household_provision_version",&["choice_id"],version),
        "change" => ("dashboard_change_household_provision_version",&["version_id"],version),
        "undo" => ("dashboard_undo_household_provision_version",&[],version),
        "authorize" => ("dashboard_authorize_household_provision_trial",&["expires_at_epoch","max_effects"],trial),
        "evaluate" => ("dashboard_evaluate_household_provision_trial",&["working","useful","feedback"],trial),
        "acknowledge" => ("dashboard_acknowledge_household_provision_trial_notice",&["notice_id","nonce"],trial),
        _ => return Err(invalid("invalid household provision request")),
    };
    let tail = ["expected_revision","binding_sha256","request_id"];
    let mut keys = vec!["provision_id"];
    keys.extend_from_slice(extra);
    keys.extend(tail);
    if query || !shape(d,&keys,&[])? || !positive(&get(d,"expected_revision")?)? ||
        !valid_text(&get(d,"provision_id")?,160)? || !valid_text(&get(d,"request_id")?,160)?
        || !digest(&get(d,"binding_sha256")?) {
        return Err(invalid(error));
    }
    let mut private = true;
    let valid = match op {
        "command" => match get(d,"action")?.extract::<&str>() {
            Ok("stop" | "pause") => { private = false; true }
            Ok("adopt" | "resume" | "reject" | "retire") => true,
            _ => false,
        },
        "authorize" => positive(&get(d,"expires_at_epoch")?)? && positive(&get(d,"max_effects")?)? && get(d,"max_effects")?.le(16)?,
        "evaluate" => get(d,"working")?.is_exact_instance_of::<PyBool>() &&
            get(d,"useful")?.is_exact_instance_of::<PyBool>() && valid_text(&get(d,"feedback")?,1000)?,
        _ => extra.iter().all(|k| d.get_item(*k).ok().flatten().is_some_and(|v| digest(&v))),
    };
    if !valid { return Err(invalid(if error == trial {"invalid household provision trial choices"} else {error})); }
    Ok((method,keys.into_iter().map(|k| get(d,k)).collect::<PyResult<_>>()?,private))
}

#[pyfunction]
fn dashboard_source_id(id: &str) -> bool {
    id.len() == 36 && id.bytes().enumerate().all(|(i,b)| {
        if matches!(i,8|13|18|23) { b == b'-' } else { matches!(b,b'0'..=b'9'|b'a'..=b'f') }
    })
}

#[pyfunction]
fn dashboard_source_page<'p>(query: &Obj<'p>) -> PyResult<(Obj<'p>,Obj<'p>)> {
    let py = query.py();
    if query.call_method0("multi_items")?.len()? != query.len()? {
        return Err(invalid("unknown or repeated query field"));
    }
    for key in query.try_iter()? {
        if !matches!(key?.extract::<&str>(),Ok("before" | "limit")) { return Err(invalid("unknown or repeated query field")); }
    }
    let raw = query.call_method1("get",("limit","20"))?;
    let s = raw.extract::<&str>()?;
    if s.is_empty() || !s.bytes().all(|b| b.is_ascii_digit()) { return Err(invalid("invalid limit")); }
    Ok((py.get_type::<PyInt>().call1((raw,))?,query.call_method1("get",("before",))?))
}

#[pyfunction]
fn dashboard_memory_change(op: &str, payload: &Map<'_>, direct: bool) -> PyResult<bool> {
    Ok(match op {
        "forget" => payload.len()==1 && get(payload,"confirm")?.is_exact_instance_of::<PyBool>() && get(payload,"confirm")?.is_truthy()?,
        "correct" => shape(payload,&["text"],&[])? && (!direct || valid_text(&get(payload,"text")?,12_000)?),
        "search" => shape(payload,&["text"],&[])? && direct,
        _ => false,
    })
}

pub(super) fn register(m: &Bound<'_,PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(dashboard_reviews,m)?)?;
    m.add_function(wrap_pyfunction!(dashboard_provision_receipt,m)?)?;
    m.add_function(wrap_pyfunction!(dashboard_mutation,m)?)?;
    m.add_function(wrap_pyfunction!(dashboard_source_id,m)?)?;
    m.add_function(wrap_pyfunction!(dashboard_source_page,m)?)?;
    m.add_function(wrap_pyfunction!(dashboard_memory_change,m)?)
}

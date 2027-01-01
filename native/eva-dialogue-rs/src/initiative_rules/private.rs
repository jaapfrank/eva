//! Only consume the existing single idle-worker wakeup. A previously deferred
//! claim may still be runnable even if the scheduler reports no new work.
use super::*;
const API: &str = "eva.bootstrap.private_followup";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(initiative_private_check, m)?)?;
    m.add_function(wrap_pyfunction!(initiative_private_evaluate, m)?)?;
    m.add_function(wrap_pyfunction!(initiative_exchange, m)?)
}

#[pyfunction]
fn initiative_private_check<'p>(store: &Obj<'p>, now: &Obj<'p>) -> PyResult<Option<Dict<'p>>> {
    let py = store.py();
    let getattr = py.import("builtins")?.getattr("getattr")?;
    let attr = |name: &str| getattr.call1((store, name, py.None()));
    let record = attr("_last_private_check")?;
    if record.is_none() {
        let tick = attr("_private_check_tick")?;
        if !tick.is_none() && yes(&tick.call_method0("is_set")?) {
            return Ok(Some(args!(py, "state"=>"queued", "at"=>py.None())));
        }
    }
    if !record.is_instance_of::<PyTuple>() || record.len()? != 2 {
        return Ok(None);
    }
    let status = record.get_item(0)?;
    let Ok(state) = status.extract::<String>() else {
        return Ok(None);
    };
    if !matches!(
        state.as_str(),
        "checking"
            | "blocked"
            | "no_source"
            | "waiting"
            | "silence"
            | "decision"
            | "cancelled"
            | "failed"
            | "unknown"
    ) {
        return Ok(None);
    }
    let at = record.get_item(1)?;
    let dt = py.import("datetime")?;
    if !at.is_instance(&dt.getattr("datetime")?)? || at.getattr("tzinfo")?.is_none() {
        return Ok(None);
    }
    let moment = if now.is_truthy()? {
        now.clone()
    } else {
        py.import(API)?.call_method0("_clock")?
    };
    let elapsed = moment.sub(&at)?;
    if elapsed.lt(dt.call_method0("timedelta")?)? {
        return Ok(None);
    }
    let timeout = getattr.call1((
        store,
        "_private_check_timeout",
        dt.call_method1("timedelta", (0, 300))?,
    ))?;
    let state = if elapsed.ge(timeout)? {
        "stale"
    } else {
        &state
    };
    Ok(Some(
        args!(py, "state"=>state, "at"=>at.call_method0("isoformat")?),
    ))
}

#[pyfunction]
fn initiative_private_evaluate<'p>(
    now: &Obj<'p>,
    last: &Obj<'p>,
    interval: f64,
    ready: &Obj<'p>,
    model: &Obj<'p>,
    authority: &Obj<'p>,
    store: &Obj<'p>,
    outcomes: &Obj<'p>,
    worker: &Obj<'p>,
    clock: &Obj<'p>,
) -> PyResult<(String, String, Obj<'p>)> {
    let py = now.py();
    let blocked = || Ok(("idle".into(), "blocked".into(), last.clone()));
    let open = || ready.call0()?.is_truthy();
    if !interval.is_finite()
        || interval < 0.0
        || !open()?
        || !model
            .call_method0("autonomous_admission_blocker")?
            .is_none()
        || !yes(&model.call_method0("credential_status")?.getattr("ready")?)
    {
        return blocked();
    }
    if let Err(e) = authority.call0().and_then(|a| a.call_method0("policy")) {
        if e.is_instance(py, &py.import(API)?.getattr("InitiativeMandateDenied")?) {
            return blocked();
        }
        return Err(e);
    }
    store.call_method1("refresh_private_family", (now,))?;
    if !open()? {
        return blocked();
    }
    let personal = !last.is_none() && delta_seconds(now, last)? < interval;
    let options = args!(py, "now"=>now, "source_outcomes"=>outcomes.call1((now,))?,
        "exchanges_only"=>personal, "explain_idle"=>true);
    let scheduled = store.call_method("schedule_context_review", (), Some(&options))?;
    if scheduled.eq("mandate_unavailable")? || !open()? {
        return blocked();
    }
    store.setattr("private_check_outcome", py.None())?;
    let opts = args!(py, "now"=>clock.call0()?);
    let result: String = worker.call_method("run_once", (), Some(&opts))?.extract()?;
    let next = match result.as_str() {
        "idle" | "deferred" | "cancelled" | "waiting_for_model_access" => last.clone(),
        _ => clock.call0()?,
    };
    let state = match result.as_str() {
        "respond" | "silence" => {
            let outcome = store.getattr("private_check_outcome")?;
            if outcome.is_truthy()? {
                return Ok((result, outcome.extract()?, next));
            }
            "unknown"
        }
        "unchanged" => "silence",
        "idle" if scheduled.eq("source_unavailable")? => "failed",
        "idle" if scheduled.eq("no_source")? => "no_source",
        "idle"
        | "deferred"
        | "waiting_for_model_access"
        | "waiting_for_admission"
        | "waiting_for_budget" => "waiting",
        "failed" => "failed",
        "cancelled" => "cancelled",
        _ => "unknown",
    };
    Ok((result, state.to_owned(), next))
}

#[pyfunction]
fn initiative_exchange<'p>(
    runtime: &Obj<'p>,
    view: &Obj<'p>,
    now: &Obj<'p>,
    stamp: &Obj<'p>,
    today: &Obj<'p>,
    after: &Obj<'p>,
) -> PyResult<Option<(Dict<'p>, Dict<'p>)>> {
    let py = runtime.py();
    let sources = view.get_item("sources")?;
    let row = sources.get_item(0)?;
    let response = py.import("eva.application.telegram_ingress")?.getattr("private_response_kind")?;
    if !get(&row, "truncated")?.is_truthy()?
        && response.call1((row.get_item("text")?,))?.is_truthy()?
    {
        return Ok(None);
    }
    let api = py.import(API)?;
    let parse = api.getattr("parse_utc_timestamp")?;
    let family = py.import("eva.bootstrap.family_life")?;
    let candidates = PyList::new(py, [&row])?;
    let mut times = vec![stamp.clone()];
    // Keep a contiguous prefix. Skipping a partial turn or a dismissal could
    // bring back the very suggestion the owner just corrected.
    if !row.get_item("truncated")?.is_truthy()? {
        for item in sources.try_iter()?.skip(1).take(2) {
            let item = item?;
            let at = parse.call1((item.get_item("occurred_at")?,))?;
            let text = item.get_item("text")?;
            if at.le(after)? || at.ge(&times[times.len() - 1])?
                || delta_seconds(now, &at)? > 86400.0
                || item.get_item("truncated")?.is_truthy()?
                || !text.call_method0("strip")?.is_truthy()?
                || response.call1((&text,))?.is_truthy()?
            {
                break;
            }
            candidates.append(item)?;
            times.push(at);
        }
    }
    // The owner-scoped batch checks the current private binding (including
    // its Telegram alias), retained source and journal for every exchange.
    let replies = family.call_method1("_day_replies", (runtime, &candidates, now))?;
    let selected = view.cast::<PyDict>()?.copy()?;
    let pairs = PyList::empty(py);
    selected.set_item("sources", &pairs)?;
    let mut proofs = Vec::new();
    for (i, reply) in replies.try_iter()?.take(times.len()).enumerate() {
        let reply = reply?;
        if reply.is_none() {
            break;
        }
        let done = parse.call1((reply.getattr("generated_at")?,))?;
        if done.lt(&times[i])? || delta_seconds(now, &done)? < 1200.0
            || (i > 0 && done.gt(&times[i - 1])?)
        {
            break;
        }
        let item = candidates.get_item(i)?;
        let exchange = item.cast::<PyDict>()?.copy()?;
        let text = reply.getattr("text")?;
        let limit = if i == 0 { 450 } else { 180 };
        exchange.set_item("reply_text", text.get_item(pyo3::types::PySlice::new(py, 0, limit, 1))?)?;
        exchange.set_item("reply_truncated", text.len()? > limit as usize)?;
        exchange.set_item("reply_classification", "unconfirmed_model_output_not_delivery_proof")?;
        pairs.append(exchange)?;
        if api.call_method1("canonical_json_bytes", (&selected,))?.len()? > 4096 {
            pairs.call_method0("pop")?;
            break;
        }
        proofs.push(family.call_method1("exchange_hash", (item, reply))?);
    }
    if proofs.is_empty() {
        return Ok(None);
    }
    if proofs.len() < sources.len()? {
        selected.set_item("truncated", true)?;
    }
    let binding = args!(py, "local_date"=>today, "source_sha256"=>&proofs[0]);
    if proofs.len() > 1 {
        binding.set_item("earlier_sha256", PyList::new(py, &proofs[1..])?)?;
    }
    Ok(Some((binding, selected)))
}

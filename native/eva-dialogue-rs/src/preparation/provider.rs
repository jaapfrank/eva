//! One provider request. Durable admission comes before the call; completion
//! is recorded before in-memory counters advance. Never retry a failed write.
use super::*;

#[allow(clippy::too_many_arguments)]
pub(crate) fn conversation_generate<'py>(
    ports: &Obj<'py>,
    model: &Obj<'py>,
    memory: &Obj<'py>,
    names: &Obj<'py>,
    completed: &Obj<'py>,
    advice: &Obj<'py>,
    prior: &Obj<'py>,
    measurement: &Obj<'py>,
    effort: &Obj<'py>,
    changed: bool,
    repairing: bool,
) -> PyResult<(Obj<'py>, Obj<'py>)> {
    let py = ports.py();
    let api = py.import(CONVERSATION)?;
    let none = py.None().into_bound(py);
    let turn = ports.getattr("turn")?;
    let journal = ports.getattr("model_journal")?;
    let individual = granted(&optional(model, "journals_provider_requests")?)?;
    let request = if !journal.is_none() && !individual {
        journal.call_method1("begin_model_request", (&turn,))?
    } else {
        none.clone()
    };
    let mirror = memory.getattr("style_mirror")?;
    let digest = if mirror.is_none() {
        none.clone()
    } else {
        api.getattr("hashlib")?
            .call_method1("sha256", (mirror.call_method1("encode", ("utf-8",))?,))?
            .call_method0("hexdigest")?
    };
    if !request.is_none() {
        api.call_method1(
            "_record_model_memory_context",
            (&turn, &journal, &request, &digest),
        )?;
    }
    let factory = optional(&ports.getattr("actions")?, "reply_guard")?;
    let guard = if factory.is_callable() {
        let voice = py.import(VOICE)?;
        let stop = voice.getattr("STOP_VOICE_WORK")?;
        let bridge = voice.getattr("SPEAK_AND_CONTINUE")?;
        let verify = voice.getattr("VERIFY_VOICE")?;
        let mut durable = Vec::new();
        for receipt in ports.getattr("receipts")?.cast_into::<PyList>()?.iter() {
            let key = name(&receipt)?;
            if !key.eq(&stop)? && !key.eq(&bridge)? && !key.eq(&verify)? {
                durable.push(receipt);
            }
        }
        factory.call1((&turn, PyTuple::new(py, durable)?))?
    } else {
        none.clone()
    };
    let review = ports.getattr("review")?;
    let blocked = !guard.is_none()
        || repairing
        || review.getattr("listing")?.is_truthy()?
        || !review.getattr("gap")?.is_none()
        || review.getattr("empty_lookup")?.is_truthy()?;
    let observer = if individual { &journal } else { &none };
    let (generated, start): (Obj<'py>, f64) = ports
        .call_method1(
            "invoke",
            (
                model, memory, names, completed, advice, prior, observer, digest, blocked, effort,
            ),
        )?
        .extract()?;
    if !measurement.is_none() {
        let args = PyDict::new(py);
        args.set_item("changed", changed)?;
        let now = api.call_method0("monotonic")?.extract::<f64>()?;
        args.set_item(
            "elapsed_ms",
            ((now - start) * 1000.0).round_ties_even() as i64,
        )?;
        args.set_item("usage", generated.getattr("usage")?)?;
        measurement.call_method("advised", (), Some(&args))?;
    }
    ports.call_method1("model_timing", (&generated, start))?;
    if !journal.is_none() && !request.is_none() {
        journal.call_method1(
            "complete_model_request",
            (&turn, request, generated.getattr("usage")?),
        )?;
    }
    ports
        .getattr("usages")?
        .call_method1("append", (generated.getattr("usage")?,))?;
    ports
        .getattr("timings")?
        .call_method1("append", (generated.getattr("timing")?,))?;
    Ok((generated, guard))
}

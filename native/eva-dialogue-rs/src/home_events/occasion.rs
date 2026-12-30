//! Select retained work identities without replaying an action. Bind a reply
//! to the same snapshot used for its receipt, preparation and source checks.
use super::*;
fn hex(value: &str, n: usize) -> bool {
    value.len() == n && value.bytes().all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f'))
}
fn work_id(id: &str) -> bool {
    if let Some(key) = id.strip_prefix("work:eva-initiative:") {
        return hex(key, 64);
    }
    if let Some(key) = id.strip_prefix("work:eva-resume:") {
        let mut parts = key.split('-');
        return [8, 4, 4, 4, 12].into_iter().all(|n| parts.next().is_some_and(|s| hex(s, n)))
            && parts.next().is_none();
    }
    false
}
#[pyfunction]
fn ha_completion_candidates<'p>(outcomes: &Obj<'p>, private_only: bool) -> PyResult<Vec<(String, Map<'p>)>> {
    let py = outcomes.py();
    let mut candidates = Vec::new();
    let mut seen = HashSet::new();
    for row in outcomes.try_iter()? {
        let row = row?;
        let reported = get(&row, "reported_output")?;
        let complete =
            matches!(val(&get(&row, "work_outcome")?, "state")?.as_str(), "succeeded" | "verified")
                && bounded(&field(&reported, "text")?, usize::MAX)?
                && hex(&val(&reported, "output_sha256")?, 64)
                && hex(&val(&row, "result_sha256")?, 64);
        if !complete && (private_only || !get(&row, "verified_reads")?.is_truthy()?) {
            continue;
        }
        let key = if get(&row, "result_sha256")?.is_none() { "outcome_sha256" } else { "result_sha256" };
        let id = val(&row, "work_id")?;
        let spec = val(&row, "spec_sha256")?;
        let result = val(&row, key)?;
        if !work_id(&id) || !hex(&spec, 64) || !hex(&result, 64) {
            continue;
        }
        let binding = row!(py,"work_id"=>id,"spec_sha256"=>spec);
        binding.set_item(key, result)?;
        let evidence = get(&row, "research_evidence_sha256")?;
        if !evidence.is_none() {
            if !hex(&evidence.extract::<String>().unwrap_or_default(), 64) {
                continue;
            }
            binding.set_item("research_evidence_sha256", evidence)?
        }
        let hash = digest(binding.as_any())?;
        let suffix = py.get_type::<PyInt>().call1((hash, 16))?.str()?.to_string();
        if seen.insert(suffix.clone()) {
            candidates.push((suffix, binding))
        }
    }
    Ok(candidates)
}
fn positive(s: &str) -> bool {
    !s.is_empty() && !s.starts_with('0') && s.bytes().all(|c| c.is_ascii_digit())
}
#[pyfunction]
fn ha_verified_contact<'p>(
    store: &Obj<'p>,
    events: &Tup<'p>,
    principal: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<Option<(Obj<'p>, Obj<'p>, Obj<'p>)>> {
    let py = now.py();
    let Some(last) = events.len().checked_sub(1) else { return Ok(None) };
    let receipt = events.get_item(last)?;
    let data = receipt.getattr("payload")?.get_item("data")?;
    if !data.is_instance_of::<PyDict>() {
        return Ok(None);
    }
    let prepared = store.call_method1("_prepared_expression_data", (events,))?;
    let source = store.call_method1("_observed_event", (events,))?;
    let mandate = store.call_method0("_private_contact_authority")?.get_item(1)?;
    let at = receipt.getattr("occurred_at")?;
    if !receipt.getattr("event_type")?.eq("PROACTIVE_EXPRESSION_DELIVERED")?
        || at.gt(now)?
        || val(&data, "channel")? != "telegram"
        || !get(&data, "provider_message_id")?.is_truthy()?
        || !data.get_item("source_event_id")?.eq(prepared.get_item("source_event_id")?)?
        || !data.get_item("source_event_id")?.eq(source.getattr("source_event_id")?)?
    {
        return Ok(None);
    }
    let expected = row!(py,"owner_principal_id"=>principal,"mandate_sha256"=>mandate,
        "source_sha256"=>store.call_method1("_private_expression_source_sha256",(&source,))?);
    if !get(&prepared, "private_contact")?.eq(expected)? {
        return Ok(None);
    }
    let mut payload = source.getattr("payload")?;
    if !matches!(val(&payload, "review_cause")?.as_str(), "private_family_moment" | "recent_private_exchange")
        && !get(&payload, "native_completion_source")?.is_instance_of::<PyDict>()
    {
        return Ok(None);
    }
    if payload.contains("native_completion_source")? {
        let message = val(&data, "provider_message_id")?;
        let Some((destination, id)) = message.rsplit_once(':') else { return Ok(None) };
        if !destination.strip_prefix("telegram:").is_some_and(positive) || !positive(id) {
            return Ok(None);
        }
        let day = py.import("datetime")?.call_method1("timedelta", (1,))?;
        if now.call_method1("__sub__", (&at,))?.gt(day)? {
            return Ok(None);
        }
        payload = copy(&payload)?.into_any();
        payload.set_item("native_contact_destination", destination)?;
    }
    Ok(Some((at, prepared.get_item("expression")?, payload)))
}
#[pyfunction]
fn ha_family_responses<'p>(
    store: &Obj<'p>,
    rows: &Obj<'p>,
    principal: &Obj<'p>,
    alias: &str,
    topics: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = rows.py();
    let classify = py.import("eva.application.telegram_ingress")?.getattr("private_response_kind")?;
    let result = PyDict::new(py);
    let prefix = format!("{alias}:");
    for row in rows.try_iter()? {
        let row = row?;
        let payload = row.getattr("payload")?;
        let hash = row.getattr("payload_sha256")?.call_method0("hex")?;
        if !digest(&payload)?.eq(&hash)? {
            return Err(err("private response hash differs"));
        }
        let feedback = payload.get_item("data")?;
        let control = feedback.get_item("private_response")?;
        let kind = control.get_item("kind")?;
        if !val(&control, "source_ref")?.starts_with(&prefix)
            || !classify.call1((val(&feedback, "text")?,))?.eq(&kind)?
        {
            continue;
        }
        let prior = store.call_method1("_verified_contact", (row.getattr("thread_id")?, principal, now))?;
        if !prior.is_truthy()? {
            continue;
        }
        let binding = get(&prior.get_item(2)?, "private_family_source")?;
        let key = text(&binding, "topic_binding")?;
        if key.is_none() || !topics.contains(&key)? {
            continue;
        }
        let at = row.getattr("occurred_at")?;
        if let Some(old) = result.get_item(&key)? {
            let muted = kind.eq("mute")?;
            let old_muted = old.get_item(1)?.eq("mute")?;
            if !muted && old_muted || muted == old_muted && !at.gt(old.get_item(0)?)? {
                continue;
            }
        }
        result.set_item(key, (at, kind, binding, hash))?;
    }
    Ok(result)
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    exports!(m, ha_verified_contact, ha_family_responses, ha_completion_candidates)
}

//! Native result and failure evidence. Neither model prose nor a verified
//! subset of prior reads permits repeating a tool or reclaiming a job.
use super::*;
use pyo3::types::PySlice;
const API: &str = "eva.adapters.postgres.initiative_source_outcomes";
const FAILURES: &str = "eva.adapters.postgres.initiative_failure_context";
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        outcome_target,
        initiative_validate_outcome,
        outcome_result,
        outcome_bundle,
        outcome_failure_source,
        outcome_failure
    )
}

#[pyfunction]
fn outcome_target(value: &Obj<'_>) -> bool {
    let Ok(value) = value.extract::<String>() else {
        return false;
    };
    if let Some(id) = value.strip_prefix("work:eva-initiative:") {
        return digest(id);
    }
    let Some(id) = value.strip_prefix("work:eva-resume:") else {
        return false;
    };
    id.len() == 36
        && id.bytes().enumerate().all(|(i, c)| {
            if matches!(i, 8 | 13 | 18 | 23) {
                c == b'-'
            } else {
                c.is_ascii_digit() || matches!(c, b'a'..=b'f')
            }
        })
}
fn failed(work: &Obj<'_>) -> PyResult<bool> {
    let state = work.getattr("state")?;
    Ok(state.eq("failed")? || state.eq("ambiguous")? || state.eq("needs_help")?)
}
fn usage<'p>(work: &Obj<'p>) -> PyResult<Obj<'p>> {
    let value = work.getattr("usage")?;
    if value.is_none() {
        Ok(value)
    } else {
        value.call_method0("to_payload")
    }
}
fn outcome<'p>(work: &Obj<'p>) -> PyResult<Dict<'p>> {
    let result = work.getattr("result")?;
    Ok(
        fields!(work.py(),"state"=>work.getattr("state")?,"completed_at"=>work.getattr("completed_at")?.call_method0("isoformat")?,
        "error_code"=>work.getattr("error_code")?,"error_fingerprint"=>work.getattr("error_fingerprint")?,"usage"=>usage(work)?,
        "result_sha256"=>if result.is_none(){None}else{Some(checksum(&result.call_method0("to_payload")?)?)}),
    )
}

#[pyfunction]
fn initiative_validate_outcome<'p>(
    authority: &Obj<'p>,
    work: &Obj<'p>,
    conn: &Obj<'p>,
    time: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = work.py();
    let owner = authority.getattr("owner")?;
    let spec = work.getattr("spec")?;
    let denied = py.import(API)?.getattr("InitiativeMandateDenied")?;
    if !spec.get_type().is(py
        .import("eva.contracts.delegated_digital_work")?
        .getattr("DelegatedInitiativeDigitalWorkSpec")?)
        || !spec.getattr("owner_principal_id")?.eq(owner.getattr("_owner")?.str()?)?
        || !spec.getattr("principal_binding_id")?.eq(owner.getattr("_binding")?.str()?)?
        || !failed(work)?
        || !work.getattr("result")?.is_none()
        || !work.getattr("stop_requested_at")?.is_none()
        || !work.getattr("lease_owner")?.is_none()
        || work.getattr("retention_until")?.le(time)?
    {
        return Err(custom(&denied, "retained native failure source is not current"));
    }
    let turn = authority.call_method(
        "_retained_work_source",
        (work,),
        Some(&fields!(py,"now"=>time,"_connection"=>conn)),
    )?;
    let timeline = authority.getattr("timeline")?;
    let id = spec.getattr("origin")?.getattr("thread_id")?;
    let parent = timeline.call_method1("load", (&id,))?;
    let events = timeline.call_method1("events", (id,))?;
    let bad = || custom(&denied, "retained native failure parent differs");
    if !parent.getattr("phase")?.eq("initiative_blocked")?
        || !parent.getattr("status")?.eq("needs_help")?
        || !events.is_truthy()?
    {
        return Err(bad());
    }
    let last = events.get_item(-1)?;
    let payload = last.getattr("payload")?;
    let data = payload.call_method1("get", ("data", PyDict::new(py)))?;
    if !last.getattr("event_type")?.eq("PERSONAL_INITIATIVE_BLOCKED")?
        || !checksum(&payload)?.eq(last.getattr("payload_sha256")?)?
        || !get(&data, "work_id")?.eq(spec.getattr("work_id")?)?
        || !get(&data, "spec_sha256")?.eq(spec.getattr("sha256")?)?
        || !get(&data, "work_state")?.eq(work.getattr("state")?)?
        || !get(&data, "delegated_usage")?.eq(usage(work)?)?
    {
        return Err(bad());
    }
    Ok(turn)
}

#[pyfunction]
fn outcome_result<'p>(
    work: &Obj<'p>,
    id: &Obj<'p>,
    verified: &Obj<'p>,
    unavailable: &Obj<'p>,
    more: bool,
    others: bool,
) -> PyResult<Dict<'p>> {
    let py = work.py();
    let data = outcome(work)?;
    let spec = work.getattr("spec")?;
    let task = spec.getattr("task")?;
    let question = fields!(py,"text"=>task.get_item(PySlice::new(py,0,1200,1))?,
        "sha256"=>hash(py,task.extract::<String>()?.as_bytes())?,"truncated"=>task.len()?>1200,"is_new_instruction"=>false);
    let status = if verified.is_truthy()? {
        "verified_receipt_available"
    } else if unavailable.is_truthy()? {
        "unverified_or_failed"
    } else {
        "no_retained_ha_reads"
    };
    let coverage = fields!(py,"more_reads_omitted"=>more,"more_outcomes_omitted"=>others,"historical_not_current_state"=>true,
        "context_truncated"=>false,"read_status"=>status);
    let result = work.getattr("result")?;
    let report = if result.is_none() || result.getattr("output")?.is_none() {
        None
    } else {
        let text = result.getattr("output")?;
        Some(fields!(py,"text"=>text.get_item(PySlice::new(py,0,384,1))?,
            "output_sha256"=>result.getattr("output_sha256")?,"truncated"=>text.len()?>384,"semantic_verification"=>false))
    };
    Ok(
        fields!(py,"work_id"=>id,"spec_sha256"=>spec.getattr("sha256")?,"result_sha256"=>get(&data,"result_sha256")?,
        "outcome_sha256"=>checksum(&data)?,"completed_at"=>get(&data,"completed_at")?,"work_outcome"=>data,
        "source_question"=>question,"reported_output"=>report,"verified_reads"=>verified,"unavailable_reads"=>unavailable,"coverage"=>coverage),
    )
}

// Count each item separately. Previously every discarded receipt caused the
// complete prefix of already accepted outcomes to be encoded all over again.
#[pyfunction]
fn outcome_bundle<'p>(items: &Obj<'p>, limit: usize) -> PyResult<Obj<'p>> {
    let py = items.py();
    let mut output = Vec::new();
    let mut bytes = 2usize;
    for item in items.try_iter()? {
        let mut item = item?;
        let verified = item.get_item("verified_reads")?;
        let mut receipts = Vec::new();
        for row in verified.try_iter()? {
            let row = row?;
            if get(&row, "action")?.eq("research_current_options")? {
                receipts.push(row.get_item("source")?.get_item("receipt_sha256")?.extract::<String>()?);
            }
        }
        if !receipts.is_empty() {
            receipts.sort();
            item.set_item("research_evidence_sha256", checksum(PyList::new(py, receipts)?.as_any())?)?;
        }
        let prefix = bytes + usize::from(!output.is_empty());
        let mut size = canonical(&item)?.len()?;
        if prefix + size > limit && verified.is_truthy()? {
            let coverage = item.get_item("coverage")?;
            coverage.set_item("context_truncated", true)?;
            coverage.set_item("omitted_reason", "whole_context_byte_bound")?;
            size = canonical(&item)?.len()?;
            while prefix + size > limit && verified.len()? > 0 {
                let removed = verified.call_method0("pop")?;
                size = size.saturating_sub(canonical(&removed)?.len()? + usize::from(verified.len()? > 0));
            }
        }
        if prefix + size > limit {
            item=fields!(py,"work_id"=>item.get_item("work_id")?,"status"=>"omitted","reason"=>"whole_context_byte_bound",
                "verified_reads"=>PyList::empty(py),"reported_output"=>py.None()).into_any();
            size = canonical(&item)?.len()?;
        }
        if prefix + size <= limit {
            output.push(item);
            bytes = prefix + size;
        }
    }
    Ok(pyo3::types::PyTuple::new(py, output)?.into_any())
}

#[pyfunction]
fn outcome_failure_source<'p>(
    authority: &Obj<'p>,
    parent: &Obj<'p>,
    events: &Obj<'p>,
    id: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    if !parent.getattr("phase")?.eq("initiative_blocked")?
        || !parent.getattr("status")?.eq("needs_help")?
        || !events.is_truthy()?
    {
        return Ok(None);
    }
    let start = events.get_item(0)?;
    let end = events.get_item(-1)?;
    if !start.getattr("event_type")?.eq("PERSONAL_INTENT_ADOPTED")?
        || !end.getattr("event_type")?.eq("PERSONAL_INITIATIVE_BLOCKED")?
    {
        return Ok(None);
    }
    for event in events.try_iter()? {
        let event = event?;
        if !checksum(&event.getattr("payload")?)?.eq(event.getattr("payload_sha256")?)?
            || event.getattr("occurred_at")?.gt(now)?
        {
            return Ok(None);
        }
    }
    let adoption = start.getattr("payload")?.get_item("data")?;
    let blocked = end.getattr("payload")?.get_item("data")?;
    let work_id = get(&blocked, "work_id")?;
    if !get(&adoption, "intent_id")?.eq(id)?
        || !get(&blocked, "intent_id")?.eq(id)?
        || !get(&adoption, "origin")?.eq("eva_initiative")?
        || !get(&adoption, "principal_id")?.eq(authority.getattr("owner")?.getattr("_owner")?.str()?)?
        || !outcome_target(&work_id)
    {
        return Ok(None);
    }
    let work = authority
        .py()
        .import(FAILURES)?
        .call_method1("_current_work", (authority, work_id, now))?
        .get_item(0)?;
    let spec = work.getattr("spec")?;
    let origin = spec.getattr("origin")?;
    if !failed(&work)?
        || !origin.getattr("intent_id")?.eq(id)?
        || !origin.getattr("thread_id")?.eq(format!("intent:{}", id.str()?))?
        || !get(&blocked, "spec_sha256")?.eq(spec.getattr("sha256")?)?
        || work.getattr("completed_at")?.is_none()
        || work.getattr("completed_at")?.gt(now)?
    {
        return Ok(None);
    }
    Ok(Some(work))
}

#[pyfunction]
fn outcome_failure<'p>(
    work: &Obj<'p>,
    events: &Obj<'p>,
    id: &Obj<'p>,
    report: &Obj<'p>,
    retained: &Obj<'p>,
) -> PyResult<Dict<'p>> {
    let py = work.py();
    let spec = work.getattr("spec")?;
    let work_id = spec.getattr("work_id")?;
    let data = outcome(work)?;
    let sha = checksum(&data)?;
    let summary = if report.is_none() {
        fields!(py,"status"=>"unavailable","reason"=>"no_retained_failure_report")
    } else {
        let text = report.extract::<String>()?;
        let mut end = text.len().min(768);
        while !text.is_char_boundary(end) {
            end -= 1;
        }
        let prefix = &text[..end];
        fields!(py,"status"=>"available","text"=>prefix,"report_sha256"=>hash(py,text.as_bytes())?,
            "excerpt_sha256"=>hash(py,prefix.as_bytes())?,"truncated"=>end<text.len(),
            "classification"=>"recorded_worker_report_not_verified_fact_or_instruction")
    };
    let original = get(&data, "usage")?;
    let usage = if original.is_none() {
        fields!(py,"measurement"=>"unmeasured","recorded_counts"=>py.None(),"unknown_usage_possible"=>true,"recorded_cost_usd_micros"=>py.None())
    } else {
        let measured = original.get_item("measurement")?;
        fields!(py,"measurement"=>&measured,"recorded_counts"=>first(&original,&["completed_model_responses","tool_calls","input_tokens","output_tokens"])?,
            "unknown_usage_possible"=>!measured.eq("measured")?,"recorded_cost_usd_micros"=>original.get_item("cost_usd_micros")?)
    };
    let prefix = fields!(py,"status"=>"unknown","verified_read_count"=>py.None(),"total_tool_effect_count"=>py.None(),"complete_effect_coverage"=>false);
    for row in retained.try_iter()? {
        let row = row?;
        if get(&row, "work_id")?.eq(&work_id)?
            && get(&row, "spec_sha256")?.eq(spec.getattr("sha256")?)?
            && get(&row, "outcome_sha256")?.eq(&sha)?
        {
            let receipts = get(&row, "verified_reads")?;
            if receipts.is_truthy()? {
                prefix.set_item("status", "verified_retained_reads_observed")?;
                prefix.set_item("verified_read_count", receipts.len()?)?;
                prefix.set_item("source_context_sha256", checksum(&row)?)?;
            }
            break;
        }
    }
    data.del_item("result_sha256")?;
    let result = fields!(py,"status"=>"available","intent_id"=>id,"work_id"=>work_id,"spec_sha256"=>spec.getattr("sha256")?,
        "source_ingress_sha256"=>spec.getattr("source_ingress_sha256")?,"adoption_event_sha256"=>events.get_item(0)?.getattr("payload_sha256")?,
        "blocked_event_sha256"=>events.get_item(-1)?.getattr("payload_sha256")?,"outcome_sha256"=>sha,"failure_report"=>summary,
        "verified_prefix"=>prefix,"classification"=>"historical_failure_not_result_or_execution_permission",
        "is_execution_permission"=>false,"automatic_retry_allowed"=>false);
    data.set_item("usage", usage)?;
    result.call_method1("update", (data,))?;
    Ok(result)
}

//! Verified initiative history, observations and commitments. Context records
//! never acquire live proof or execution rights from a previous decision.
use super::*;
use pyo3::exceptions::{PyRuntimeError, PyTypeError};
use pyo3::types::{PySlice, PyTuple};
const API: &str = "eva.adapters.postgres.initiative_context";
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, review_history, review_observations, review_context)
}
fn invalid(reason: &'static str) -> PyErr {
    PyRuntimeError::new_err(reason)
}
fn hex<'p>(raw: &Obj<'p>) -> PyResult<Obj<'p>> {
    raw.py().import("builtins")?.call_method1("bytes", (raw,))?.call_method0("hex")
}
fn verified<'p>(row: &Obj<'p>, field: &str, sha: &str) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let value = row.get_item(field)?;
    let digest = hex(&row.get_item(sha)?)?;
    if !checksum(&value)?.eq(&digest)? {
        return Err(invalid("initiative context source hash differs"));
    }
    let data = get(&value, "data")?;
    if !data.is_instance_of::<PyDict>() {
        return Err(invalid("initiative context source is malformed"));
    }
    Ok((data, digest))
}
fn valid_counter(row: &Obj<'_>, field: &str, minimum: i32) -> PyResult<bool> {
    let n = get(row, field)?;
    Ok(n.is_exact_instance_of::<PyInt>() && n.ge(minimum)?)
}

fn attention(row: &Obj<'_>, next: &Obj<'_>) -> PyResult<()> {
    if next.is_none() {
        return Ok(());
    }
    let py = row.py();
    let bad = || invalid("private orientation attention is malformed");
    let d = next.cast::<PyDict>().map_err(|_| bad())?;
    let mut keys = vec!["requested_at", "at", "reason", "selection_sequence"];
    if d.contains("source_watch")? {
        keys.push("source_watch");
    }
    if !exact(d, &keys)? {
        return Err(bad());
    }
    let validate = || -> PyResult<()> {
        let api = py.import("eva.application.resident_attention")?;
        let choice = fields!(py,"at"=>get(next,"requested_at")?,"reason"=>get(next,"reason")?);
        let at = api.getattr("NextAttention")?.call_method1("from_payload", (choice,))?.getattr("at")?;
        let effective = parse(&get(next, "at")?)?;
        let decided = row.get_item("decided_at")?;
        if at.le(&decided)? || effective.lt(at)? || !valid_counter(next, "selection_sequence", 1)? {
            return Err(bad());
        }
        if let Some(watch) = d.get_item("source_watch")? {
            let time = fields!(py,"decided_at"=>decided,"observed_at"=>row.get_item("source_at")?);
            api.call_method("validate_attention_source_watch", (watch,), Some(&time))?;
        }
        Ok(())
    };
    match validate() {
        Err(e) if e.is_instance_of::<PyValueError>(py) || e.is_instance_of::<PyTypeError>(py) => Err(bad()),
        result => result,
    }
}

fn checkpoint(row: &Obj<'_>, source: &str) -> PyResult<()> {
    let py = row.py();
    let expected =
        first(row, &["checkpoint_id", "operation_id", "phase", "status", "retry_count", "revision"])?;
    let stamp = |key: &str| row.get_item(key)?.call_method1("strftime", ("%Y-%m-%dT%H:%M:%SZ",));
    let err = row.get_item("last_error_fingerprint")?;
    expected.set_item("updated_at", stamp("updated_at")?)?;
    expected.set_item(
        "deadline",
        if row.get_item("deadline")?.is_none() { None } else { Some(stamp("deadline")?) },
    )?;
    expected.set_item("last_error_fingerprint", if err.is_none() { None } else { Some(hex(&err)?) })?;
    let original = row.get_item("original")?.call_method1("get", ("checkpoint", PyDict::new(py)))?;
    let revision = get(&original, "revision")?;
    if !row.get_item("newest_sequence")?.eq(row.get_item("revision")?)?
        || !row.get_item("decided_at")?.eq(row.get_item("updated_at")?)?
        || !checksum(&get(&row.get_item("decision")?, "checkpoint")?)?.eq(checksum(&expected)?)?
        || !revision.is_exact_instance_of::<PyInt>()
        || !revision.eq(1)?
        || !get(&original, "operation_id")?.eq(source)?
        || !row.get_item("operation_id")?.eq(source)?
        || !get(&original, "phase")?.eq("sensory_observed")?
        || !get(&original, "status")?.eq("completed")?
        || !get(&original, "updated_at")?.eq(stamp("source_at")?)?
    {
        return Err(invalid("private orientation checkpoint differs"));
    }
    Ok(())
}
#[pyfunction]
fn review_history<'p>(rows: &Obj<'p>, prefix: &str) -> PyResult<(Bound<'p, PyList>, bool)> {
    let py = rows.py();
    let result = PyList::empty(py);
    for row in rows.try_iter()? {
        let row = row?;
        let (source, source_hash) = verified(&row, "original", "original_sha")?;
        let (record, decision_hash) = verified(&row, "decision", "decision_sha")?;
        let thread = row.get_item("thread_id")?.extract::<String>()?;
        let id = thread.strip_prefix("sensory:").unwrap_or(&thread);
        if !thread
            .strip_prefix(prefix)
            .is_some_and(|s| !s.is_empty() && s.bytes().all(|c| c.is_ascii_digit()))
            || !get(&source, "source")?.eq("initiative-review")?
            || !get(&source, "event_type")?.eq("private_opportunity_review")?
            || !get(&source, "source_event_id")?.eq(id)?
            || !get(&record, "source_event_id")?.eq(id)?
        {
            return Err(invalid("private orientation source binding differs"));
        }
        checkpoint(&row, id)?;
        let usage = get(&record, "usage")?;
        let reason = get(&record, "reason")?;
        let kind = get(&record, "disposition")?;
        let provider = get(&record, "provider")?;
        if !usage.is_instance_of::<PyDict>()
            || !get(&usage, "measurement")?.eq("measured")?
            || !valid_counter(&usage, "model_attempts", 1)?
            || !valid_counter(&usage, "tool_calls", 0)?
            || !valid_counter(&usage, "input_tokens", 0)?
            || !valid_counter(&usage, "output_tokens", 0)?
            || !provider.is_instance_of::<PyString>()
            || !provider.is_truthy()?
            || !valid_text(&reason, 600)?
            || !(kind.eq("silence")? || kind.eq("respond")?)
        {
            return Err(invalid("private orientation decision is malformed"));
        }
        let proposal = get(&record, "initiative")?;
        let status = if proposal.is_instance_of::<PyDict>() {
            get(&proposal, "status")?
        } else {
            py.None().into_bound(py)
        };
        if !proposal.is_none()
            && !(status.eq("adopted")? || status.eq("already_adopted")? || status.eq("not_admitted")?)
        {
            return Err(invalid("private orientation admission status is malformed"));
        }
        let next = get(&record, "next_attention")?;
        attention(&row, &next)?;
        if result.len() < 3 {
            result.append(fields!(py,"decided_at"=>row.get_item("decided_at")?.call_method0("isoformat")?,
                "source_observed_at"=>row.get_item("source_at")?.call_method0("isoformat")?,
                "reason"=>reason.get_item(PySlice::new(py,0,300,1))?,"reason_sha256"=>hash(py,reason.extract::<String>()?.as_bytes())?,
                "reason_truncated"=>reason.len()?>300,"disposition"=>kind,"initiative_status"=>status,"next_attention"=>next,
                "source_event_id"=>id,"source_sha256"=>source_hash,"decision_sha256"=>decision_hash,"decision_sequence"=>row.get_item("revision")?,
                "classification"=>"historical_model_decision_not_owner_preference_or_execution_permission"))?;
        }
    }
    Ok((result, rows.len()? > 3))
}

fn entity_id(name: &str) -> bool {
    let Some((head, tail)) = name.split_once('.') else {
        return false;
    };
    name.len() <= 255
        && !head.is_empty()
        && !tail.is_empty()
        && head.as_bytes()[0].is_ascii_lowercase()
        && head.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_')
        && tail.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'_')
}

#[pyfunction]
fn review_observations<'p>(
    rows: &Obj<'p>,
    maintenance: &Obj<'p>,
    limit: usize,
    projection: &Obj<'p>,
) -> PyResult<Bound<'p, PyList>> {
    let py = rows.py();
    let bad = || fail("private maintenance context requires bounded host metadata");
    if !maintenance.is_instance_of::<PyTuple>() || maintenance.len()? > 1 {
        return Err(bad());
    }
    let result = PyList::empty(py);
    for source in maintenance.try_iter()? {
        let source = source?;
        if !source.is_instance_of::<PyDict>()
            || !get(&source, "source")?.eq("component_maintenance")?
            || !get(&source, "is_current_proof")?.is(PyBool::new(py, false))
            || !get(&source, "is_execution_permission")?.is(PyBool::new(py, false))
            || canonical(&source)?.len()? > 2048
        {
            return Err(bad());
        }
        result.append(source)?;
    }
    for row in rows.try_iter()?.take(limit.saturating_sub(result.len())) {
        let row = row?;
        let (data, _) = verified(&row, "payload", "payload_sha256")?;
        let payload = get(&data, "payload")?;
        if !payload.is_instance_of::<PyDict>() {
            return Err(invalid("initiative household observation is malformed"));
        }
        if get(&payload, "entity_id")?.extract::<String>().is_ok_and(|s| entity_id(&s)) {
            result.append(projection.call1((
                data.get_item("source")?,
                get(&data, "source_event_id")?,
                payload,
                row.get_item("payload_sha256")?,
                row.get_item("occurred_at")?,
            ))?)?;
        }
    }
    Ok(result)
}

fn goals<'p>(rows: &Obj<'p>, principal: &Obj<'p>, limit: usize) -> PyResult<Bound<'p, PyList>> {
    let py = rows.py();
    let values = PyList::empty(py);
    let goal_class = py.import("eva.application.durable_goals")?.getattr("DurableGoalSpec")?;
    for row in rows.try_iter()?.take(limit) {
        let row = row?;
        let (data, original) = verified(&row, "original", "original_sha")?;
        let (_, latest) = verified(&row, "latest", "latest_sha")?;
        let goal = goal_class.call_method1("from_payload", (data,))?;
        if !goal.getattr("owner_id")?.eq(principal)? {
            return Err(invalid("initiative commitment owner differs"));
        }
        let recorded = row.get_item("latest")?.call_method1("get", ("checkpoint", PyDict::new(py)))?;
        for key in ["phase", "status", "revision"] {
            if !get(&recorded, key)?.eq(row.get_item(key)?)? {
                return Err(invalid("initiative commitment projection differs"));
            }
        }
        let at = get(&recorded, "updated_at")?;
        if !at.is_instance_of::<PyString>()
            || !py
                .import("datetime")?
                .getattr("datetime")?
                .call_method1("fromisoformat", (at.call_method1("replace", ("Z", "+00:00"))?,))?
                .eq(row.get_item("updated_at")?)?
        {
            return Err(invalid("initiative commitment projection timestamp differs"));
        }
        let wake = goal.getattr("wake")?;
        let awaited = fields!(py,"is_current_proof"=>false);
        for key in ["provider", "resource", "field", "expected_value"] {
            awaited.set_item(key, wake.getattr(key)?)?;
        }
        values.append(fields!(py,"kind"=>"durable_commitment","goal_id"=>goal.getattr("goal_id")?,
            "title"=>goal.getattr("description")?.get_item(PySlice::new(py,0,256,1))?,
            "phase"=>row.get_item("phase")?,"status"=>row.get_item("status")?,
            "updated_at"=>row.get_item("updated_at")?.call_method0("isoformat")?,
            "deadline"=>wake.getattr("deadline")?.call_method0("isoformat")?,"deadline_kind"=>"wake_wait_timeout_not_calendar_event",
            "awaited_condition"=>awaited,"source_sha256"=>original,"state_sha256"=>latest,"is_execution_permission"=>false))?;
    }
    Ok(values)
}

fn flag(obj: &Obj<'_>, key: &str, size: &mut usize) -> PyResult<()> {
    // Canonical "true" is one byte shorter than "false". These flags are
    // created locally, hence their initial value and wire representation are fixed.
    if !obj.get_item(key)?.is_truthy()? {
        obj.set_item(key, true)?;
        *size = size.saturating_sub(1);
    }
    Ok(())
}
fn trim(
    rows: &Obj<'_>,
    keep: usize,
    coverage: &Obj<'_>,
    marker: &str,
    size: &mut usize,
    limit: usize,
    ordinary: Option<&Obj<'_>>,
) -> PyResult<()> {
    while *size > limit && rows.len()? > keep {
        let last = rows.call_method0("pop")?;
        *size = size.saturating_sub(canonical(&last)?.len()? + usize::from(rows.len()? > 0));
        flag(coverage, marker, size)?;
        flag(coverage, "byte_budget_truncated", size)?;
        if let Some(work) = ordinary {
            flag(work, "truncated", size)?;
        }
    }
    Ok(())
}

#[pyfunction]
fn review_context<'p>(
    principal: &Obj<'p>,
    now: &Obj<'p>,
    observations: &Obj<'p>,
    truncated: bool,
    maintenance: bool,
    rows: &Obj<'p>,
    history: &Obj<'p>,
    ordinary: &Obj<'p>,
) -> PyResult<Dict<'p>> {
    let py = principal.py();
    let api = py.import(API)?;
    let max = api.getattr("_COMMITMENTS")?.extract::<usize>()?;
    let work = goals(rows, principal, max)?;
    let orientation = history.get_item(0)?;
    let missing = PyList::new(
        py,
        [
            "live_connected_service_inventory",
            "live_calendar_events",
            "ordinary_delegated_work_requires_separate_owner_binding",
            "owner_alias_commitments_not_checked",
            "unretained_household_observations",
        ],
    )?;
    let coverage = fields!(py,"own_orientation_history_window_hours"=>48,"own_orientation_history_truncated"=>history.get_item(1)?,
        "own_orientation_history_source"=>"same-owner completed WILL_DECIDED with measured model usage; contacts use separate history",
        "household_observation_window_hours"=>24,"household_history"=>"Latest per entity only. Older history requires an authorized Home Assistant read. Missing history is unknown.",
        "observations_are_current_proof"=>false,"observations_truncated"=>truncated,"commitments_truncated"=>rows.len()?>max,
        "own_work_source"=>"same-scope exact-owner admitted durable commitments only",
        "commitment_selection"=>"unresolved first by deadline, then recent closed within 24h; older closed history retained",
        "missing"=>&missing,"byte_budget_truncated"=>false);
    let zone = py.import("eva.application.cron_schedule")?.call_method0("configured_timezone")?;
    let result = fields!(py,"own_orientation_history"=>&orientation,"observed_at_utc"=>now.call_method0("isoformat")?,
        "local_time"=>now.call_method1("astimezone",(&zone,))?.call_method0("isoformat")?,"timezone"=>zone.getattr("key")?,
        "observations"=>observations,"own_work"=>&work,"coverage"=>&coverage);
    let mut snapshot = None;
    if !ordinary.is_none() {
        let data = projection::review_snapshot(ordinary, now)?;
        let available = get(&data, "available")?;
        result.set_item("ordinary_work", &data)?;
        coverage.set_item("ordinary_work_available", &available)?;
        missing.del_item(2)?;
        if available.is_truthy()? {
            coverage.set_item("ordinary_work_truncated", get(&data, "truncated")?)?;
            snapshot = Some(data);
        } else {
            missing.append("ordinary_delegated_work_current_status_unknown")?;
        }
    }
    let limit =
        api.getattr("_MAX_BYTES")?.extract::<usize>()?.saturating_sub(if maintenance { 512 } else { 0 });
    let mut size = canonical(&result)?.len()?;
    trim(
        observations,
        usize::from(maintenance),
        &coverage,
        "observations_truncated",
        &mut size,
        limit,
        None,
    )?;
    trim(&orientation, 0, &coverage, "own_orientation_history_truncated", &mut size, limit, None)?;
    trim(&work, 0, &coverage, "commitments_truncated", &mut size, limit, None)?;
    if let Some(data) = snapshot {
        trim(&get(&data, "jobs")?, 0, &coverage, "ordinary_work_truncated", &mut size, limit, Some(&data))?;
    }
    if size > limit {
        return Err(invalid(if observations.is_truthy()? {
            "maintenance source cannot fit its private context bound"
        } else {
            "initiative context envelope exceeds its bound"
        }));
    }
    Ok(result)
}

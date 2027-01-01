//! Match only offered, retained observations. Never initiate external work.
use super::*;
use crate::delegation::{clipped, WORK_TITLE_LIMIT};
use pyo3::types::{PySlice, PyTuple};
const API: &str = "eva.adapters.postgres.initiative_attention";
const LABEL: &str = "configured_coverage_not_live_access_or_action_permission";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, review_snapshot, review_annotate, review_binding, review_change)
}

fn snapshot<'p>(value: &Obj<'p>, now: &Obj<'p>) -> PyResult<Option<Dict<'p>>> {
    let py = value.py();
    if !value.is_instance_of::<PyDict>()
        || !get(value, "available")?.is(PyBool::new(py, true))
        || !get(value, "source")?.eq("current_private_owner_work_store")?
    {
        return Ok(None);
    }
    let time = get(value, "as_of")?;
    let rows = get(value, "jobs")?;
    if !time.is_instance_of::<PyString>()
        || time.len()? > 50
        || !(rows.is_instance_of::<PyList>() || rows.is_instance_of::<PyTuple>())
        || (value.contains("coverage")? && !get(value, "coverage")?.is_instance_of::<PyString>())
    {
        return Ok(None);
    }
    let dt = py.import("datetime")?;
    let at = dt
        .getattr("datetime")?
        .call_method1("fromisoformat", (time.call_method1("replace", ("Z", "+00:00"))?,))?;
    if !at.call_method0("utcoffset")?.eq(dt.call_method0("timedelta")?)? || !at.eq(now)? {
        return Ok(None);
    }
    let jobs = PyList::empty(py);
    for row in rows.try_iter()?.take(3) {
        let item = row?;
        if !item.is_instance_of::<PyDict>() {
            return Ok(None);
        }
        let id = get(&item, "work_id")?;
        if !id.is_instance_of::<PyString>()
            || !(1..=240).contains(&id.len()?)
            || !matches!(
                get(&item, "source_conversation_kind")?.extract::<String>().as_deref(),
                Ok("telegram" | "dashboard" | "voice")
            )
        {
            return Ok(None);
        }
        for key in ["spec_sha256", "source_ingress_sha256"] {
            if !get(&item, key)?.extract::<String>().is_ok_and(|s| digest(&s)) {
                return Ok(None);
            }
        }
        for key in ["earlier_attempts", "earlier_uncertain_attempts"] {
            if item.contains(key)? {
                let n = item.get_item(key)?;
                if !n.is_exact_instance_of::<PyInt>() || n.lt(0)? || n.gt(65)? {
                    return Ok(None);
                }
            }
        }
        let title = get(&item, "title")?;
        if title.is_instance_of::<PyString>() && title.len()? > WORK_TITLE_LIMIT {
            let copy = item.cast::<PyDict>()?.copy()?;
            copy.set_item("title", clipped(&title, WORK_TITLE_LIMIT)?)?;
            jobs.append(copy)?;
        } else {
            jobs.append(item)?;
        }
    }
    let out = fields!(py,"available"=>true,"source"=>get(value,"source")?,"as_of"=>time,"jobs"=>&jobs,
        "truncated"=>get(value,"truncated")?.is(PyBool::new(py,true))||rows.len()?>3,"is_execution_permission"=>false);
    if value.contains("coverage")? {
        out.set_item("coverage", get(value, "coverage")?.get_item(PySlice::new(py, 0, 160, 1))?)?;
    }
    while canonical(&out)?.len()? > 6144 {
        if jobs.is_empty() {
            return Ok(None);
        }
        jobs.call_method0("pop")?;
        out.set_item("truncated", true)?;
    }
    Ok(Some(out))
}

#[pyfunction]
pub(super) fn review_snapshot<'p>(value: &Obj<'p>, now: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = value.py();
    match snapshot(value, now) {
        Ok(Some(data)) => return Ok(data),
        Err(e)
            if !e.is_instance_of::<PyValueError>(py)
                && !e.is_instance_of::<pyo3::exceptions::PyTypeError>(py)
                && !e.is_instance_of::<pyo3::exceptions::PyOverflowError>(py) =>
        {
            return Err(e)
        }
        _ => (),
    }
    Ok(
        fields!(py,"available"=>false,"reason"=>"private_work_context_unavailable","is_execution_permission"=>false),
    )
}

fn row_hash<'p>(row: &Obj<'p>) -> PyResult<Obj<'p>> {
    row.py().import("builtins")?.call_method1("bytes", (row.getattr("payload_sha256")?,))?.call_method0("hex")
}

#[pyfunction]
fn review_annotate<'p>(
    conn: &Obj<'p>,
    store: &Obj<'p>,
    context: &Obj<'p>,
    outcomes: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<()> {
    let py = store.py();
    let api = py.import(API)?;
    let coverage = context.call_method1("get", ("coverage", PyDict::new(py)))?;
    if outcomes.is_truthy()? {
        let preferred =
            api.call_method1("_read_selected_observations", (conn, store, context, outcomes, now))?;
        let rows = PyList::empty(py);
        let mut ids = std::collections::HashSet::new();
        for row in preferred.try_iter()? {
            let row = row?;
            ids.insert(row.get_item("source_event_id")?.extract::<String>()?);
            if rows.len() < 8 {
                rows.append(row)?;
            }
        }
        let mut count = preferred.len()?;
        for row in context.call_method1("get", ("observations", PyTuple::empty(py)))?.try_iter()? {
            let row = row?;
            if !ids.contains(&row.get_item("source_event_id")?.extract::<String>()?) {
                count += 1;
                if rows.len() < 8 {
                    rows.append(row)?;
                }
            }
        }
        context.set_item("observations", rows)?;
        coverage.set_item("verified_read_targets_offered", preferred.len()?)?;
        if count > 8 {
            coverage.set_item("observations_truncated", true)?;
        }
    }
    let rows = context.call_method1("get", ("observations", PyTuple::empty(py)))?;
    let preview = fields!(py,"preview"=>true);
    for row in rows.try_iter()? {
        let row = row?;
        let read = || -> PyResult<Dict<'p>> {
            let result = api.call_method(
                "_retained_source",
                (conn, store, row.get_item("source_event_id")?),
                Some(&preview),
            )?;
            if !row_hash(&result.get_item(0)?)?.eq(row.get_item("source_sha256")?)? {
                return Err(fail("offered observation hash differs"));
            }
            let source = api.call_method1("_current_source", (store, result.get_item(1)?))?;
            Ok(fields!(py,"available"=>true,"configuration_sha256"=>source.get_item("configuration_sha256")?,
                "coverage"=>source.get_item("coverage")?,"classification"=>LABEL))
        };
        let info = match read() {
            Ok(v) => v,
            Err(e) if e.is_instance_of::<PyException>(py) => {
                fields!(py,"available"=>false,"reason"=>"no_current_supported_event_coverage; use_existing_native_read_if_permitted")
            }
            Err(e) => return Err(e),
        };
        row.set_item("source_attention", info)?;
    }
    // Count exact bytes once, subtract only removed entries and separators.
    let mut size = canonical(context)?.len()?;
    if size > 8192 && rows.is_truthy()? {
        while size > 8192 && rows.len()? > 0 {
            let item = rows.call_method0("pop")?;
            size = size.saturating_sub(canonical(&item)?.len()? + usize::from(rows.len()? > 0));
        }
        for key in ["observations_truncated", "byte_budget_truncated"] {
            if coverage.contains(key)? {
                coverage.set_item(key, true)?;
            }
        }
    }
    Ok(())
}

#[pyfunction]
fn review_binding<'p>(
    conn: &Obj<'p>,
    store: &Obj<'p>,
    choice: &Obj<'p>,
    original: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<Option<Dict<'p>>> {
    let py = store.py();
    let id = choice.getattr("source_event_id")?;
    if id.is_none() {
        return Ok(None);
    }
    if !store.getattr("_household_binding")?.is_none()
        || store.getattr("_attention_source_resolver")?.is_none()
    {
        return Err(fail("source attention requires its configured private source route"));
    }
    store.call_method0("_initiative_authorizer")?;
    let payload = original.getattr("payload")?;
    let life = payload.call_method1("get", ("life_context", PyDict::new(py)))?;
    let mut selected = None;
    for row in life.call_method1("get", ("observations", PyTuple::empty(py)))?.try_iter()? {
        let row = row?;
        if get(&row, "source_event_id")?.eq(&id)? {
            selected = Some(row);
            break;
        }
    }
    if selected.is_none() {
        for name in ["attention_source", "attention_source_change"] {
            let row = get(&payload, name)?;
            if row.is_instance_of::<PyDict>() && get(&row, "source_event_id")?.eq(&id)? {
                selected = Some(row);
                break;
            }
        }
    }
    let selected = selected.ok_or_else(|| fail("attention source was not offered to this decision"))?;
    let api = py.import(API)?;
    let pair = api.call_method1("_retained_source", (conn, store, &id))?;
    let sha = row_hash(&pair.get_item(0)?)?;
    let event = pair.get_item(1)?;
    if !sha.eq(get(&selected, "source_sha256")?)?
        || event.getattr("occurred_at")?.gt(original.getattr("occurred_at")?)?
    {
        return Err(fail("attention source revision differs from its offered context"));
    }
    let current = api.call_method1("_current_source", (store, &event))?;
    let summary = selected.contains("source_attention")?;
    let offered = get(&selected, if summary { "source_attention" } else { "binding" })?;
    let bad = || fail("attention source coverage changed before commit");
    let available = |v: &Obj| -> PyResult<bool> {
        Ok(v.call_method1("get", ("available", true))?.is(PyBool::new(py, true)))
    };
    if !available(&selected)? || !offered.is_instance_of::<PyDict>() || !available(&offered)? {
        return Err(bad());
    }
    let keys = if summary {
        PyTuple::new(py, ["configuration_sha256", "coverage"])?.into_any()
    } else {
        current.clone()
    };
    for k in keys.try_iter()? {
        let k = k?;
        if !offered.call_method1("get", (&k,))?.eq(current.get_item(k)?)? {
            return Err(bad());
        }
    }
    Ok(Some(fields!(py,"source_event_id"=>event.getattr("source_event_id")?,"source_sha256"=>sha,
        "selected_at"=>api.call_method1("format_required_utc_timestamp",(now,))?,"binding"=>current)))
}

#[pyfunction]
fn review_change<'p>(source: &Obj<'p>, current: &Obj<'p>, row: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = source.py();
    let result = fields!(py,"source"=>source,"change"=>py.None());
    if !row.is_none() {
        let payload = row.getattr("payload")?;
        let sha = row_hash(row)?;
        if !checksum(&payload)?.eq(&sha)? {
            return Err(fail("changed source hash differs"));
        }
        let data = payload.get_item("data")?;
        let change = fields!(py,"source_event_id"=>data.get_item("source_event_id")?,"source_sha256"=>sha,
            "source"=>current.get_item("source")?,"observed_at"=>py.import(API)?.call_method1("format_required_utc_timestamp",(row.getattr("occurred_at")?,))?,
            "event_type"=>data.get_item("event_type")?,"observation"=>data.get_item("payload")?,"binding"=>current,"is_current_proof"=>false,"replayed"=>false);
        if canonical(&change)?.len()? <= 4096 {
            result.set_item("change", change)?;
        }
    }
    Ok(result)
}

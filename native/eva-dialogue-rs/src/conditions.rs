//! Delayed state and arrival triggers. A silent stream is never evidence that
//! a condition held. Confirm each interval with its original source and claim
//! the unchanged database row before delivery.
use super::{execute, Obj, HEART};
use pyo3::exceptions::{
    PyAttributeError, PyKeyError, PyOSError, PyPermissionError, PyRuntimeError, PyTypeError,
    PyValueError,
};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyList};

const READ_LIMIT: usize = 2;
const RETRY_SECONDS: f64 = 60.0;

pub(super) fn duration(config: &Obj<'_>) -> PyResult<f64> {
    let py = config.py();
    let value = config.call_method1("get", ("for_seconds",))?;
    if value.is_none() || value.is_instance_of::<PyBool>() {
        return Ok(0.0);
    }
    // Preserve the adapter's numeric strings, including Unicode decimal digits.
    match py.import("builtins")?.call_method1("float", (value,)) {
        Ok(v) => Ok(v.extract::<f64>()?.max(0.0)),
        Err(e) if e.is_instance_of::<PyTypeError>(py) || e.is_instance_of::<PyValueError>(py) => {
            Ok(0.0)
        }
        Err(e) => Err(e),
    }
}

fn authorized(w: &Obj<'_>, entity: &Obj<'_>, binding: &Obj<'_>) -> PyResult<bool> {
    if !binding.is_truthy()? {
        return Ok(false);
    }
    let py = w.py();
    match w
        .getattr("_condition_source")?
        .call_method1("condition_binding", (entity,))
    {
        Ok(actual) => actual.eq(binding),
        Err(e)
            if e.is_instance_of::<PyAttributeError>(py)
                || e.is_instance_of::<PyValueError>(py)
                || e.is_instance_of::<PyOSError>(py) =>
        {
            Ok(false)
        }
        Err(e) => Err(e),
    }
}

pub(super) fn arm<'py>(
    w: &Obj<'py>,
    trig: &Obj<'py>,
    ts: &Obj<'py>,
    entity: &str,
    value: &str,
    binding: &Obj<'py>,
    changed: &Obj<'py>,
) -> PyResult<()> {
    let py = w.py();
    let entity = entity.into_pyobject(py)?;
    if !authorized(w, &entity, binding)? || changed.is_none() || changed.gt(ts)? {
        w.call_method1("_condition", (trig, ts, "missed"))?;
        return Ok(());
    }
    let after = trig
        .getattr("match_config")?
        .call_method1("get", ("_condition_after",))?;
    let resumed = py
        .import(HEART)?
        .call_method1("source_event_time", (after,))?;
    let last = trig.getattr("last_fired_at")?;
    if (!resumed.is_none() && changed.le(&resumed)?)
        || changed.lt(trig.getattr("created_at")?)?
        || (!last.is_none() && changed.le(&last)?)
    {
        return Ok(());
    }
    let evidence = kw!(py,"since"=>changed,"entity"=>entity,"value"=>value,"binding"=>binding);
    w.call_method("_condition", (trig, ts, "waiting"), Some(&evidence))?;
    Ok(())
}

enum Read<'py> {
    Denied,
    Uncertain,
    Observed { state: Obj<'py>, changed: Obj<'py> },
}

fn observe<'py>(
    w: &Obj<'py>,
    ts: &Obj<'py>,
    entity: &Obj<'py>,
    binding: &Obj<'py>,
) -> PyResult<Read<'py>> {
    let py = w.py();
    let read = || -> PyResult<Read<'py>> {
        let row = w
            .getattr("_condition_source")?
            .call_method1("condition_state", (entity, binding))?;
        if row.eq("denied")? {
            return Ok(Read::Denied);
        }
        let mut fields = row.try_iter()?;
        let (Some(state), Some(changed), None) = (
            fields.next().transpose()?,
            fields.next().transpose()?,
            fields.next().transpose()?,
        ) else {
            return Ok(Read::Uncertain);
        };
        if changed.gt(ts)? {
            return Ok(Read::Uncertain);
        }
        Ok(Read::Observed { state, changed })
    };
    match read() {
        Err(e) if e.is_instance_of::<PyPermissionError>(py) => Ok(Read::Denied),
        Err(e)
            if e.is_instance_of::<PyOSError>(py)
                || e.is_instance_of::<PyValueError>(py)
                || e.is_instance_of::<PyTypeError>(py)
                || e.is_instance_of::<PyKeyError>(py)
                || e.is_instance_of::<PyRuntimeError>(py) =>
        {
            Ok(Read::Uncertain)
        }
        outcome => outcome,
    }
}

// One tick shares even unavailable or denied observations, but each row must
// independently pass the current binding check before using any cached value.
fn confirm<'py>(
    w: &Obj<'py>,
    ts: &Obj<'py>,
    trig: &Obj<'py>,
    since: &Obj<'py>,
    prior: &Obj<'py>,
    reads: &mut Vec<(String, Read<'py>)>,
) -> PyResult<bool> {
    let py = w.py();
    let get = |name: &str| prior.call_method1("get", (name,));
    if get("status")?.eq("uncertain")? && elapsed(ts, &trig.getattr("updated_at")?)? < RETRY_SECONDS
    {
        return Ok(false);
    }
    let (entity, target, binding) = (get("entity")?, get("value")?, get("binding")?);
    if !entity.is_truthy()? || !target.is_truthy()? || !authorized(w, &entity, &binding)? {
        w.call_method1("_condition", (trig, ts, "missed"))?;
        return Ok(false);
    }
    let key = binding.extract::<&str>()?;
    let read = if let Some(idx) = reads.iter().position(|(id, _)| id == key) {
        &reads[idx].1
    } else {
        if reads.len() >= READ_LIMIT {
            return Ok(false);
        }
        let idx = reads.len();
        reads.push((key.to_owned(), observe(w, ts, &entity, &binding)?));
        &reads[idx].1
    };
    let status = match read {
        Read::Denied => "missed",
        Read::Uncertain => {
            let evidence =
                kw!(py,"since"=>since,"entity"=>entity,"value"=>target,"binding"=>binding);
            w.call_method("_condition", (trig, ts, "uncertain"), Some(&evidence))?;
            return Ok(false);
        }
        Read::Observed { state, .. } if !state.eq(&target)? => "not_met",
        Read::Observed { changed, .. } if !changed.eq(since)? => "interrupted",
        Read::Observed { .. } => return Ok(true),
    };
    w.call_method1("_condition", (trig, ts, status))?;
    Ok(false)
}

fn elapsed(ts: &Obj<'_>, start: &Obj<'_>) -> PyResult<f64> {
    ts.sub(start)?.call_method0("total_seconds")?.extract()
}

pub(super) fn tick<'py>(w: &Obj<'py>, ts: &Obj<'py>, out: &Bound<'py, PyList>) -> PyResult<()> {
    let py = w.py();
    let store = w.getattr("store")?;
    let mut pending = Vec::new();
    for kind in ["ha_state", "arrival"] {
        let filter = kw!(py,"status"=>"active","trigger_kind"=>kind);
        for row in store
            .call_method("list_triggers", (), Some(&filter))?
            .try_iter()?
        {
            let trig = row?;
            let since = trig.getattr("pending_since")?;
            if !since.is_none() {
                let delta = trig.getattr("updated_at")?.sub(ts)?;
                let key: (i32, i32, i32) = (
                    delta.getattr("days")?.extract()?,
                    delta.getattr("seconds")?.extract()?,
                    delta.getattr("microseconds")?.extract()?,
                );
                pending.push((key, trig, since));
            }
        }
    }
    // Stable across both trigger kinds. Oldest updates get first access to
    // the two source reads. Do not lose microsecond order to a floating clock.
    pending.sort_by_key(|row| row.0);
    let mut reads = Vec::new();
    for (_, trig, since) in pending {
        let start = py.import(HEART)?.call_method1("_to_utc", (&since,))?;
        let cfg = trig.getattr("match_config")?;
        if elapsed(ts, &start)? < duration(&cfg)? {
            continue;
        }
        let prior = cfg.call_method1("get", ("_condition", PyDict::new(py)))?;
        if !confirm(w, ts, &trig, &since, &prior, &mut reads)? {
            continue;
        }
        let kind = trig.getattr("trigger_kind")?;
        let id = trig.getattr("trigger_id")?;
        let fingerprint = format!("{kind}:{id}:{}", start.call_method0("isoformat")?);
        let once = cfg
            .call_method1("get", ("one_shot_on_fire", kind.eq("arrival")?))?
            .is_truthy()?;
        let claim = kw!(py,"fingerprint"=>fingerprint,"now"=>ts,"complete"=>once,"expected"=>&trig);
        let fired = store.call_method("record_event_fire", (id,), Some(&claim))?;
        if !fired.is_none() {
            let ctx = kw!(py,"entity_id"=>prior.get_item("entity")?,"new_state"=>prior.get_item("value")?,
                "person_name"=>cfg.call_method1("get",("person_name",""))?);
            execute(w, &fired, ts, &ctx, out)?;
        }
    }
    Ok(())
}

//! Input polling for the heartbeat. No response data survives this tick.
//! Mail is owner-only. Calendar sources are fetched independently per principal.
use super::{execute, first, ordinary, Obj, HEART};
use crate::initiative_rules::periodic::Poll;
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PySlice};

fn get<'py>(data: &Obj<'py>, key: &str) -> PyResult<Obj<'py>> {
    data.call_method1("get", (key,))
}
fn text<'py>(data: &Obj<'py>, keys: &[&str]) -> PyResult<Obj<'py>> {
    first(data, keys, &"".into_pyobject(data.py())?.into_any())?
        .str()
        .map(|s| s.into_any())
}
fn matches(cfg: &Obj<'_>, key: &str, value: &Obj<'_>) -> PyResult<bool> {
    let needle = get(cfg, key)?;
    if !needle.is_truthy()? {
        return Ok(true);
    }
    let search = needle.str()?.call_method0("strip")?.call_method0("lower")?;
    value.call_method0("lower")?.contains(search)
}

fn fire<'py>(
    w: &Obj<'py>,
    trig: &Obj<'py>,
    ts: &Obj<'py>,
    key: &str,
    context: &Obj<'py>,
    out: &Bound<'py, PyList>,
) -> PyResult<()> {
    let cfg = trig.getattr("match_config")?;
    let opts = kw!(w.py(),"fingerprint"=>key,"now"=>ts,"complete"=>get(&cfg,"one_shot_on_fire")?.is_truthy()?);
    let claimed = w.getattr("store")?.call_method(
        "record_event_fire",
        (trig.getattr("trigger_id")?,),
        Some(&opts),
    )?;
    if !claimed.is_none() {
        execute(w, &claimed, ts, context, out)?
    }
    Ok(())
}

#[pyfunction]
pub(crate) fn mail<'py>(
    py: Python<'py>,
    w: &Obj<'py>,
    ts: &Obj<'py>,
    out: &Bound<'py, PyList>,
) -> PyResult<()> {
    let reader = w.getattr("_agentmail_reader")?;
    let owner = w.getattr("_agentmail_owner_principal_id")?;
    // Avoid a database roundtrip during the cooldown. Reserve under the
    // worker lock only after finding a trigger, then recheck for races.
    if reader.is_none() || owner.is_none() || !Poll::Mail.due(w, ts)? {
        return Ok(());
    }
    let filter = kw!(py,"principal_id"=>owner,"status"=>"active","trigger_kind"=>"agentmail");
    let triggers = w
        .getattr("store")?
        .call_method("list_triggers", (), Some(&filter))?;
    if !triggers.is_truthy()? || !Poll::Mail.reserve(w, ts)? {
        return Ok(());
    }
    let Some(messages) = ordinary(py, reader.call1((5,)))? else {
        return Ok(());
    };
    if !messages.is_truthy()? {
        return Ok(());
    }
    for msg in messages.try_iter()? {
        let msg = msg?;
        let mid = text(&msg, &["message_id"])?.call_method0("strip")?;
        if !mid.is_truthy()? {
            continue;
        }
        let sender = text(&msg, &["sender", "from"])?;
        let subject = text(&msg, &["subject"])?;
        let snippet = text(&msg, &["snippet", "preview"])?;
        let body = "{} {} {}"
            .into_pyobject(py)?
            .call_method1("format", (&sender, &subject, snippet))?;
        let key = format!("mail:{}", mid.str()?);
        for row in triggers.try_iter()? {
            let trig = row?;
            let cfg = trig.getattr("match_config")?;
            if !matches(&cfg, "sender_contains", &sender)?
                || !matches(&cfg, "subject_contains", &subject)?
                || !matches(&cfg, "keyword", &body)?
            {
                continue;
            }
            let ctx = kw!(py,"message_id"=>&mid,"sender"=>&sender,"subject"=>&subject);
            fire(w, &trig, ts, &key, &ctx, out)?;
        }
    }
    Ok(())
}

#[pyfunction]
pub(crate) fn calendar<'py>(
    py: Python<'py>,
    w: &Obj<'py>,
    ts: &Obj<'py>,
    out: &Bound<'py, PyList>,
) -> PyResult<()> {
    let reader = w.getattr("_calendar_reader")?;
    if reader.is_none() {
        return Ok(());
    }
    let filter = kw!(py,"status"=>"active","trigger_kind"=>"calendar");
    let triggers = w
        .getattr("store")?
        .call_method("list_triggers", (), Some(&filter))?;
    if !triggers.is_truthy()? {
        return Ok(());
    }
    let api = py.import(HEART)?;
    let dt = api.getattr("datetime")?;
    let sources = PyDict::new(py);
    for row in triggers.try_iter()? {
        let trig = row?;
        let owner = trig.getattr("principal_id")?;
        let events = if let Some(batch) = sources.get_item(&owner)? {
            batch
        } else {
            let batch = match ordinary(py, reader.call1((&owner, ts)))? {
                Some(v) if v.is_truthy()? => v,
                _ => PyList::empty(py).into_any(),
            };
            sources.set_item(&owner, &batch)?;
            batch
        };
        let cfg = trig.getattr("match_config")?;
        let n = api.call_method1("_safe_int", (get(&cfg, "lead_minutes")?, 15))?;
        let lead = if n.lt(1)? {
            1.0
        } else if n.gt(1440)? {
            1440.0
        } else {
            n.extract::<f64>()?
        };
        for event in events.try_iter()? {
            let e = event?;
            let start = first(&e, &["start", "start_utc"], &py.None().into_bound(py))?;
            if !start.is_truthy()? {
                continue;
            }
            let stamp = match (|| -> PyResult<Obj<'py>> {
                let date = if start.is_instance(&dt)? {
                    start
                } else {
                    dt.call_method1("fromisoformat", (start.str()?,))?
                };
                api.call_method1("_to_utc", (date,))
            })() {
                Ok(v) => v,
                Err(err)
                    if err.is_instance_of::<PyTypeError>(py)
                        || err.is_instance_of::<PyValueError>(py) =>
                {
                    continue
                }
                Err(err) => return Err(err),
            };
            let delta = stamp
                .sub(ts)?
                .call_method0("total_seconds")?
                .extract::<f64>()?
                / 60.0;
            if !(0.0..=lead).contains(&delta) {
                continue;
            }
            let summary = text(&e, &["summary", "title"])?;
            if !matches(&cfg, "keyword", &summary)? {
                continue;
            }
            let uid = first(&e, &["uid", "id"], &summary)?
                .str()?
                .get_item(PySlice::new(py, 0, 48, 1))?;
            let iso = stamp.call_method0("isoformat")?;
            let key = format!("cal:{}:{}", uid.str()?, iso.str()?);
            let ctx = kw!(py,"summary"=>summary,"start"=>iso,"uid"=>uid);
            fire(w, &trig, ts, &key, &ctx, out)?;
        }
    }
    Ok(())
}

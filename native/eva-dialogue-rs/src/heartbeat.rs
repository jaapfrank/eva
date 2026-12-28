//! One claim, one execution, one delivery. The database transition must succeed
//! before each effect. Uncertain acknowledgements are never retried here.
use super::{Obj, PyDict, PyException};
use pyo3::prelude::*;
use pyo3::types::{PyList, PyTuple};

#[path = "sources.rs"]
pub(super) mod sources;
const HEART: &str = "eva.application.eva_heartbeat";
fn ordinary<T>(py: Python<'_>, r: PyResult<T>) -> PyResult<Option<T>> {
    match r {
        Ok(v) => Ok(Some(v)),
        Err(e) if e.is_instance_of::<PyException>(py) => Ok(None),
        Err(e) => Err(e),
    }
}

#[pyfunction]
pub(super) fn execute_trigger<'py>(
    py: Python<'py>,
    w: &Obj<'py>,
    t: &Obj<'py>,
    ts: &Obj<'py>,
    ctx: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    let api = py.import(HEART)?;
    let opts = kw!(py,"now"=>ts);
    let advance = |from: &str, to: &str| -> PyResult<bool> {
        w.getattr("store")?
            .call_method("advance_fire", (t, from, to), Some(&opts))?
            .is_truthy()
    };
    let mut rendered = "".into_pyobject(py)?.into_any();
    let mut llm = false;
    let attempt = (|| -> PyResult<&'static str> {
        if t.getattr("execution_mode")?.eq("agent")? && w.getattr("_agent_fn")?.is_none() {
            return Ok(if advance("claimed", "unavailable")? {
                "unavailable"
            } else {
                "uncertain"
            });
        }
        if !advance("claimed", "executing")? {
            return Ok("uncertain");
        }
        let result = ordinary(
            py,
            (|| -> PyResult<Obj<'py>> {
                let payload = t.getattr("action_payload")?;
                let payload = if payload.is_truthy()? {
                    payload
                } else {
                    PyDict::new(py).into_any()
                };
                let agent = w.getattr("_agent_fn")?;
                if t.getattr("execution_mode")?.eq("agent")? && !agent.is_none() {
                    let prompt = first(&payload, &["prompt", "message"], &t.getattr("name")?)?
                        .str()?
                        .call_method0("strip")?;
                    let limit = api.getattr("MAX_AGENT_TOKENS")?;
                    let n = api.call_method1(
                        "_safe_int",
                        (payload.call_method1("get", ("max_tokens",))?, &limit),
                    )?;
                    let budget = if n.lt(32)? {
                        32i32.into_pyobject(py)?.into_any()
                    } else if n.gt(&limit)? {
                        limit
                    } else {
                        n
                    };
                    llm = true;
                    w.call_method0("_count_agent_call")?;
                    let reply = agent.call1((t, &prompt, budget, ctx))?;
                    if reply.is_instance_of::<pyo3::types::PyString>() {
                        let clean = reply.call_method0("strip")?;
                        if !clean
                            .call_method0("casefold")?
                            .eq(prompt.call_method0("casefold")?)?
                        {
                            return Ok(clean);
                        }
                    }
                } else if !payload.call_method1("get", ("prompt",))?.is_truthy()? {
                    let template = first(&payload, &["message"], &t.getattr("name")?)?
                        .str()?
                        .call_method0("strip")?;
                    return w.call_method1("_render_deterministic", (template, ctx));
                }
                Ok("".into_pyobject(py)?.into_any())
            })(),
        )?;
        if let Some(text) = result {
            rendered = text
        }
        if !rendered.is_truthy()? {
            return Ok(if advance("executing", "failed")? {
                "failed"
            } else {
                "uncertain"
            });
        }
        if !advance("executing", "executed")? {
            return Ok("uncertain");
        }
        let send = w.getattr("_deliver_fn")?;
        let state = if send.is_none() {
            "unavailable"
        } else {
            match send.call1((t, &rendered, ctx)) {
                Ok(ack) if ack.is(true.into_pyobject(py)?) => "delivered",
                Ok(_) => "uncertain",
                Err(e)
                    if e.value(py)
                        .is_instance(&api.getattr("TriggerSuppressed")?)? =>
                {
                    "suppressed"
                }
                Err(e) if e.is_instance_of::<PyException>(py) => "uncertain",
                Err(e) => return Err(e),
            }
        };
        Ok(if advance("executed", state)? {
            state
        } else {
            "uncertain"
        })
    })();
    let state = ordinary(py, attempt)?.unwrap_or("uncertain");
    api.call_method1(
        "TriggerFireResult",
        (
            t.getattr("trigger_id")?,
            t.getattr("principal_id")?,
            t.getattr("name")?,
            t.getattr("trigger_kind")?,
            t.getattr("execution_mode")?,
            ts,
            rendered,
            llm,
            state == "delivered",
            state,
        ),
    )
}

fn first<'py>(dict: &Obj<'py>, keys: &[&str], default: &Obj<'py>) -> PyResult<Obj<'py>> {
    for key in keys {
        let v = dict.call_method1("get", (*key,))?;
        if v.is_truthy()? {
            return Ok(v);
        }
    }
    Ok(default.clone())
}

fn execute<'py>(
    w: &Obj<'py>,
    trigger: &Obj<'py>,
    ts: &Obj<'py>,
    ctx: &Obj<'py>,
    out: &Bound<'py, PyList>,
) -> PyResult<()> {
    let opts = kw!(w.py(),"now"=>ts,"event_context"=>ctx);
    out.append(w.call_method("_execute_trigger", (trigger,), Some(&opts))?)
}

#[pyfunction]
pub(super) fn heartbeat_tick<'py>(
    py: Python<'py>,
    w: &Obj<'py>,
    ts: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    // Record first use in the service journal, without task or household data.
    static ENTERED: std::sync::Once = std::sync::Once::new();
    ENTERED.call_once(|| {
        if std::env::var_os("JOURNAL_STREAM").is_some() {
            use std::io::Write;
            let _ = writeln!(std::io::stderr(), "Eva Rust active: scheduled actions");
        }
    });
    let results = PyList::empty(py);
    // Each polling source has a separate error boundary. Preserve earlier
    // receipts if a later record fails or a source is temporarily offline.
    ordinary(
        py,
        (|| -> PyResult<()> {
            let due = w
                .getattr("store")?
                .call_method1("claim_due_time_triggers", (ts, w.getattr("_compute_next")?))?;
            for t in due.try_iter()? {
                let ctx = kw!(py,"scheduled_at"=>ts.call_method0("isoformat")?);
                execute(w, &t?, ts, &ctx, &results)?;
            }
            Ok(())
        })(),
    )?;
    for method in ["_tick_agentmail", "_tick_calendar", "_tick_hysteresis"] {
        ordinary(py, w.call_method1(method, (ts, &results)))?;
    }
    let house = w.call_method1("_reserve_house_hook", (ts,))?.is_truthy()?
        && ordinary(py, w.getattr("_house_hooks")?.call1((ts,)))?.is_some();
    let (mut llm, mut deterministic, mut agent) = (0usize, 0usize, 0usize);
    for result in results.iter() {
        llm += usize::from(result.getattr("used_llm")?.is_truthy()?);
        let mode = result.getattr("execution_mode")?;
        deterministic += usize::from(mode.eq("deterministic")?);
        agent += usize::from(mode.eq("agent")?);
    }
    py.import(HEART)?.call_method1(
        "HeartbeatTickReport",
        (
            ts,
            PyTuple::new(py, results.iter())?,
            llm,
            deterministic,
            agent,
            house,
        ),
    )
}

fn raw(dict: &Obj<'_>, key: &str) -> PyResult<String> {
    let value = dict.call_method1("get", (key,))?;
    if !value.is_truthy()? {
        Ok(String::new())
    } else {
        value.str()?.extract()
    }
}
fn strip(s: &str) -> &str {
    s.trim_matches(|c: char| c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}'))
}
fn normal(s: &str) -> String {
    strip(s).to_lowercase()
}
fn missing(s: &str) -> bool {
    matches!(s, "" | "unknown" | "unavailable")
}

fn matches_event(
    kind: &str,
    cfg: &Obj<'_>,
    payload: &Obj<'_>,
    eid: &str,
    old: &str,
    new: &str,
) -> PyResult<bool> {
    let want = normal(&raw(cfg, "entity_id")?);
    if !want.is_empty() && want != eid {
        return Ok(false);
    }
    if kind == "ha_state" {
        if want.is_empty() || missing(new) {
            return Ok(false);
        }
        let to = normal(&raw(cfg, "to_state")?);
        let from = normal(&raw(cfg, "from_state")?);
        return Ok((to.is_empty() || to == new) && (from.is_empty() || from == old));
    }
    let member = normal(&raw(cfg, "member_id")?);
    let name = normal(&raw(cfg, "person_name")?);
    if want.is_empty()
        && (member.is_empty() && name.is_empty()
            || !eid.is_empty()
                && !eid.starts_with("person.")
                && !eid.starts_with("device_tracker."))
    {
        return Ok(false);
    }
    let home = |s: &str| {
        matches!(s, "home" | "arrived" | "present")
            || (s == "on" && want.starts_with("binary_sensor."))
    };
    if !home(new) || home(old) || missing(old) {
        return Ok(false);
    }
    if !member.is_empty() {
        return Ok(normal(&raw(payload, "member_id")?) == member);
    }
    if !want.is_empty() {
        return Ok(true);
    }
    let person = normal(&raw(payload, "person_name")?);
    Ok(name
        == if person.is_empty() {
            eid.split_once('.').map(|(_, n)| n).unwrap_or("")
        } else {
            &person
        })
}

#[pyfunction]
pub(super) fn ingest_event<'py>(
    py: Python<'py>,
    w: &Obj<'py>,
    kind: &str,
    payload: &Obj<'py>,
    ts: &Obj<'py>,
    binding: &Obj<'py>,
    changed: &Obj<'py>,
) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    let kinds: &[&str] = match kind {
        "webhook" => &["webhook"],
        "ha_state" => &["ha_state", "arrival"],
        "arrival" => &["arrival"],
        _ => return Ok(out),
    };
    let store = w.getattr("store")?;
    let (eid, old, new, topic, event_id) = if kind == "webhook" {
        let topic = strip(&raw(payload, "topic")?).to_owned();
        let mut id = raw(payload, "event_id")?;
        if id.is_empty() {
            id = format!("{topic}:{}", ts.call_method0("isoformat")?.str()?)
        }
        (String::new(), String::new(), String::new(), topic, id)
    } else {
        (
            raw(payload, "entity_id")?,
            raw(payload, "old_state")?,
            raw(payload, "new_state")?,
            String::new(),
            String::new(),
        )
    };
    let value = normal(&new);
    let entity = normal(&eid);
    let before = normal(&old);
    for &tk in kinds {
        let active = kw!(py,"status"=>"active","trigger_kind"=>tk);
        for row in store
            .call_method("list_triggers", (), Some(&active))?
            .try_iter()?
        {
            let trig = row?;
            let cfg = trig.getattr("match_config")?;
            let fp = if tk == "webhook" {
                let target = raw(&cfg, "topic")?;
                if !strip(&target).is_empty() && strip(&target) != topic {
                    continue;
                }
                format!("webhook:{event_id}")
            } else {
                let matched = matches_event(tk, &cfg, payload, &entity, &before, &value)?;
                let pending = trig.getattr("pending_since")?;
                if !pending.is_none() {
                    let prior = cfg.call_method1("get", ("_condition", PyDict::new(py)))?;
                    if !prior.call_method1("get", ("entity",))?.eq(&eid)?
                        || !prior.call_method1("get", ("binding",))?.eq(binding)?
                    {
                        continue;
                    }
                    if !changed.is_none() && changed.le(&pending)? {
                        continue;
                    }
                    if matched && !changed.is_none() {
                        w.call_method1("_arm", (&trig, ts, &eid, &new, binding, changed))?;
                    } else if missing(&value) {
                        let evidence = kw!(py,"since"=>pending,"entity"=>&eid,"value"=>prior.call_method1("get",("value",))?,
                            "binding"=>prior.call_method1("get",("binding",))?);
                        w.call_method("_condition", (&trig, ts, "uncertain"), Some(&evidence))?;
                    } else if !prior.call_method1("get", ("value",))?.eq(&value)? {
                        w.call_method1("_condition", (&trig, ts, "not_met"))?;
                    }
                    continue;
                }
                if !matched {
                    continue;
                }
                if py
                    .import(HEART)?
                    .call_method1(
                        "_safe_float",
                        (cfg.call_method1("get", ("for_seconds",))?, 0.0),
                    )?
                    .gt(0.0)?
                {
                    w.call_method1("_arm", (&trig, ts, &eid, &new, binding, changed))?;
                    continue;
                }
                let stamp = ts
                    .call_method("replace", (), Some(&kw!(py,"microsecond"=>0)))?
                    .call_method0("isoformat")?;
                let identity = if eid.is_empty() {
                    trig.getattr("trigger_id")?.str()?.extract::<String>()?
                } else {
                    eid.clone()
                };
                format!("{tk}:{identity}:{new}:{}", stamp.str()?)
            };
            let complete = cfg
                .call_method1("get", ("one_shot_on_fire", tk == "arrival"))?
                .is_truthy()?;
            let opts = kw!(py,"fingerprint"=>fp,"now"=>ts,"complete"=>complete);
            let fire = store.call_method(
                "record_event_fire",
                (trig.getattr("trigger_id")?,),
                Some(&opts),
            )?;
            if !fire.is_none() {
                let ctx = py.import("builtins")?.getattr("dict")?.call1((payload,))?;
                execute(w, &fire, ts, &ctx, &out)?;
            }
        }
    }
    Ok(out)
}

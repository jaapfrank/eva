//! Polling, recovery and delivery. Keep callbacks synchronous and never re-run a claim.
use super::Obj;
use pyo3::exceptions::PyException;
use pyo3::prelude::*;
use pyo3::types::PyDict;

macro_rules! kw {
    ($py:expr, $($name:literal => $value:expr),+ $(,)?) => {{
        let fields = PyDict::new($py);
        $(fields.set_item($name,$value)?;)+
        fields
    }};
}

#[path = "cron.rs"]
mod cron;
#[path = "heartbeat.rs"]
mod heartbeat;
#[path = "sensory.rs"]
mod sensory;
#[path = "initiatives.rs"]
mod initiatives;
#[path = "history.rs"]
mod history;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("TASK_RUNTIME_VERSION", 1)?;
    m.add("HEARTBEAT_CONDITION_VERSION", 1)?;
    m.add("INITIATIVE_VERSION", 1)?;
    m.add("SENSORY_AGE_VERSION", 1)?;
    m.add("SENSOR_ROUTING_VERSION", 1)?;
    m.add("RECORDER_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(history::recorder_matches, m)?)?;
    m.add("OBSERVATION_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(sensory::observation_key, m)?)?;
    m.add_function(wrap_pyfunction!(sensory::observation_members, m)?)?;
    m.add_function(wrap_pyfunction!(sensory::observation_history, m)?)?;
    m.add_function(wrap_pyfunction!(sensory::stale_batch, m)?)?;
    m.add_function(wrap_pyfunction!(initiatives::idle_capacity, m)?)?;
    m.add_function(wrap_pyfunction!(sensory::state_key, m)?)?;
    m.add("RECALL_SIZE_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(initiatives::initiative_once, m)?)?;
    m.add_function(wrap_pyfunction!(heartbeat::sources::mail, m)?)?;
    m.add_function(wrap_pyfunction!(heartbeat::sources::calendar, m)?)?;
    m.add_function(wrap_pyfunction!(sensory::private_orientation_context, m)?)?;
    m.add_function(wrap_pyfunction!(sensory::routine_decision, m)?)?;
    m.add_function(wrap_pyfunction!(sensory::fit_private_recall, m)?)?;
    m.add_function(wrap_pyfunction!(heartbeat::execute_trigger, m)?)?;
    m.add_function(wrap_pyfunction!(heartbeat::heartbeat_tick, m)?)?;
    m.add_function(wrap_pyfunction!(heartbeat::ingest_event, m)?)?;
    m.add_function(wrap_pyfunction!(cron::cron_parse, m)?)?;
    m.add_function(wrap_pyfunction!(cron::cron_next, m)?)?;
    m.add_function(wrap_pyfunction!(expression_once, m)?)?;
    m.add_function(wrap_pyfunction!(sensory_once, m)?)?;
    m.add_function(wrap_pyfunction!(revalidate_once, m)?)?;
    Ok(())
}

#[pyfunction]
fn expression_once(py: Python<'_>, worker: &Obj<'_>, now: &Obj<'_>) -> PyResult<&'static str> {
    let store = worker.getattr("_store")?;
    let time = kw!(py,"now"=>now);
    let claim = store.call_method("claim_next_expression", (), Some(&time))?;
    if claim.is_none() {
        return Ok("idle");
    }
    let before = worker.getattr("_before_send")?;
    if !before.is_none() {
        if let Err(e) = before.call1((&claim,)) {
            if !e.is_instance_of::<PyException>(py) {
                return Err(e);
            }
            let handler = match store.getattr_opt("fail_before_expression_send")? {
                Some(f) if f.is_callable() => f,
                _ => store.getattr("fail_expression")?,
            };
            handler.call((&claim, e.value(py)), Some(&time))?;
            return Ok("failed");
        }
    }
    let sent = (|| -> PyResult<()> {
        let id = worker
            .getattr("_delivery")?
            .call_method1("deliver", (&claim,))?;
        let receipt =
            kw!(py,"channel"=>worker.getattr("_channel")?,"provider_message_id"=>id,"now"=>now);
        store.call_method("acknowledge_expression", (&claim,), Some(&receipt))?;
        Ok(())
    })();
    match sent {
        Ok(()) => Ok("delivered"),
        Err(e) if e.is_instance_of::<PyException>(py) => {
            store.call_method("fail_expression", (&claim, e.value(py)), Some(&time))?;
            Ok("failed")
        }
        Err(e) => Err(e),
    }
}

fn blocker<'py>(w: &Obj<'py>) -> PyResult<Obj<'py>> {
    let f = w.getattr("_admission_blocker")?;
    if f.is_none() {
        Ok(f)
    } else {
        f.call0()
    }
}

#[pyfunction]
fn sensory_once<'py>(py: Python<'py>, w: &Obj<'py>, now: &Obj<'py>) -> PyResult<Obj<'py>> {
    // Record first use in the service journal, without task or household data.
    static ENTERED: std::sync::Once = std::sync::Once::new();
    ENTERED.call_once(|| {
        if std::env::var_os("JOURNAL_STREAM").is_some() {
            use std::io::Write;
            let _ = writeln!(std::io::stderr(), "Eva Rust active: sensory checks");
        }
    });
    let now = w.call_method1("_current_time", (now,))?;
    if !w.getattr("_context_review_authorizer")?.is_none()
        && !w.call_method0("_model_access_ready")?.is_truthy()?
    {
        return Ok("waiting_for_model_access".into_pyobject(py)?.into_any());
    }
    let gate = blocker(w)?;
    let revalidate = gate.is_none() && !w.getattr("_revalidator")?.is_none();
    let time = kw!(py,"now"=>&now);
    if revalidate && w.getattr("_prefer_revalidation")?.is_truthy()? {
        w.setattr("_prefer_revalidation", false)?;
        let result = w.call_method("_revalidate_once", (), Some(&time))?;
        if !result.eq("idle")? {
            return Ok(result);
        }
    }
    let query = kw!(py,"now"=>&now,"include_waiting"=>gate.is_none());
    let claim = w
        .getattr("_store")?
        .call_method("claim_next", (), Some(&query))?;
    if claim.is_none() {
        if gate.is_none() && !w.getattr("_revalidator")?.is_none() {
            return w.call_method("_revalidate_once", (), Some(&time));
        }
        return Ok("idle".into_pyobject(py)?.into_any());
    }
    w.setattr("_prefer_revalidation", true)?;
    time.set_item("blocker", gate)?;
    w.call_method("_decide_claim", (claim,), Some(&time))
}

#[pyfunction]
fn revalidate_once<'py>(py: Python<'py>, w: &Obj<'py>, now: &Obj<'py>) -> PyResult<Obj<'py>> {
    let store = w.getattr("_store")?;
    let time = kw!(py,"now"=>now);
    let claim = store.call_method("claim_next_revalidation", (), Some(&time))?;
    if claim.is_none() {
        return Ok("idle".into_pyobject(py)?.into_any());
    }
    let env = py.import("eva.application.free_will")?;
    let mut stamp = now.clone();
    let checked = (|| -> PyResult<Option<Obj<'py>>> {
        let observation = claim.getattr("event")?;
        let bounded = env.call_method1("_bounded_routine_decision", (&observation,))?;
        if !bounded.is_none() {
            store.call_method("complete", (&claim, &bounded), Some(&time))?;
            return Ok(Some(bounded.getattr("disposition")?));
        }
        if let Some(check) = store
            .getattr_opt("stale_historical_observation")?
            .filter(|v| v.is_callable())
        {
            if check.call((&claim,), Some(&time))?.is_truthy()? {
                let silence=env.call_method1("FreeWillDecision",("silence","Verouderde of herhaald teruggeplaatste sensorhistorie vraagt geen nieuwe modelbeoordeling.",0,"eva:stale-sensory-history"))?;
                store.call_method("complete", (&claim, silence), Some(&time))?;
                return Ok(Some("silence".into_pyobject(py)?.into_any()));
            }
        }
        let validator = w.getattr("_revalidator")?;
        if validator.is_none() {
            return Err(pyo3::exceptions::PyAssertionError::new_err(()));
        }
        let observed = validator.call_method("revalidate", (observation,), Some(&time))?;
        stamp = w.call_method1("_current_time", (&stamp,))?;
        time.set_item("now", &stamp)?;
        store.call_method("complete_revalidation", (&claim, observed), Some(&time))?;
        Ok(None)
    })();
    match checked {
        Ok(Some(done)) => return Ok(done),
        Ok(None) => (),
        Err(e) if e.is_instance_of::<PyException>(py) => {
            if e.value(py)
                .is_instance(&env.getattr("SensoryObservationCurrentlyUnavailable")?)?
            {
                let silence=env.call_method1("FreeWillDecision",("silence","De historische waarneming is verouderd en het apparaat rapporteert nu geen actuele toestand.",0,"eva:revalidation-state-unavailable"))?;
                time.set_item("now", w.call_method1("_current_time", (&stamp,))?)?;
                store.call_method("complete", (&claim, silence), Some(&time))?;
                return Ok("silence".into_pyobject(py)?.into_any());
            }
            time.set_item("now", w.call_method1("_current_time", (&stamp,))?)?;
            store.call_method("fail", (&claim, e.value(py)), Some(&time))?;
            return Ok("failed".into_pyobject(py)?.into_any());
        }
        Err(e) => return Err(e),
    }
    time.set_item("now", w.call_method1("_current_time", (&stamp,))?)?;
    let renewed = store.call_method("claim_revalidated", (&claim,), Some(&time))?;
    if renewed.is_none() {
        return Ok("revalidated".into_pyobject(py)?.into_any());
    }
    time.set_item("blocker", blocker(w)?)?;
    w.call_method("_decide_claim", (renewed,), Some(&time))
}

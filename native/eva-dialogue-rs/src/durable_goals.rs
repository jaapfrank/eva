//! Durable goals: project the same immutable ledger for state reads and writes.
//! The caller owns the scoped SQL transaction and checks the exact revision.
use super::{
    chain_checks::digest,
    conversation_rules::{attrs, get, Dict},
    Obj,
};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyString, PyTuple};
use std::collections::HashMap;
mod changes;
mod contracts;
use changes::*;
use contracts::*;

pub(super) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(goal_state, module)?)?;
    module.add_function(wrap_pyfunction!(goal_change, module)?)?;
    module.add_function(wrap_pyfunction!(goal_claim, module)?)?;
    module.add_function(wrap_pyfunction!(goal_binding, module)?)?;
    module.add_function(wrap_pyfunction!(goal_waiting, module)?)?;
    module.add_function(wrap_pyfunction!(goal_observation, module)?)?;
    module.add_function(wrap_pyfunction!(goal_key, module)?)?;
    module.add_function(wrap_pyfunction!(goal_validate, module)?)?;
    module.add_function(wrap_pyfunction!(goal_encode, module)?)?;
    module.add_function(wrap_pyfunction!(goal_decode, module)?)
}
const APP: &str = "eva.application.durable_goals";
fn failure(py: Python<'_>, msg: &str) -> PyResult<PyErr> {
    Ok(PyErr::from_value(py.import(APP)?.call_method1("DurableGoalError", (msg,))?))
}
fn fail<T>(py: Python<'_>, msg: &str) -> PyResult<T> {
    Err(failure(py, msg)?)
}
fn need(py: Python<'_>, ok: bool, msg: &str) -> PyResult<()> {
    if ok {
        Ok(())
    } else {
        fail(py, msg)
    }
}
fn parse<'p>(name: &str, raw: &Obj<'p>) -> PyResult<Obj<'p>> {
    raw.py().import(APP)?.getattr(name)?.call_method1("from_payload", (raw,))
}
fn data<'p>(event: &Obj<'p>) -> PyResult<Obj<'p>> {
    let value = get(&event.getattr("payload")?, "data")?;
    need(event.py(), value.is_instance_of::<PyDict>(), "durable goal event data is malformed")?;
    Ok(value)
}
struct History<'p> {
    latest: HashMap<String, Obj<'p>>,
    terminal: Option<Obj<'p>>,
    delivery: Option<Obj<'p>>,
    reservations: usize,
}
impl<'p> History<'p> {
    fn new(events: &Obj<'p>) -> PyResult<Self> {
        let mut history = Self { latest: HashMap::new(), terminal: None, delivery: None, reservations: 0 };
        for event in events.try_iter()?.skip(1) {
            let event = event?;
            let ty = event.getattr("event_type")?.extract::<String>()?;
            match ty.as_str() {
                "GOAL_CANCELLED" | "GOAL_NEEDS_HELP" | "GOAL_COMPLETED" | "GOAL_DELIVERY_FAILED" => {
                    if history.terminal.is_none() {
                        history.terminal = Some(event.clone());
                    }
                    if matches!(ty.as_str(), "GOAL_COMPLETED" | "GOAL_DELIVERY_FAILED") {
                        history.delivery = Some(event.clone());
                    }
                }
                "GOAL_EFFECT_DISPATCH_RESERVED" => history.reservations += 1,
                _ => (),
            }
            history.latest.insert(ty, event);
        }
        Ok(history)
    }
    fn payload(&self, name: &str) -> PyResult<Option<Obj<'p>>> {
        self.latest.get(name).map(data).transpose()
    }
    fn read(&self, event: &str, ty: &str, key: &str) -> PyResult<Option<Obj<'p>>> {
        self.payload(event)?.map(|d| parse(ty, &get(&d, key)?)).transpose()
    }
    fn artifact(&self, follow: bool) -> PyResult<Option<Obj<'p>>> {
        self.read(
            if follow { "GOAL_FOLLOWUP_COMPLETED" } else { "GOAL_EFFECT_COMPLETED" },
            "GoalArtifact",
            "artifact",
        )
    }
    fn evidence(&self) -> PyResult<Option<Obj<'p>>> {
        self.read("GOAL_EVIDENCE_READ", "GoalEvidence", "evidence")
    }
    fn instruction(&self, goal: &Obj<'p>, msg: &str) -> PyResult<Obj<'p>> {
        let Some(pivot) = self.payload("GOAL_PLAN_PIVOTED")? else {
            return goal.getattr("primary_instruction");
        };
        let selected = get(&pivot, "selected_instruction")?;
        need(
            goal.py(),
            selected.is_instance_of::<PyString>() && selected.eq(goal.getattr("pivot_instruction")?)?,
            msg,
        )?;
        Ok(selected)
    }
}
fn reason<'p>(row: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    let value = get(&data(row)?, "reason")?;
    Ok(value.is_instance_of::<PyString>().then_some(value))
}
fn admitted<'p>(events: &Obj<'p>, msg: &str) -> PyResult<Obj<'p>> {
    need(
        events.py(),
        events.is_truthy()? && events.get_item(0)?.getattr("event_type")?.eq("GOAL_ADMITTED")?,
        msg,
    )?;
    parse("DurableGoalSpec", &data(&events.get_item(0)?)?)
}
fn project<'p>(spec: &Obj<'p>, history: &History<'p>) -> PyResult<Obj<'p>> {
    let py = spec.py();
    let (mut sent, mut sent_reason, mut cancellation) = (None, None, None);
    let status = if let Some(row) = history.latest.get("GOAL_CANCELLED") {
        cancellation = reason(row)?;
        "cancelled"
    } else if history.latest.contains_key("GOAL_NEEDS_HELP") {
        "needs_help"
    } else if let Some(row) = &history.delivery {
        let outcome = get(&data(row)?, "status")?;
        need(py, outcome.eq("accepted")? || outcome.eq("rejected")?, "durable goal delivery result is malformed")?;
        sent = Some(outcome);
        sent_reason = reason(row)?;
        if row.getattr("event_type")?.eq("GOAL_COMPLETED")? {
            "completed"
        } else {
            "delivery_failed"
        }
    } else {
        "waiting"
    };
    let selected = history.instruction(spec, "durable goal pivot is malformed")?;
    let evidence = history.evidence()?;
    let first = history.artifact(false)?;
    let result =
        if spec.getattr("followup_instruction")?.is_none() { first.clone() } else { history.artifact(true)? };
    py.import(APP)?.call_method1(
        "DurableGoalState",
        (spec, status, evidence, selected, result, sent, sent_reason, cancellation, first, history.reservations),
    )
}
#[pyfunction]
fn goal_state<'p>(events: &Bound<'p, PyTuple>) -> PyResult<Option<Obj<'p>>> {
    if events.is_empty() {
        return Ok(None);
    }
    let spec = admitted(events, "durable goal admission is missing")?;
    project(&spec, &History::new(events)?).map(Some)
}
#[pyfunction]
fn goal_waiting<'p>(store: &Obj<'p>, page: &Obj<'p>, histories: &Obj<'p>) -> PyResult<Vec<Obj<'p>>> {
    let py = page.py();
    let mut goals = Vec::new();
    for row in page.try_iter()? {
        let thread = row?.getattr("thread_id")?;
        let events = histories.get_item(&thread)?;
        let spec = admitted(&events, "waiting goal admission is malformed")?;
        let state = project(&spec, &History::new(&events)?)?;
        let key = store.call_method1("_thread_id", (spec.getattr("goal_id")?, spec.getattr("owner_id")?))?;
        need(py, key.eq(thread)?, "waiting goal projection differs")?;
        if state.getattr("status")?.eq("waiting")? {
            goals.push(spec);
        }
    }
    Ok(goals)
}
#[pyfunction]
fn goal_claim<'p>(store: &Obj<'p>, thread: &Obj<'p>, events: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = events.py();
    need(
        py,
        events.len()? == 1 && events.get_item(0)?.getattr("event_type")?.eq("DOCUMENT_SLOT_CLAIMED")?,
        "document slot journal differs",
    )?;
    let event = events.get_item(0)?;
    let claim = data(&event)?;
    let expected = store.call_method1("_slot_thread", (get(&claim, "slot_id")?,))?;
    need(
        py,
        expected.eq(thread)? && event.getattr("operation_id")?.eq(get(&claim, "task_id")?)?,
        "document claim identity differs",
    )?;
    claim.cast::<PyDict>()?.copy()
}
fn matches_wake(wake: &Obj<'_>, proof: &Obj<'_>) -> PyResult<bool> {
    proof.getattr("values")?.call_method1("get", (wake.getattr("field")?,))?.eq(wake.getattr("expected_value")?)
}
#[pyfunction]
fn goal_observation<'p>(
    goal: &Obj<'p>,
    previous: &Obj<'p>,
    evidence: &Obj<'p>,
) -> PyResult<(bool, bool, Option<Obj<'p>>, Option<String>)> {
    let wake = goal.getattr("wake")?;
    if evidence.is_none() {
        return Ok((false, false, None, None));
    }
    need(
        goal.py(),
        evidence.getattr("provider")?.eq(wake.getattr("provider")?)?
            && evidence.getattr("resource")?.eq(wake.getattr("resource")?)?,
        "goal evidence crossed its wake scope",
    )?;
    let changed = previous.is_none()
        || previous.getattr("provider_revision")?.ne(evidence.getattr("provider_revision")?)?
        || previous.getattr("values")?.ne(evidence.getattr("values")?)?;
    if !matches_wake(&wake, evidence)? {
        let blocker = if evidence.getattr("observed_at")?.ge(wake.getattr("deadline")?)? {
            Some(format!(
                "{}:{} did not reach {}={}",
                wake.getattr("provider")?,
                wake.getattr("resource")?,
                wake.getattr("field")?,
                wake.getattr("expected_value")?
            ))
        } else {
            None
        };
        return Ok((changed, false, None, blocker));
    }
    let alternate = goal.getattr("pivot_instruction")?;
    let pivot = !alternate.is_none()
        && evidence
            .getattr("values")?
            .call_method1("get", (goal.getattr("suitability_field")?.str()?,))?
            .eq(goal.getattr("unsuitable_value")?)?;
    Ok((changed, pivot, Some(if pivot { alternate } else { goal.getattr("primary_instruction")? }), None))
}

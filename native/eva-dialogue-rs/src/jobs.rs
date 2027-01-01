//! Metadata never contains result content. Independent jobs retain one deterministic
//! slot per request item and only the existing action adapter can admit a new job.
use super::{Obj, CANCEL, CONVERSATION};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyList, PySlice, PyString, PyTuple};
use std::collections::HashSet;

const API: &str = "eva.application.independent_work";
const START: &str = "start_digital_work";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(work_context_metadata, m)?)?;
    m.add_function(wrap_pyfunction!(group_slot, m)?)?;
    m.add_function(wrap_pyfunction!(admitted, m)?)?;
    m.add_function(wrap_pyfunction!(continue_group, m)?)
}

#[pyfunction]
pub(crate) fn work_context_metadata<'p>(py: Python<'p>, rows: &Obj<'p>, now: &Obj<'p>, cutoff: &Obj<'p>) -> PyResult<Bound<'p, PyDict>> {
    let jobs = PyList::empty(py);
    for row in rows.get_item(PySlice::new(py, 0, 20, 1))?.try_iter()? {
        let row = row?;
        let spec = row.getattr("spec")?;
        let state = row.getattr("state")?;
        let updated = row.getattr("updated_at")?;
        let result = row.getattr("result")?;
        let job = PyDict::new(py);
        job.set_item("work_id", spec.getattr("work_id")?)?;
        job.set_item("title", row.getattr("title")?)?;
        job.set_item("state", &state)?;
        job.set_item("stop_requested", !row.getattr("stop_requested_at")?.is_none())?;
        job.set_item("recent_outcome", !state.eq("admitted")? && !state.eq("call_started")?
                     && updated.ge(cutoff)? && updated.le(now)?)?;
        job.set_item("result_available", !result.is_none() && (state.eq("succeeded")? || state.eq("verified")?))?;
        job.set_item("created_at", spec.getattr("created_at")?)?;
        job.set_item("completed_at", if result.is_none() {result} else {result.getattr("completed_at")?})?;
        job.set_item("updated_at", updated.call_method0("isoformat")?)?;
        jobs.append(job)?;
    }
    let out = PyDict::new(py);
    out.set_item("jobs", jobs)?;
    out.set_item("truncated", rows.len()? > 20)?;
    Ok(out)
}

fn get<'p>(o: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    o.call_method1("get", (key,))
}

// Parse once per replay. The source-bound grant remains revalidated by each new admission.
struct Group<'p> {
    count: usize,
    task: Obj<'p>,
    digest: Obj<'p>,
}

impl<'p> Group<'p> {
    fn new(turn: &Obj<'p>) -> PyResult<Self> {
        let py = turn.py();
        let api = py.import(API)?;
        let items = api.call_method1("independent_items", (turn,))?;
        Ok(Self {
            count: items.len()?,
            task: api.call_method1("group_request", (&items,))?,
            digest: py.import("eva.contracts.canonical_json")?.call_method1("canonical_sha256", (items.cast::<PyTuple>()?.to_list(),))?,
        })
    }

    fn slot(&self, call: &Obj<'p>, index: usize) -> PyResult<Option<Bound<'p, PyDict>>> {
        if index >= self.count || !call.getattr("name")?.eq(START)? { return Ok(None); }
        let args = call.getattr("arguments")?;
        if !args.call_method1("get", ("acceptance_message", false))?.is_none()
            || !get(&args, "prior_work_id")?.is_none() || !get(&args, "task")?.eq(&self.task)? {
            return Ok(None);
        }
        let slot = PyDict::new(call.py());
        slot.set_item("index", index)?;
        slot.set_item("count", self.count)?;
        slot.set_item("digest", &self.digest)?;
        Ok(Some(slot))
    }
}

#[pyfunction]
pub(crate) fn group_slot<'p>(turn: &Obj<'p>, call: &Obj<'p>, index: isize) -> PyResult<Option<Bound<'p, PyDict>>> {
    if index < 0 {return Ok(None);}
    Group::new(turn)?.slot(call, index as usize)
}

fn admission(receipt: &Obj<'_>) -> PyResult<Option<String>> {
    let out = receipt.getattr("output")?;
    let result = get(&out, "operation_result")?;
    if !result.is_instance_of::<PyDict>() || !get(&out, "status")?.eq("verified")?
        || get(&result, "status")?.is_truthy()? {return Ok(None);}
    let job = get(&result, "work")?;
    if !job.is_instance_of::<PyDict>() {return Ok(None);}
    let id = get(&job, "work_id")?;
    let stop = get(&job, "stop_requested")?;
    if !id.is_instance_of::<PyString>() || !id.is_truthy()? || !stop.is_exact_instance_of::<PyBool>()
        || stop.is_truthy()? || !matches!(get(&job, "state")?.extract::<&str>().ok(),
            Some("admitted" | "call_started" | "succeeded" | "verified")) { return Ok(None); }
    Ok(Some(id.extract()?))
}

#[pyfunction]
pub(crate) fn admitted(receipt: &Obj<'_>) -> PyResult<bool> {
    Ok(admission(receipt)?.is_some())
}

#[pyfunction]
pub(super) fn continue_group<'p>(turn: &Obj<'p>, receipts: &Bound<'p, PyList>, actions: &Obj<'p>, checkpoint: &Obj<'p>) -> PyResult<String> {
    let py = turn.py();
    let api = py.import(CONVERSATION)?;
    let conflict = |reason: &str| -> PyResult<String> {
        Err(PyErr::from_value(api.call_method1("ConversationConflict", (reason,))?))
    };
    let check = || -> PyResult<()> {
        checkpoint.call0()?;
        py.import(CANCEL)?.call_method0("check_cancellation")?;
        Ok(())
    };
    let group = Group::new(turn)?;
    let count = group.count;
    if receipts.is_empty() || receipts.len() > count {return conflict("independent admission context changed");}
    let mut ids = HashSet::new();
    for index in 0..count {
        if index == receipts.len() {
            check()?;
            if !actions.call_method1("continuation_action_names", (turn,))?.contains(START)? { break; }
            let seed = PyList::empty(py);
            seed.append(receipts.get_item(0)?.getattr("call")?.getattr("call_id")?)?;
            seed.append(index)?;
            let digest: String = py.import("eva.contracts.canonical_json")?.call_method1("canonical_sha256", (seed,))?.extract()?;
            let args = PyDict::new(py);
            args.set_item("task", &group.task)?;
            args.set_item("acceptance_message", py.None())?;
            args.set_item("prior_work_id", py.None())?;
            let call = api.call_method1("ConversationActionCall", (format!("independent_{digest:.32}"), START, args))?;
            let kw = PyDict::new(py);
            kw.set_item("step_index", index)?;
            let receipt = actions.call_method("execute_step", (turn, &call), Some(&kw))?;
            if !receipt.getattr("call")?.eq(&call)? {return conflict("independent admission changed its slot");}
            receipts.append(receipt)?;
        }
        let receipt = receipts.get_item(index)?;
        let expected = group.slot(&receipt.getattr("call")?, index)?;
        let stored = get(&receipt.getattr("output")?, "independent_slot")?;
        if expected.is_none() || !stored.eq(expected)? {
            return conflict("independent admission does not match the request");
        }
        let Some(id) = admission(&receipt)? else {
            // Only the final recorded slot may be an unconfirmed admission.
            if index + 1 < receipts.len() {
                return conflict("independent admission follows an unconfirmed slot");
            }
            break;
        };
        if !ids.insert(id) {return conflict("duplicate independent work identity");}
    }
    check()?;
    Ok(if ids.len() == count {
        format!("Ik heb alle {count} opdrachten apart ingepland. Je kunt me intussen gewoon iets vragen.")
    } else {
        format!("Ik heb {} van de {count} opdrachten kunnen bevestigen. De overige opdrachten heb ik niet opnieuw gestart.", ids.len())
    })
}

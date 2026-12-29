//! Traverse only owner-scoped links. Reads and stop writes stay on the original adapters.
use super::Obj;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyTuple};
use std::collections::HashSet;

const DEPTH: usize = 16;
const LIMIT: usize = 64;

fn identifier(row: &Obj<'_>) -> PyResult<String> {
    row.getattr("spec")?.getattr("work_id")?.extract()
}

#[pyfunction(signature=(work_id, *, load, children, render, missing))]
pub(super) fn related_work<'p>(py: Python<'p>, work_id: &str, load: &Obj<'p>, children: &Obj<'p>,
                              render: &Obj<'p>, missing: &Obj<'p>) -> PyResult<Bound<'p, PyDict>> {
    let mut current = load.call1((work_id,))?;
    let mut ancestry = HashSet::from([identifier(&current)?]);
    let mut limited = false;
    for depth in 1..=DEPTH {
        let parent: String = current.getattr("spec")?.getattr("parent_task_id")?.extract()?;
        if !parent.starts_with("work:") { break; }
        if ancestry.contains(&parent) { limited = true; break; }
        current = match load.call1((parent,)) {
            Ok(row) => row,
            Err(e) if e.is_instance(py, missing) => { limited = true; break; }
            Err(e) => return Err(e),
        };
        ancestry.insert(identifier(&current)?);
        limited = depth == DEPTH;
    }
    let root = identifier(&current)?;
    let mut seen = HashSet::from([root.clone()]);
    let mut found = vec![current];
    let mut frontier = vec![root.clone()];
    for depth in 1..=DEPTH {
        let rows = children.call1((PyTuple::new(py, frontier.drain(..))?,))?;
        for row in rows.try_iter()? {
            let row = row?;
            let id = identifier(&row)?;
            if !seen.insert(id.clone()) { continue; }
            if found.len() == LIMIT {
                seen.remove(&id);
                limited = true;
                break;
            }
            frontier.push(id);
            found.push(row);
        }
        if frontier.is_empty() { break; }
        limited |= depth == DEPTH;
    }
    // A broad tree may clip the very task the owner selected.
    if !seen.contains(work_id) {
        limited = true;
        found.truncate(LIMIT - 1);
        found.push(load.call1((work_id,))?);
    }
    let ordered = PyList::empty(py);
    let mut parents = HashSet::new();
    for row in found {
        let spec = row.getattr("spec")?;
        parents.insert(spec.getattr("parent_task_id")?.extract::<String>()?);
        ordered.append((spec.getattr("created_at")?, spec.getattr("work_id")?, row))?;
    }
    ordered.sort()?;
    let jobs = PyList::empty(py);
    let counts = PyDict::new(py);
    let mut leaves = Vec::new();
    for item in ordered.iter() {
        let id: String = item.get_item(1)?.extract()?;
        let row = item.get_item(2)?;
        jobs.append(render.call1((&row,))?)?;
        let state: String = row.getattr("state")?.extract()?;
        let n: usize = counts.call_method1("get", (&state, 0))?.extract()?;
        counts.set_item(&state, n + 1)?;
        if !parents.contains(&id) && !matches!(state.as_str(), "succeeded" | "verified" | "stopped") {
            leaves.push(id);
        }
    }
    let result = PyDict::new(py);
    result.set_item("root_work_id", root)?;
    result.set_item("selected_work_id", work_id)?;
    result.set_item("jobs", jobs)?;
    result.set_item("truncated", limited)?;
    result.set_item("counts", counts)?;
    result.set_item("open_leaf_work_ids", leaves)?;
    result.set_item("scope", "stored_parent_links")?;
    result.set_item("guidance", concat!(
        "Dit overzicht telt opgeslagen gekoppelde taken, geen productvoltooiing. ",
        "Planning is alleen inbegrepen als die afzonderlijk in dit antwoord staat. ",
        "Bij truncated ontbreken mogelijk voorgangers of vervolgstappen."))?;
    Ok(result)
}

fn active(job: &Obj<'_>) -> PyResult<bool> {
    Ok(matches!(job.get_item("state")?.extract::<String>()?.as_str(), "admitted" | "call_started"))
}

fn get<'p>(row: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    row.call_method1("get", (key,))
}

#[pyfunction(signature=(work_id, *, inspect, stop, cancel_schedule=None))]
pub(super) fn stop_related_work<'p>(py: Python<'p>, work_id: &str, inspect: &Obj<'p>,
                                    stop: &Obj<'p>, cancel_schedule: Option<&Obj<'p>>) -> PyResult<Obj<'p>> {
    let before = inspect.call1((work_id,))?;
    if !get(&before, "jobs")?.is_truthy()? { return Ok(before); }
    let cancelled = PyList::empty(py);
    let current = if let Some(cancel) = cancel_schedule {
        let planning = before.call_method1("get", ("planning", PyDict::new(py)))?;
        for entry in planning.call_method1("get", ("schedules", PyTuple::empty(py)))?.try_iter()? {
            cancelled.append(cancel.call1((entry?.get_item("schedule_id")?,))?)?;
        }
        // A scheduled task could have started immediately before cancellation.
        inspect.call1((work_id,))?
    } else { before.clone() };
    let requested = PyList::empty(py);
    for job in current.call_method1("get", ("jobs", PyTuple::empty(py)))?.try_iter()? {
        let job = job?;
        if active(&job)? {
            let id = job.get_item("work_id")?;
            stop.call1((&id,))?;
            requested.append(id)?;
        }
    }
    let after = inspect.call1((work_id,))?;
    let mut partial = false;
    for view in [&before, &current, &after] {
        partial |= get(view, "truncated")?.is_truthy()?;
    }
    for job in after.call_method1("get", ("jobs", PyTuple::empty(py)))?.try_iter()? {
        let job = job?;
        if active(&job)? && !get(&job, "stop_requested")?.is_truthy()? {
            partial = true;
            break;
        }
    }
    for item in cancelled.iter() {
        let status = get(&item, "status")?;
        if !status.eq("chain_stop_recorded")? && !status.eq("stop_pending")? {
            partial = true;
            break;
        }
    }
    let result = after.call_method0("copy")?;
    result.set_item("status", if partial { "partial_stop" } else { "stop_recorded" })?;
    result.set_item("requested_work_ids", requested)?;
    result.set_item("schedule_stops", cancelled)?;
    result.set_item("in_flight_effects_may_complete", true)?;
    result.set_item("guidance", concat!(
        "Stopverzoeken voor het gevonden samenhangende werk zijn verwerkt. ",
        "Al begonnen acties kunnen nog afronden; resultaten blijven bewaard. ",
        "Bij partial_stop is niet al het gekoppelde werk bevestigd gestopt. ",
        "Dit blokkeert geen nieuwe opdracht die de eigenaar later zelf geeft."))?;
    Ok(result)
}

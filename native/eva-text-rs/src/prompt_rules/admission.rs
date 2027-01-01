//! Validate and size only the schemas actually submitted. Exact canonical
//! equality against their current registered versions implies the catalog's
//! byte bound without serializing every unused descriptor on every attempt.
use super::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(prompt_schemas, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_catalog_valid, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_usage, m)?)
}
fn search(py: Python<'_>) -> PyResult<Bound<'_, PyDict>> {
    let tool = PyDict::new(py);
    tool.set_item("execution", "server")?;
    tool.set_item("type", "tool_search")?;
    Ok(tool)
}
fn schema<'p>(tool: &Obj<'p>, direct: &Obj<'_>) -> PyResult<(Obj<'p>, bool)> {
    let deferred = !direct.contains(tool.get_item("name")?)?;
    let entry = tool.call_method0("copy")?;
    entry.set_item("defer_loading", deferred)?;
    Ok((entry, deferred))
}
#[pyfunction]
fn prompt_schemas<'p>(tools: &Obj<'p>, direct: &Obj<'p>) -> PyResult<Bound<'p, PyList>> {
    let rows = PyList::empty(tools.py());
    let mut needs_search = false;
    for item in tools.try_iter()? {
        let (entry, deferred) = schema(&item?, direct)?;
        needs_search |= deferred;
        rows.append(entry)?;
    }
    if needs_search {
        rows.insert(0, search(tools.py())?)?;
    }
    Ok(rows)
}

#[pyfunction]
fn prompt_catalog_valid<'p>(tools: &Obj<'p>, registered: &Obj<'p>, voice: &Obj<'p>) -> PyResult<bool> {
    let Ok(items) = tools.cast::<PyList>() else {
        return Ok(true);
    };
    let py = tools.py();
    let has_search = if items.is_empty() { false } else { items.get_item(0)?.eq(search(py)?)? };
    let mut deferred = false;
    for item in items.iter() {
        if item.is_instance_of::<PyDict>() && item.contains("defer_loading")? {
            deferred = true;
            break;
        }
    }
    // A speech-only catalog can have no deferred tools. Its descriptors still
    // have to match the currently authorized voice schema exactly.
    if !has_search && !deferred && (voice.is_none() || items.is_empty()) {
        return Ok(true);
    }
    let host = py.import(HOST)?;
    let voices = py.import("eva.application.voice_context")?;
    let mut offered = HashSet::new();
    let mut spoken = false;
    let mut preamble = false;
    for item in items.iter().skip(usize::from(has_search)) {
        if !item.is_instance_of::<PyDict>() {
            return Ok(false);
        }
        let Ok(name) = get(&item, "name")?.extract::<String>() else {
            return Ok(false);
        };
        if !voice.is_none() {
            spoken |= voices.getattr("SPEAK_DESCRIPTOR")?.getattr("name")?.eq(name.as_str())?;
            let params = get(&item, "parameters")?;
            if params.is_instance_of::<PyDict>() {
                let props = get(&params, "properties")?;
                preamble |=
                    props.is_instance_of::<PyDict>() && props.contains(host.getattr("_SPOKEN_PREAMBLE")?)?;
            }
        }
        if !offered.insert(name) {
            return Ok(false);
        }
    }
    let expected = PyDict::new(py);
    let memory = host.getattr("_MEMORY_SEARCH_TOOL")?;
    expected.set_item(memory.get_item("name")?, memory)?;
    for group in [host.getattr("_ACTION_TOOLS")?, host.getattr("_GOAL_TOOLS")?, registered.clone()] {
        expected.call_method1("update", (group,))?;
    }
    if !voice.is_none() {
        for key in ["STOP_DESCRIPTOR", "SPEAK_DESCRIPTOR", "VERIFY_DESCRIPTOR"] {
            if key == "VERIFY_DESCRIPTOR" && voice.getattr("request_identity")?.is_none() {
                continue;
            }
            let descriptor = voices.getattr(key)?;
            expected.set_item(
                descriptor.getattr("name")?,
                host.call_method1("_descriptor_tool", (descriptor,))?,
            )?;
        }
    }
    let direct = host.call_method0("presentation_rules")?.get_item(1)?;
    let canonical = host.getattr("canonical_json_bytes")?;
    let mut needs_search = false;
    let authorized = PyList::empty(py);
    if has_search {
        authorized.append(search(py)?)?;
    }
    for item in items.iter().skip(usize::from(has_search)) {
        let Some(mut tool) = expected.get_item(item.get_item("name")?)? else {
            return Ok(false);
        };
        if spoken && preamble {
            tool = host.call_method1("_voice_preamble_tool", (tool,))?;
        }
        let (projected, hidden) = schema(&tool, &direct)?;
        if !item.eq(&projected)? {
            return Ok(false);
        }
        needs_search |= hidden;
        authorized.append(projected)?;
    }
    Ok(has_search == needs_search && canonical.call1((items,))?.eq(canonical.call1((authorized,))?)?)
}

#[pyfunction]
fn prompt_usage(
    usage: &Obj<'_>,
    budget: &Obj<'_>,
    maximum: &Obj<'_>,
    research: bool,
    limit: &Obj<'_>,
) -> PyResult<Option<(&'static str, usize)>> {
    if budget.is_none() {
        return Ok(None);
    }
    let measured = usage.getattr("measurement")?;
    let attempts = usage.getattr("model_attempts")?;
    let input = usage.getattr("input_tokens")?;
    let output = usage.getattr("output_tokens")?;
    if !(measured.eq("measured")? || measured.eq("partial")?)
        || attempts.is_none()
        || attempts.gt(maximum)?
        || input.is_none()
        || output.is_none()
    {
        return Ok(Some(("unmeasured", 0)));
    }
    // Provider-managed retrieval can add input after local admission.
    if !research && input.gt(budget.getattr("max_input_tokens")?)? {
        return Ok(Some(("input", budget.getattr("max_input_tokens")?.extract()?)));
    }
    let bound = if limit.is_none() { budget.getattr("max_output_tokens")? } else { limit.clone() };
    Ok(if output.gt(&bound)? { Some(("output", bound.extract()?)) } else { None })
}

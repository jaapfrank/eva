//! The installed tool definitions are static data, never an authorization.
//! Each derived private or voice schema is isolated from the shared catalog.
use super::*;
use pyo3::types::PyTuple;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(prompt_registry, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_private_tool, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_preamble, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_action_set, m)?)
}
#[pyfunction]
fn prompt_registry(py: Python<'_>) -> PyResult<Obj<'_>> {
    py.import("json")?.call_method1("loads", (include_str!("tools.json"),))
}
fn overlay(base: &Obj<'_>, fields: &Obj<'_>) -> PyResult<()> {
    for (name, value) in fields.cast::<PyDict>()?.iter() {
        if value.is_instance_of::<PyDict>() && base.contains(&name)? {
            overlay(&base.get_item(name)?, &value)?;
        } else {
            base.set_item(name, value)?;
        }
    }
    Ok(())
}
#[pyfunction]
fn prompt_private_tool<'p>(registry: &Obj<'p>) -> PyResult<Obj<'p>> {
    let copy = registry.py().import("copy")?.getattr("deepcopy")?;
    let tool = copy.call1((registry.get_item("_FREE_WILL_TOOL")?,))?;
    overlay(&tool, &copy.call1((registry.get_item("private_overlay")?,))?)?;
    Ok(tool)
}
#[pyfunction]
fn prompt_preamble<'p>(tool: &Obj<'p>, registry: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = tool.py();
    let voice = py.import("eva.application.voice_context")?;
    let name = tool.get_item("name")?;
    if name.eq(voice.getattr("SPEAK_AND_CONTINUE")?)?
        || name.eq(voice.getattr("STOP_VOICE_WORK")?)?
        || name.eq("request_private_voice_session")?
    {
        return Ok(tool.clone());
    }
    let schema = get(tool, "parameters")?;
    let failure = || error(py, "voice preamble schema conflicts with registered tool");
    if !schema.is_instance_of::<PyDict>() || !get(&schema, "type")?.eq("object")? {
        return Err(failure()?);
    }
    let properties = get(&schema, "properties")?;
    let required = get(&schema, "required")?;
    let key = "_spoken_preamble";
    if !properties.is_instance_of::<PyDict>()
        || !required.is_instance_of::<PyList>()
        || properties.contains(key)?
        || required.contains(key)?
    {
        return Err(failure()?);
    }
    let properties = properties.call_method0("copy")?;
    let required = required.call_method0("copy")?;
    let schema = schema.call_method0("copy")?;
    let copy = tool.call_method0("copy")?;
    properties.set_item(key, registry.get_item("preamble")?.call_method0("copy")?)?;
    required.call_method1("append", (key,))?;
    schema.set_item("properties", properties)?;
    schema.set_item("required", required)?;
    copy.set_item("parameters", schema)?;
    Ok(copy)
}

#[pyfunction]
fn prompt_action_set<'p>(
    current: &Obj<'p>,
    available: &Obj<'p>,
    turn: &Obj<'p>,
    voice: &Obj<'p>,
    prior: &Obj<'p>,
    completed: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let py = turn.py();
    let host = py.import(HOST)?;
    let actions = host.getattr("_ACTION_TOOLS")?.call_method0("copy")?;
    actions.call_method1("update", (current,))?;
    let goals = host.getattr("_GOAL_TOOLS")?;
    let allow = turn.getattr("audience")?.getattr("kind")?.eq("private_person")?
        && turn.getattr("observation_binding")?.is_none();
    if !voice.is_none() {
        let api = py.import("eva.application.voice_context")?;
        for key in ["STOP_DESCRIPTOR", "SPEAK_DESCRIPTOR", "VERIFY_DESCRIPTOR"] {
            if key == "VERIFY_DESCRIPTOR" && voice.getattr("request_identity")?.is_none() {
                continue;
            }
            let descriptor = api.getattr(key)?;
            actions.set_item(
                descriptor.getattr("name")?,
                host.call_method1("_descriptor_tool", (descriptor,))?,
            )?;
        }
    }
    let mut unknown = std::collections::BTreeSet::new();
    for item in available.try_iter()? {
        let name = item?;
        if allow && goals.contains(&name)? {
            actions.set_item(&name, goals.get_item(&name)?)?;
        }
        if !actions.contains(&name)? {
            unknown.insert(name.extract::<String>()?);
        }
    }
    if !unknown.is_empty() {
        let names = PyList::new(py, unknown)?.repr()?.extract::<String>()?;
        return Err(PyValueError::new_err(format!("unknown conversation actions: {names}")));
    }
    if prior.is_truthy()? && completed.is_none() {
        return Err(PyValueError::new_err("conversation action history needs its latest receipt"));
    }
    let receipts = if completed.is_none() {
        prior.clone()
    } else {
        prior.call_method1("__add__", (PyTuple::new(py, [completed])?,))?
    };
    let mut seen = HashSet::new();
    for item in receipts.try_iter()? {
        if !seen.insert(field(&item?.getattr("call")?, "call_id")?) {
            return Err(PyValueError::new_err("conversation action history contains duplicate call IDs"));
        }
    }
    Ok((actions, receipts))
}

//! Request-only presentation of descriptors already admitted by the host.
//! Re-project from the live registry at admission. No grants, tool arguments,
//! provider credentials or shared schemas are copied between requests.
use super::*;
mod followup;
use pyo3::exceptions::PyValueError;
use pyo3::types::PyFrozenSet;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(model_presentation, m)?)?;
    m.add_function(wrap_pyfunction!(followup::model_followup_tools, m)?)?;
    m.add_function(wrap_pyfunction!(model_brief_tools, m)?)?;
    m.add_function(wrap_pyfunction!(model_brief_registry, m)?)
}

#[pyfunction]
fn model_presentation<'p>(
    groups: &Obj<'p>,
    modules: &Obj<'p>,
) -> PyResult<(Bound<'p, PyDict>, Bound<'p, PyFrozenSet>)> {
    let py = groups.py();
    let mapping = PyDict::new(py);
    let add = |entries: &Obj<'p>| -> PyResult<()> {
        for entry in entries.try_iter()? {
            let (namespace, description, names) = entry?.extract::<(String, String, Vec<String>)>()?;
            for name in names {
                if mapping.contains(&name)? {
                    return Err(PyValueError::new_err("provider presentation tool is duplicated"));
                }
                mapping.set_item(name, (&namespace, &description))?;
            }
        }
        Ok(())
    };
    add(groups)?;
    let mut direct = Vec::new();
    for module in modules.try_iter()? {
        let module = module?;
        add(&module.getattr("TOOL_GROUPS")?)?;
        for name in module.getattr("DIRECT_ACTIONS")?.try_iter()? {
            direct.push(name?);
        }
    }
    Ok((mapping, PyFrozenSet::new(py, direct)?))
}

// A changed tool definition or an extension with the same name must retain
// its exact description. The short knowledge version only applies when
// the private text request is independent and requires no task or history.
fn description(name: &str, knowledge: bool) -> Option<(&'static str, &'static str)> {
    Some(match name {
        "stop_related_work" => (
            "514f7be4710a4b409578377068afc3a62cfb243a6c0c363483c653a270712f1d",
            if knowledge {
                "Explicit owner request only. Stop a whole work chain by verified work_id. Check partial_stop and residual effects."
            } else {
                "Explicit owner request for the entire chain only. Use work_id from get_related_work. Includes linked continuations and schedules. Results remain, started effects may finish. Report partial_stop and residual status. For one job use stop_delegated_work."
            },
        ),
        "revoke_website_permission" => (
            "dfde64d8042fd3efaa2a0eeca656fcc0d765900d783f8dc745ededb725d47ab2",
            if knowledge {
                "Only on explicit private owner request with exact HTTPS URL from that request. No scheduling."
            } else {
                "Immediately revoke saving without confirmation only on explicit private owner request. Use exact HTTPS page from this message. No scheduling."
            },
        ),
        "cancel_work_chain" => (
            "68b85a35859db55e13031bfe631a4988824496feccd11cbd8c30195bab0c0e08",
            if knowledge {
                "Owner request only. Stop scheduling chain by verified root schedule_id. Started effects may finish."
            } else {
                "Owner request only. Cancel whole chain including linked schedules and resumes by root schedule_id from list_scheduled_work. Started jobs receive stop requests. Results remain, effects may finish. For one schedule use cancel_scheduled_work."
            },
        ),
        "cancel_scheduled_work" => (
            "3cfa475b3f245ad2857a50e6b16d21101d3313ff44380d49211f5d78335d40d0",
            if knowledge {
                "Owner request only. Cancel one schedule including repeats by verified schedule_id. Check started jobs separately."
            } else {
                "Owner request only. Cancel one schedule and future repeats by schedule_id from list_scheduled_work. Check started jobs separately. Prior effects remain."
            },
        ),
        "stop_own_initiative" => (
            "4ded357faff4a695d8d1924b3e7d78461fa901dccb9da5391f4cbe809f9662a8",
            if knowledge {
                "Owner stop request only, verified intent_id. For corrections use give_initiative_feedback instead. No rollback."
            } else {
                "Owner stop request only. For a correction or lasting reason use give_initiative_feedback instead to stop and save it. Verify intent_id via list_own_initiatives if unclear. Started effects may finish. No rollback."
            },
        ),
        "stop_delegated_work" => (
            "7151eeb21e192427c20e328f941125f70ce82884c53c1edeb54090d64937a98e",
            "Owner request only. Stop one task. An active call may finish.",
        ),
        "search_public_info" => (
            "f78a54c5ad5c410b9a1c5459ac953e21669c15db7efc68e76360a78345354338",
            if knowledge {
                "Check uncertain public facts. Third person, no private data. Set answer_directly=true for a standalone lookup."
            } else {
                "Live public facts, weather, schedules, news and scores. Prefer over background research unless extensive report requested. Third person, no private data. Preserve topic and location. Resolve dates locally. General news defaults to Dutch coverage including relevant international developments. answer_directly=true only for standalone answers, false for cards, casting or any further step."
            },
        ),
        _ => return None,
    })
}

fn project<'p>(name: &str, tool: &Obj<'p>, knowledge: bool) -> PyResult<Option<Obj<'p>>> {
    let Some((hash, brief)) = description(name, knowledge) else { return Ok(None) };
    let api = tool.py().import("eva.contracts.canonical_json")?;
    if !api.call_method1("canonical_sha256", (tool,))?.eq(hash)? {
        return Ok(None);
    }
    let copy = tool.call_method0("copy")?;
    copy.set_item("description", brief)?;
    Ok(Some(copy))
}

#[pyfunction]
fn model_brief_tools<'p>(
    registered: &Obj<'p>,
    catalog: &Obj<'p>,
    knowledge: bool,
) -> PyResult<(Bound<'p, PyTuple>, Bound<'p, PyFrozenSet>)> {
    let mut items = Vec::with_capacity(catalog.len()?);
    let mut projected = Vec::new();
    for entry in catalog.try_iter()? {
        let tool = entry?;
        let name = tool.get_item("name")?.extract::<String>()?;
        if registered.contains(&name)? && registered.get_item(&name)?.eq(&tool)? {
            if let Some(copy) = project(&name, &tool, knowledge)? {
                items.push(copy);
                projected.push(name);
                continue;
            }
        }
        items.push(tool);
    }
    let py = catalog.py();
    Ok((PyTuple::new(py, items)?, PyFrozenSet::new(py, projected)?))
}

#[pyfunction]
fn model_brief_registry<'p>(registered: &Obj<'p>, names: &Obj<'p>, knowledge: bool) -> PyResult<Obj<'p>> {
    let result = registered.call_method0("copy")?;
    for name in names.try_iter()? {
        let name = name?.extract::<String>()?;
        if registered.contains(&name)? {
            if let Some(tool) = project(&name, &registered.get_item(&name)?, knowledge)? {
                result.set_item(name, tool)?;
            }
        }
    }
    Ok(result)
}

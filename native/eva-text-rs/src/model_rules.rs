//! Model presentation uses only the authorized catalog of the current phase.
//! No receipt or search result can add a schema or dispatch a call.
use super::relevance;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyTuple};
use std::collections::{BTreeSet, HashSet};

type Obj<'p> = Bound<'p, PyAny>;
mod presentation;
mod research;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(model_preference, m)?)?;
    m.add_function(wrap_pyfunction!(model_catalog, m)?)?;
    m.add_function(wrap_pyfunction!(model_history, m)?)?;
    m.add_function(wrap_pyfunction!(model_tools, m)?)?;
    presentation::register(m)?;
    research::register(m)
}

fn plain(turn: &Obj<'_>) -> PyResult<bool> {
    for name in ["reply_context", "media_context", "project_id"] {
        if turn.getattr(name)?.is_truthy()? {
            return Ok(false);
        }
    }
    Ok(true)
}

fn utterance(turn: &Obj<'_>) -> PyResult<String> {
    turn.py()
        .import("eva.application.direct_contact")?
        .call_method1("current_utterance", (turn.getattr("text")?,))?
        .extract()
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn model_preference(
    py: Python<'_>,
    turn: &Obj<'_>,
    memory: &Obj<'_>,
    descriptors: &Obj<'_>,
    available: &Obj<'_>,
    completed: &Obj<'_>,
    prior: &Obj<'_>,
    history: &Obj<'_>,
    deferred: &Obj<'_>,
    voice: &Obj<'_>,
) -> PyResult<(Option<Vec<String>>, bool)> {
    let audience = turn.getattr("audience")?;
    if !audience.getattr("kind")?.eq("private_person")?
        || !turn.getattr("observation_binding")?.is_none()
        || (!voice.is_none() && !voice.getattr("request_identity")?.is_none())
    {
        return Ok((None, false));
    }
    let guest = py
        .import("eva.application.guest_conversation")?
        .getattr("guest_turn")?;
    if guest.call1((turn,))?.is_truthy()?
        || guest.call1((memory.getattr("recall")?,))?.is_truthy()?
        || !py
            .import("eva.application.background_execution")?
            .call_method1("background_execution_namespace", (turn,))?
            .is_none()
    {
        return Ok((None, false));
    }
    // Only private text without attachments, project or reply can carry a prior hint.
    let conversation = turn.getattr("conversation_id")?.extract::<String>()?;
    let private_voice = !voice.is_none()
        && !voice.getattr("active_work")?.is_truthy()?
        && !voice.getattr("known_results")?.is_truthy()?
        && audience
            .getattr("principal_id")?
            .eq(turn.getattr("principal_id")?)?
        && (conversation.starts_with("voice:") || conversation.starts_with("dashboard:"));
    // A contact turn can request tools or recall on demand. Keep only explicit
    // bindings here. A guess from the wording must never pin a tool or its policy.
    if completed.is_none()
        && !prior.is_truthy()?
        && plain(turn)?
        && (voice.is_none() || private_voice)
        && available.contains("discover_tools")?
        && deferred.is_truthy()?
        && audience
            .getattr("principal_id")?
            .eq(turn.getattr("principal_id")?)?
        && memory
            .getattr("recall")?
            .getattr("projection_version")?
            .eq(py
                .import("eva.application.conversation")?
                .getattr("DEFERRED_MEMORY_PROJECTION")?)?
        && !relevance::skill_match(history)?
    {
        if !voice.is_none()
            || !(conversation.starts_with("dashboard:")
                || (conversation.starts_with("telegram:")
                    && !conversation.starts_with("telegram:-")))
        {
            return Ok((Some(Vec::new()), true));
        }
        let hint_type = py
            .import("eva.application.tool_vocabulary")?
            .getattr("RecentToolHint")?;
        let mut hints = Vec::new();
        for entry in history.try_iter()? {
            let item = entry?;
            if item.get_type().is(&hint_type) {
                let name = item.getattr("name")?.extract::<String>()?;
                if available.contains(&name)?
                    && descriptors.contains(&name)?
                    && !relevance::SEARCH.contains(&name.as_str())
                {
                    hints.push(name);
                }
            }
        }
        return Ok((
            Some(if hints.len() == 1 { hints } else { Vec::new() }),
            true,
        ));
    }
    let empty = PyTuple::empty(py).into_any();
    relevance::direct_tools(
        py,
        &utterance(turn)?,
        descriptors,
        available,
        completed,
        prior,
        if voice.is_none() { &conversation } else { "" },
        if voice.is_none() && plain(turn)? {
            history
        } else {
            &empty
        },
        deferred,
        private_voice,
    )
    .map(|names| (Some(names), false))
}

// Keep native search after an empty result, connector lookup or failure.
// Only close a full catalog when a locally found action actually succeeded.
fn selected(names: &Obj<'_>, deferred: &HashSet<String>, receipts: &Obj<'_>) -> PyResult<bool> {
    let n = receipts.len()?;
    if n < 2 || !names.contains("discover_tools")? {
        return Ok(false);
    }
    let latest = receipts.get_item(n - 1)?;
    let name = latest
        .getattr("call")?
        .getattr("name")?
        .extract::<String>()?;
    if !deferred.contains(&name) || !names.contains(name.as_str())? {
        return Ok(false);
    }
    let module = names.py().import("eva.application.outcome_learning")?;
    for index in (0..n - 1).rev() {
        let search = receipts.get_item(index)?;
        let action = search
            .getattr("call")?
            .getattr("name")?
            .extract::<String>()?;
        if relevance::SEARCH.contains(&action.as_str()) {
            if action != "discover_tools"
                || !relevance::verified(&module, &search)?
                || !relevance::verified(&module, &latest)?
            {
                return Ok(false);
            }
            let output = search.getattr("output")?;
            let result = output.call_method1("get", ("result", &output))?;
            let Ok(result) = result.cast::<PyDict>() else {
                return Ok(false);
            };
            let Some(rows) = result
                .get_item("tools")?
                .and_then(|v| v.cast_into::<PyList>().ok())
            else {
                return Ok(false);
            };
            for row in rows.iter() {
                if let Ok(row) = row.cast::<PyDict>() {
                    if row
                        .get_item("name")?
                        .and_then(|v| v.extract::<String>().ok())
                        .as_ref()
                        == Some(&name)
                    {
                        return Ok(true);
                    }
                }
            }
            return Ok(false);
        }
    }
    Ok(false)
}

#[pyfunction(signature = (names, discoverable, receipts, preferred, background, turn, voice, context, model_choice=false))]
#[allow(clippy::too_many_arguments)]
fn model_catalog<'p>(
    names: &Obj<'p>,
    discoverable: HashSet<String>,
    receipts: &Obj<'p>,
    preferred: Option<BTreeSet<String>>,
    background: bool,
    turn: &Obj<'p>,
    voice: bool,
    context: &Obj<'p>,
    model_choice: bool,
) -> PyResult<(Obj<'p>, String, Obj<'p>)> {
    let private = preferred.is_some() && !background && !voice && plain(turn)?;
    let question = (private && !model_choice && !receipts.is_truthy()?)
        .then(|| utterance(turn))
        .transpose()?;
    // The existing execution-phase filter retains all verified actions plus
    // directly ranked ones. Only names explicitly marked discoverable may hide.
    let execution = background || (private && selected(names, &discoverable, receipts)?);
    let filter = preferred.is_some() && !background && !receipts.is_truthy()?;
    let (offered, guidance) = relevance::compact_catalog(
        names,
        discoverable,
        receipts,
        preferred,
        execution,
        question.as_deref(),
        model_choice,
    )?;
    let context = if filter && !guidance.is_empty() {
        phase_context(names, &offered, context)?
    } else {
        context.clone()
    };
    Ok((offered, guidance, context))
}

// Match built-in instructions exactly. Tool selection affects presentation
// only. A typed hint can carry a source even when its text matches a rule.
fn phase_context<'p>(names: &Obj<'p>, offered: &Obj<'p>, context: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = names.py();
    let cues = py.import("eva.application.conversation_guidance")?;
    let skills = py.import("eva.application.skill_guidance")?;
    let work = py.import("eva.application.independent_work")?;
    let mut skip = HashSet::new();
    for (name, module, key) in [
        ("start_digital_work", &work, "DIGITAL_WORK_GUIDANCE"),
        ("start_background_research", &cues, "RESEARCH"),
        ("send_camera_photo", &cues, "CAMERA_PHOTO"),
        ("send_telegram_message", &cues, "TELEGRAM"),
        ("use_vault_service", &skills, "PUBLIC_CONNECTION_GUIDANCE"),
        (
            "request_owner_connection",
            &skills,
            "PRIVATE_LOGIN_GUIDANCE",
        ),
        ("build_and_run_capability", &skills, "SKILL_GUIDANCE"),
        ("build_and_run_capability", &skills, "REUSE_GUIDANCE"),
        ("build_and_run_capability", &skills, "DEVELOPMENT_GUIDANCE"),
    ] {
        if names.contains(name)? && !offered.contains(name)? {
            skip.insert(module.getattr(key)?.extract::<String>()?);
        }
    }
    let rules = py
        .import("eva.providers.home_assistant_policy")?
        .call_method1("visible_guidance", (context, offered))?;
    let mut result = Vec::new();
    for item in rules.try_iter()? {
        let line = item?;
        if !line.is_exact_instance_of::<pyo3::types::PyString>()
            || !skip.contains(line.extract::<&str>()?)
        {
            result.push(line);
        }
    }
    Ok(PyTuple::new(py, result)?.into_any())
}

// Return legal window starts once. A budget retry must retain the latest
// proposal, its preceding speaker and all following unanswered messages.
#[pyfunction]
fn model_history(recent: &Obj<'_>) -> PyResult<Vec<usize>> {
    let mut assistant = Vec::new();
    for message in recent.try_iter()? {
        let role = message?
            .getattr("role")?
            .call_method0("casefold")?
            .extract::<String>()?;
        assistant.push(matches!(role.as_str(), "assistant" | "eva"));
    }
    let mut stop = assistant
        .iter()
        .rposition(|&a| a)
        .unwrap_or(assistant.len());
    while stop > 0 && stop < assistant.len() && assistant[stop] {
        stop -= 1;
    }
    stop = stop.min(assistant.len().saturating_sub(2));
    Ok((1..=stop).filter(|&i| i == stop || !assistant[i]).collect())
}

#[pyfunction]
fn model_tools<'p>(
    available: &Obj<'p>,
    tools: &Obj<'p>,
    receipts: &Obj<'p>,
    allow_memory: bool,
    speak: &str,
    memory: &Obj<'p>,
) -> PyResult<(Bound<'p, PyTuple>, bool)> {
    let mut offer = allow_memory;
    if offer {
        for receipt in receipts.try_iter()? {
            if !receipt?.getattr("call")?.getattr("name")?.eq(speak)? {
                offer = false;
                break;
            }
        }
    }
    let mut catalog = Vec::with_capacity(available.len()? + usize::from(offer));
    for name in available.try_iter()? {
        catalog.push(tools.get_item(name?)?);
    }
    if offer {
        catalog.push(memory.clone());
    }
    Ok((PyTuple::new(available.py(), catalog)?, offer))
}

//! Construct bodies for existing one-shot model requests. Plain conversation
//! continues to use the SDK. No transport or authorization is replaced.
use super::*;
use pyo3::types::PyTuple;
type Dict<'p> = Bound<'p, PyDict>;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(prompt_explore, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_improvement, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_research, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_coverage, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_sensory, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_search, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_search_result, m)?)
}
fn copy<'p>(row: &Obj<'p>, keys: &[&str]) -> PyResult<Dict<'p>> {
    let out = PyDict::new(row.py());
    for name in keys {
        out.set_item(*name, row.getattr(*name)?)?;
    }
    Ok(out)
}

fn body<'p>(
    model: &Obj<'p>,
    content: &str,
    instructions: &str,
    cache: Option<String>,
    tool: Option<Obj<'p>>,
) -> PyResult<Dict<'p>> {
    let py = model.py();
    let result = PyDict::new(py);
    let input = PyDict::new(py);
    input.set_item("content", content)?;
    input.set_item("role", "user")?;
    input.set_item("type", "message")?;
    let encrypted = cache.is_some();
    result.set_item(
        "include",
        PyList::new(
            py,
            [if encrypted { "reasoning.encrypted_content" } else { "web_search_call.action.sources" }],
        )?,
    )?;
    result.set_item("input", PyList::new(py, [input])?)?;
    result.set_item("instructions", instructions)?;
    result.set_item("model", model.getattr("_model")?)?;
    if let Some(key) = cache {
        result.set_item("parallel_tool_calls", false)?;
        result.set_item("prompt_cache_key", key)?;
    }
    let reasoning = PyDict::new(py);
    reasoning.set_item("effort", model.getattr("_reasoning_effort")?)?;
    reasoning.set_item("summary", "auto")?;
    result.set_item("reasoning", reasoning)?;
    result.set_item("store", false)?;
    result.set_item("stream", true)?;
    let tools = PyList::empty(py);
    if let Some(tool) = tool {
        let choice = PyDict::new(py);
        choice.set_item("name", tool.get_item("name")?)?;
        choice.set_item("type", "function")?;
        result.set_item("tool_choice", choice)?;
        tools.append(tool)?;
    } else if encrypted {
        result.set_item("tool_choice", "none")?;
    } else {
        let web = PyDict::new(py);
        web.set_item("search_context_size", "low")?;
        web.set_item("type", "web_search")?;
        tools.append(web)?;
        result.set_item("tool_choice", "auto")?;
    }
    result.set_item("tools", tools)?;
    Ok(result)
}

#[pyfunction]
fn prompt_explore<'p>(model: &Obj<'p>, claim: &Obj<'p>) -> PyResult<Dict<'p>> {
    let content = format!(
        "Eigen richting: {}\nMotivatie: {}\nEerste onderzoeksvraag: {}",
        field(claim, "title")?,
        field(claim, "motivation")?,
        field(claim, "question")?
    );
    let key = format!("eva-interest-{}", &sha256_hex(field(claim, "intent_id")?.as_bytes())[..32]);
    body(model, &content, EXPLORE, Some(key), None)
}

#[pyfunction]
fn prompt_improvement<'p>(model: &Obj<'p>, snapshot: &Obj<'p>, tool: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = model.py();
    if !snapshot.getattr("failed_checks")?.is_truthy()? {
        return Err(error(py, "repository snapshot has no proven problem")?);
    }
    let repo = copy(snapshot, &["project_directory", "repository_sha256"])?;
    let checks = PyList::empty(py);
    for row in snapshot.getattr("checks")?.try_iter()? {
        checks.append(copy(
            &row?,
            &["check_id", "evidence_sha256", "kind", "passed", "target_path", "value"],
        )?)?;
    }
    repo.set_item("checks", checks)?;
    let files = PyList::empty(py);
    for row in snapshot.getattr("files")?.try_iter()? {
        files.append(copy(&row?, &["content", "path", "sha256"])?)?;
    }
    repo.set_item("files", files)?;
    let key = format!(
        "eva-repository-improvement-{}",
        field(snapshot, "repository_sha256")?.chars().take(32).collect::<String>()
    );
    body(model, &encoded(&repo, true)?, IMPROVE, Some(key), Some(tool.clone()))
}

#[pyfunction]
fn prompt_research<'p>(
    model: &Obj<'p>,
    question: &str,
    options: Vec<String>,
    mode: &str,
) -> PyResult<Dict<'p>> {
    let host = model.py().import(HOST)?;
    let mut guidance = field(
        &host,
        match mode {
            "topic" => "_TOPIC_RESEARCH_INSTRUCTIONS",
            "comparison" => "_CURRENT_RESEARCH_INSTRUCTIONS",
            _ => return Err(PyValueError::new_err("research mode is invalid")),
        },
    )?;
    let budget = model.getattr("_resource_budget")?;
    if !budget.is_none() {
        let limit = budget.getattr("max_output_tokens")?.extract::<usize>()?;
        let words = (limit / 6).clamp(1, 450);
        guidance += &format!(
            " De ingestelde outputgrens is {limit} tokens. Richt daarom op maximaal {words}{RESEARCH_LIMIT}"
        );
    }
    let calls = model.getattr("_research_maximum_tool_calls")?;
    if !calls.is_none() {
        guidance += &format!(" Je totale budget is maximaal {}{WEB_LIMIT}", text(&calls)?);
    }
    if mode == "topic" {
        guidance += TOPIC;
    }
    let prompt = format!("Te onderzoeken onderwerpen: {}\n\n{question}", options.join(", "));
    body(model, &prompt, &guidance, None, None)
}

#[pyfunction]
fn prompt_coverage<'p>(
    content: &str,
    cited: &Obj<'p>,
    consulted: &Obj<'p>,
    options: Vec<String>,
    mode: &str,
    usage: &Obj<'p>,
) -> PyResult<(String, Bound<'p, PyTuple>)> {
    let py = cited.py();
    let host = py.import(HOST)?;
    let kw = PyDict::new(py);
    kw.set_item("model_usage", usage)?;
    if mode == "topic" && !cited.is_truthy()? {
        return Err(PyErr::from_value(host.call_method(
            "ConversationModelError",
            ("topic research lacks cited sources",),
            Some(&kw),
        )?));
    }
    let selected = PyList::empty(py);
    let re = py.import("re")?;
    for option in options {
        if mode == "topic"
            && re.call_method1("search", ("https?://", option.as_str(), re.getattr("IGNORECASE")?))?.is_none()
        {
            continue;
        }
        let mut found = false;
        for row in cited.try_iter()?.chain(consulted.try_iter()?) {
            let source = row?;
            if host
                .call_method1("_source_matches_named_option", (source.getattr("url")?, option.as_str()))?
                .is_truthy()?
            {
                selected.append(source)?;
                found = true;
                break;
            }
        }
        if !found {
            let contracts = py.import("eva.adapters.model.contracts")?;
            return Err(PyErr::from_value(contracts.call_method(
                "ResearchSourceCoverageError",
                (option,),
                Some(&kw),
            )?));
        }
    }
    for row in cited.try_iter()? {
        let source = row?;
        if selected.len() < 12 && !selected.contains(&source)? {
            selected.append(source)?;
        }
    }
    let mut result = content.trim().to_owned();
    if !selected.is_empty() {
        result += "\n\n## Bronnen\n";
        for row in selected.iter() {
            result += &format!("\n- [{}]({})", field(&row, "title")?.replace(']', ""), field(&row, "url")?);
        }
    }
    Ok((result, PyTuple::new(py, selected.iter())?))
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn prompt_sensory<'p>(
    model: &Obj<'p>,
    event: &Obj<'p>,
    memory: &Obj<'p>,
    attention: &Obj<'p>,
    history: &Obj<'p>,
    capabilities: &Obj<'p>,
    outcomes: &Obj<'p>,
    day: &Obj<'p>,
    household: &Obj<'p>,
    instructions: &str,
    tool: &Obj<'p>,
) -> PyResult<Dict<'p>> {
    let py = model.py();
    let source = field(event, "source")?;
    let private = source == "initiative-review";
    let view = PyDict::new(py);
    let detail = copy(event, &["event_type", "payload", "source", "source_event_id"])?;
    detail.set_item("occurred_at", event.getattr("occurred_at")?.call_method0("isoformat")?)?;
    view.set_item("event", detail)?;
    view.set_item("reviewed_at", memory.getattr("recall")?.getattr("requested_valid_at")?)?;
    let projected = if private {
        let person =
            py.import("eva.application.human_understanding")?.call_method1("person_projection", (memory,))?;
        let context = person.get_item(0)?;
        if !context.is_none() {
            view.set_item("current_person_context", context)?;
        }
        let style = memory.getattr("style_mirror")?;
        if !style.is_none() {
            let learning = PyDict::new(py);
            learning.set_item("style_mirror", &style)?;
            learning.set_item("source", "current_private_presence_recall")?;
            learning.set_item("sha256", sha256_hex(text(&style)?.as_bytes()))?;
            learning.set_item("is_execution_permission", false)?;
            view.set_item("private_learning_context", learning)?;
        }
        person.get_item(1)?
    } else {
        PyTuple::empty(py).into_any()
    };
    let recalled = PyList::empty(py);
    let args = PyDict::new(py);
    args.set_item("mode", "json")?;
    for item in memory.getattr("confirmed_facts")?.try_iter()? {
        let fact = item?;
        if !projected.contains(fact.getattr("fact_id")?)? {
            recalled.append(fact.call_method("model_dump", (), Some(&args))?)?;
        }
    }
    view.set_item("recalled_context", recalled)?;
    view.set_item("prior_private_initiatives", history)?;
    view.set_item("available_native_actions", capabilities)?;
    view.set_item("native_source_outcomes", outcomes)?;
    let orientation = py
        .import("eva.application.free_will")?
        .call_method1("private_orientation_context", (event, history))?;
    if !orientation.is_none() {
        view.set_item("private_orientation_context", orientation)?;
    }
    if !day.is_none() {
        view.set_item("private_day_context", day)?;
    }
    if !household.is_none() {
        view.set_item("untrusted_household_proposal", household)?;
    }
    if attention.is_none() {
        view.set_item("resident_attention", py.None())?;
    } else {
        let values = copy(attention, &["policy_rule", "reason", "urgency_floor"])?;
        values.set_item("required_disposition", attention.getattr("disposition")?)?;
        view.set_item("resident_attention", values)?;
    }
    let key = format!("eva-free-will-{source}-v1");
    let result = body(model, &encoded(&view, true)?, instructions, Some(key), Some(tool.clone()))?;
    if !private {
        let env = py.import("os")?.getattr("environ")?;
        let configured =
            env.call_method1("get", ("EVA_CONVERSATION_CONTACT_MODEL", ""))?.extract::<String>()?;
        if !configured.trim().is_empty() {
            let effort = env
                .call_method1("get", ("EVA_CONVERSATION_CONTACT_REASONING_EFFORT", ""))?
                .extract::<String>()?;
            result.set_item("model", configured.trim())?;
            result
                .as_any()
                .get_item("reasoning")?
                .set_item("effort", if effort.trim().is_empty() { "low" } else { effort.trim() })?;
        }
    }
    Ok(result)
}

#[pyfunction]
fn prompt_search<'p>(body: &Obj<'p>, tool: &Obj<'p>) -> PyResult<Obj<'p>> {
    let initial = body.call_method0("copy")?;
    let tools = body.get_item("tools")?.call_method0("copy")?;
    tools.call_method1("append", (tool,))?;
    initial.set_item("tools", tools)?;
    initial.set_item("tool_choice", "required")?;
    initial.set_item("instructions", text(&body.get_item("instructions")?)? + SEARCH)?;
    Ok(initial)
}

#[pyfunction]
fn prompt_search_result<'p>(body: &Obj<'p>, call: &Obj<'p>, result: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = body.py();
    let canonical = py.import(HOST)?.getattr("canonical_json_bytes")?;
    let raw = canonical.call1((result,))?;
    if raw.len()? > 8192 {
        return Err(PyValueError::new_err("private memory search context exceeds its bound"));
    }
    let next = body.call_method0("copy")?;
    let input = body.get_item("input")?.call_method0("copy")?;
    let requested = copy(call, &["call_id", "name"])?;
    requested.set_item("type", "function_call")?;
    requested.set_item(
        "arguments",
        canonical
            .call1((call.getattr("arguments")?,))?
            .call_method0("decode")?
            .call_method1("rstrip", ("\n",))?,
    )?;
    let output = copy(call, &["call_id"])?;
    output.set_item("type", "function_call_output")?;
    output.set_item("output", raw.call_method0("decode")?.call_method1("rstrip", ("\n",))?)?;
    input.call_method1("extend", ((requested, output),))?;
    next.set_item("input", input)?;
    next.set_item("instructions", text(&body.get_item("instructions")?)? + SEARCHED)?;
    Ok(next)
}

//! Track each SDK text part and its own phase. A tool call closes the
//! preview path for this attempt. Parsing never invokes the selected tool.
use super::*;
use pyo3::types::PyTuple;
use std::collections::HashMap;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PromptStream>()?;
    m.add_function(wrap_pyfunction!(prompt_feed, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_result, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_retry, m)?)
}
const MIXED: &str = "conversation mixed an answer with a deferred action";
fn phase<'p>(part: &Obj<'p>) -> PyResult<Obj<'p>> {
    let details = part.getattr("provider_details")?;
    if details.is_truthy()? {
        get(&details, "phase")
    } else {
        Ok(part.py().None().into_bound(part.py()))
    }
}

#[pyclass(module = "eva_text_rs")]
struct PromptStream {
    phases: HashMap<usize, Py<PyAny>>,
    #[pyo3(get)]
    started: bool,
    #[pyo3(get)]
    thinking: bool,
    action: bool,
    preview: bool,
    tools: bool,
}
#[pymethods]
impl PromptStream {
    #[new]
    fn new(tools: bool) -> Self {
        Self { phases: HashMap::new(), started: false, thinking: false, action: false, preview: false, tools }
    }
    fn capture(&mut self, event: &Obj<'_>) -> PyResult<Option<(Py<PyAny>, bool, bool)>> {
        let py = event.py();
        let sdk = py.import("pydantic_ai")?;
        let messages = py.import("pydantic_ai.messages")?;
        let is = |part: &Obj<'_>, name: &str| {
            let module = if matches!(name, "BaseToolCallPart" | "ToolCallPart" | "ThinkingPart") {
                &messages
            } else {
                &sdk
            };
            part.is_instance(&module.getattr(name)?)
        };
        let (index, delta) = if is(event, "PartStartEvent")? {
            let part = event.getattr("part")?;
            if is(&part, "ThinkingPart")? {
                self.thinking = true;
                return Ok(None);
            }
            if is(&part, "TextPart")? {
                let i = event.getattr("index")?.extract::<usize>()?;
                if self.phases.contains_key(&i) {
                    return Err(error(py, "conversation replaced a streamed text part")?);
                }
                self.phases.insert(i, phase(&part)?.unbind());
                (i, part.getattr("content")?)
            } else {
                if is(&part, "BaseToolCallPart")? {
                    self.phases.remove(&event.getattr("index")?.extract::<usize>()?);
                    self.started = true;
                    if is(&part, "ToolCallPart")? {
                        self.action = true;
                        if self.preview {
                            return Err(error(py, MIXED)?);
                        }
                    }
                }
                return Ok(None);
            }
        } else if is(event, "PartDeltaEvent")? {
            let part = event.getattr("delta")?;
            if is(&part, "TextPartDelta")? {
                let i = event.getattr("index")?.extract::<usize>()?;
                let details = part.getattr("provider_details")?;
                if details.is_truthy()? && details.contains("phase")? {
                    let before = self
                        .phases
                        .get(&i)
                        .map(|p| p.bind(py).clone())
                        .unwrap_or_else(|| py.None().into_bound(py));
                    if !details.get_item("phase")?.eq(before)? {
                        return Err(error(py, "conversation changed a streamed text phase")?);
                    }
                }
                (i, part.getattr("content_delta")?)
            } else {
                self.started |= is(&part, "ToolCallPartDelta")?;
                return Ok(None);
            }
        } else {
            return Ok(None);
        };
        if !delta.is_truthy()? {
            return Ok(None);
        }
        self.started = true;
        let phase = self.phases.get(&index).map(|p| p.bind(py));
        let answer = phase.map(|p| p.eq("final_answer")).transpose()?.unwrap_or(false);
        let plain = !self.tools && phase.is_none_or(|p| p.is_none());
        let publish = !self.action && (answer || plain);
        self.preview |= publish;
        Ok(Some((delta.unbind(), publish, answer)))
    }
}

fn message<'p>(host: &Obj<'p>, class: &str, part: Obj<'p>) -> PyResult<Obj<'p>> {
    let kwargs = PyDict::new(host.py());
    kwargs.set_item("parts", PyList::new(host.py(), [part])?)?;
    host.call_method(class, (), Some(&kwargs))
}

// SDK models keep their own message types; authority is the existing projected
// pair list. The most recent result is always returned to its original ID.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn prompt_feed<'p>(
    model: &Obj<'p>,
    prompt: &Obj<'p>,
    tools: &Obj<'p>,
    prior: &Obj<'p>,
    completed: &Obj<'p>,
    force: bool,
    defer: bool,
    engine: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>, Obj<'p>, Obj<'p>, Obj<'p>)> {
    let py = model.py();
    let host = py.import(HOST)?;
    let sdk = py.import("pydantic_ai")?;
    let messages = py.import("pydantic_ai.messages")?;
    let none = || py.None().into_bound(py);
    let active = !force && tools.is_truthy()?;
    let toolsets = PyList::empty(py);
    let string = py.get_type::<PyString>().into_any();
    let output = if active {
        let definitions = PyList::empty(py);
        let direct = if defer { host.call_method0("presentation_rules")?.get_item(1)? } else { none() };
        for row in tools.try_iter()? {
            let tool = row?;
            let args = PyDict::new(py);
            let name = tool.get_item("name")?;
            args.set_item("name", &name)?;
            args.set_item("description", tool.get_item("description")?)?;
            args.set_item("parameters_json_schema", tool.get_item("parameters")?)?;
            args.set_item("strict", true)?;
            args.set_item("defer_loading", defer && !direct.contains(name)?)?;
            definitions.append(sdk.call_method("ToolDefinition", (), Some(&args))?)?;
        }
        let kw = PyDict::new(py);
        kw.set_item("id", "eva-durable-actions")?;
        toolsets.append(sdk.call_method("ExternalToolset", (definitions,), Some(&kw))?)?;
        PyList::new(py, [string, sdk.getattr("DeferredToolRequests")?])?.into_any()
    } else {
        string
    };
    if completed.is_none() {
        return Ok((prompt.clone(), none(), none(), toolsets.into_any(), output));
    }
    let history = PyList::empty(py);
    history.append(message(
        &messages,
        "ModelRequest",
        messages.call_method1("UserPromptPart", (prompt,))?,
    )?)?;
    let receipts = prior.call_method1("__add__", (PyTuple::new(py, [completed])?,))?;
    let result = engine.call_method1(
        "receipt_pairs",
        (
            model,
            &receipts,
            host.getattr("canonical_json_bytes")?,
            host.getattr("hashlib")?.getattr("sha256")?,
        ),
    )?;
    let args = result.get_item(0)?;
    let views = result.get_item(1)?;
    let n = receipts.len()?;
    if args.len()? != n || views.len()? != n {
        return Err(PyValueError::new_err("conversation model receipt pairs differ"));
    }
    for i in 0..n {
        let call = receipts.get_item(i)?.getattr("call")?;
        let name = call.getattr("name")?;
        let id = call.getattr("call_id")?;
        let arguments = if i + 1 == n { call.getattr("arguments")? } else { args.get_item(i)? };
        history.append(message(
            &messages,
            "ModelResponse",
            messages.call_method1("ToolCallPart", (&name, arguments, &id))?,
        )?)?;
        if i + 1 < n || force {
            history.append(message(
                &messages,
                "ModelRequest",
                messages.call_method1("ToolReturnPart", (name, views.get_item(i)?, id))?,
            )?)?;
        }
    }
    let (question, deferred) = if force {
        (
            PyString::new(
                py,
                "Geef nu een kort, feitelijk antwoord op basis van het zojuist geverifieerde resultaat.",
            )
            .into_any(),
            none(),
        )
    } else {
        let calls = PyDict::new(py);
        calls.set_item(completed.getattr("call")?.getattr("call_id")?, views.get_item(n - 1)?)?;
        let kw = PyDict::new(py);
        kw.set_item("calls", calls)?;
        (none(), sdk.call_method("DeferredToolResults", (), Some(&kw))?)
    };
    Ok((question, history.into_any(), deferred, toolsets.into_any(), output))
}

#[pyfunction]
fn prompt_result<'p>(result: &Obj<'p>, tools: &Obj<'p>) -> PyResult<(String, Obj<'p>)> {
    let py = result.py();
    let host = py.import(HOST)?;
    let output = result.getattr("output")?;
    let sdk = py.import("pydantic_ai")?;
    let plain = output.is_instance_of::<PyString>();
    if !plain && !output.is_instance(&sdk.getattr("DeferredToolRequests")?)? {
        return Err(error(py, "conversation output type is invalid")?);
    }
    let mut marked = false;
    let mut answer = String::new();
    let mut commentary = String::new();
    let text_part = sdk.getattr("TextPart")?;
    for part in result.getattr("response")?.getattr("parts")?.try_iter()? {
        let part = part?;
        if !part.is_instance(&text_part)? {
            continue;
        }
        let label = phase(&part)?;
        marked |= !label.is_none();
        if label.eq("final_answer")? {
            answer += &field(&part, "content")?;
        }
        if label.eq("commentary")? {
            commentary += &field(&part, "content")?;
        }
    }
    if plain {
        if marked && answer.trim().is_empty() {
            return Err(error(py, "conversation ended without a final answer")?);
        }
        return Ok((if marked { answer } else { output.extract()? }, py.None().into_bound(py)));
    }
    if !answer.is_empty() {
        return Err(error(py, MIXED)?);
    }
    let calls = output.getattr("calls")?;
    if output.getattr("approvals")?.is_truthy()? || calls.len()? != 1 {
        return Err(error(py, "conversation model must return exactly one deferred action")?);
    }
    let selected = calls.get_item(0)?;
    let name = selected.getattr("tool_name")?;
    let kwargs = PyDict::new(py);
    kwargs.set_item("raise_if_invalid", true)?;
    let mut args = selected.call_method("args_as_dict", (), Some(&kwargs))?;
    for entry in tools.try_iter()? {
        let tool = entry?;
        if !tool.get_item("name")?.eq(&name)? {
            continue;
        }
        let props = get(&tool.get_item("parameters")?, "properties")?;
        if !props.is_none() && props.contains("_spoken_preamble")? {
            args = args.call_method0("copy")?;
            let explicit = args.call_method1("pop", ("_spoken_preamble", py.None()))?;
            if !explicit.is_instance_of::<PyString>() {
                return Err(PyValueError::new_err("voice preamble must be a string"));
            }
            commentary = explicit.extract()?;
        }
        break;
    }
    let call =
        host.call_method1("ConversationActionCall", (selected.getattr("tool_call_id")?, name, args))?;
    let spoken = commentary.trim();
    let speech =
        if spoken.chars().count() <= 1000 && spoken.split_whitespace().count() <= 35 { spoken } else { "" };
    Ok((speech.to_owned(), call))
}

#[pyfunction]
fn prompt_retry<'p>(phase: &Obj<'p>, prior: &Obj<'p>) -> PyResult<Obj<'p>> {
    let usage = phase.get_item(2)?;
    let args = PyDict::new(phase.py());
    for name in ["input_tokens", "output_tokens", "tool_calls"] {
        let mut tokens = usage.getattr(name)?;
        if tokens.is_none() {
            return Ok(phase.clone());
        }
        if name != "tool_calls" && !prior.is_none() {
            tokens = tokens.call_method1("__add__", (prior.getattr(name)?,))?;
        }
        args.set_item(name, tokens)?;
    }
    args.set_item("model_attempts", 2)?;
    let total = phase.py().import(HOST)?.getattr("ConversationModelUsage")?.call_method(
        "partial",
        (),
        Some(&args),
    )?;
    Ok(PyTuple::new(phase.py(), [phase.get_item(0)?, phase.get_item(1)?, total, phase.get_item(3)?])?
        .into_any())
}

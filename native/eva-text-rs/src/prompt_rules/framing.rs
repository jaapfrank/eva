//! Shared legacy SSE framing and usage collection. Python owns the stream
//! lifetime, cancellation, journal writes and provider-specific attestation.
use super::*;
use pyo3::types::PyBytes;
use std::collections::VecDeque;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PromptFrames>()?;
    m.add_class::<PromptTerminal>()?;
    m.add_function(wrap_pyfunction!(prompt_failure, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_terminal_usage, m)?)
}
type Frame<'p> = (String, Option<String>, Option<Obj<'p>>);
#[pyclass(module = "eva_text_rs")]
struct PromptFrames {
    total: usize,
    limit: usize,
    label: String,
    header: Option<String>,
}
#[pymethods]
impl PromptFrames {
    #[new]
    fn new(label: String, limit: usize) -> Self {
        Self { total: 0, limit, label, header: None }
    }
    fn parse<'p>(&mut self, raw: &Bound<'p, PyBytes>) -> PyResult<Frame<'p>> {
        let py = raw.py();
        let problem = |what: &str| error(py, &format!("{} response {what}", self.label));
        let bytes = raw.as_bytes();
        self.total = self.total.saturating_add(bytes.len());
        if self.total > self.limit {
            return Err(problem("is too large")?);
        }
        let Ok(line) = std::str::from_utf8(bytes) else {
            return Err(problem("is not UTF-8")?);
        };
        let line = line.trim_end_matches(['\r', '\n']);
        let mut kind = None;
        let mut data = None;
        if line.is_empty() {
            self.header = None;
        } else if let Some(name) = line.strip_prefix("event: ") {
            self.header = (!name.is_empty()).then(|| name.to_owned());
        } else if let Some(payload) = line.strip_prefix("data: ") {
            kind = self.header.take();
            if payload != "[DONE]" {
                let decoded = match py.import("json")?.call_method1("loads", (payload,)) {
                    Ok(obj) => obj,
                    Err(e) if e.is_instance_of::<PyValueError>(py) => {
                        return Err(problem("contains invalid JSON")?)
                    }
                    Err(e) => return Err(e),
                };
                if !decoded.is_instance_of::<PyDict>() {
                    return Err(problem("event is not an object")?);
                }
                if decoded.contains("type")? {
                    let value = decoded.get_item("type")?;
                    if !value.is_instance_of::<PyString>() || !value.is_truthy()? {
                        return Err(problem("event type is invalid")?);
                    }
                    kind = Some(value.extract()?);
                } else if let Some(ref name) = kind {
                    decoded.set_item("type", name)?;
                }
                data = Some(decoded);
            }
        }
        Ok((line.to_owned(), kind, data))
    }
}

fn retain(ids: &Obj<'_>, id: &Obj<'_>) -> PyResult<()> {
    if !id.is_instance_of::<PyString>() || !id.call_method0("strip")?.is_truthy()? {
        return Err(error(ids.py(), "completed web search has no item ID")?);
    }
    ids.call_method1("add", (id,))?;
    Ok(())
}
fn search(ids: &Obj<'_>, item: &Obj<'_>) -> PyResult<()> {
    if item.is_instance_of::<PyDict>()
        && get(item, "type")?.eq("web_search_call")?
        && get(item, "status")?.eq("completed")?
    {
        retain(ids, &get(item, "id")?)?;
    }
    Ok(())
}

#[pyclass(module = "eva_text_rs")]
struct PromptTerminal {
    done: bool,
    observe: bool,
    #[pyo3(get)]
    measurable: bool,
    #[pyo3(get)]
    cached: Option<usize>,
}
#[pymethods]
impl PromptTerminal {
    #[new]
    fn new(observe: bool) -> Self {
        Self { done: false, observe, measurable: true, cached: None }
    }
    fn record(
        &mut self,
        line: &str,
        kind: &Obj<'_>,
        data: &Obj<'_>,
        retained: &Obj<'_>,
        ids: &Obj<'_>,
    ) -> PyResult<()> {
        let py = data.py();
        let event = kind.extract::<Option<String>>()?.unwrap_or_default();
        if self.done {
            if !matches!(line, "" | "data: [DONE]") && self.observe {
                self.measurable = false;
                return Ok(());
            }
            if event == "response.completed" && !data.is_none() {
                return Err(error(py, "conversation provider returned multiple completions")?);
            }
            if !matches!(line, "" | "data: [DONE]") {
                return Err(error(py, "conversation provider returned data after completion")?);
            }
        }
        if data.is_none() {
            return Ok(());
        }
        if !ids.is_none() {
            match event.as_str() {
                "error" | "response.failed" | "response.incomplete" | "response.cancelled" => {
                    let host = py.import(HOST)?;
                    let kw = PyDict::new(py);
                    kw.set_item("provider_event", data)?;
                    let issue = host.call_method("CodexProviderError", ("protocol",), Some(&kw))?;
                    host.call_method1("_log_model_failure", (issue, py.None()))?;
                    return Err(error(py, "research provider did not complete successfully")?);
                }
                "response.output_item.done" => search(ids, &get(data, "item")?)?,
                "response.web_search_call.completed" => retain(ids, &get(data, "item_id")?)?,
                _ => {}
            }
        }
        if event != "response.completed" {
            return Ok(());
        }
        self.done = true;
        let response = get(data, "response")?;
        if !response.is_instance_of::<PyDict>()
            || !get(&response, "status")?.eq("completed")?
            || !get(&response, "error")?.is_none()
        {
            if self.observe {
                return Ok(());
            }
            return Err(error(py, "conversation provider completion status is invalid")?);
        }
        let host = py.import(HOST)?;
        let usage =
            match host.getattr("RawUsageAttestation")?.call_method1("read", (get(&response, "usage")?,)) {
                Ok(usage) => usage,
                Err(e)
                    if e.is_instance_of::<PyValueError>(py)
                        || e.is_instance_of::<pyo3::exceptions::PyTypeError>(py) =>
                {
                    if self.observe {
                        return Ok(());
                    }
                    return Err(PyErr::from_value(host.call_method1(
                        "_ProviderUsageError",
                        ("conversation provider usage is invalid",),
                    )?));
                }
                Err(e) => return Err(e),
            };
        let row = usage.get_item(0)?;
        self.cached = usage.get_item(1)?.extract()?;
        retained.call_method1("append", ((row.getattr("input_tokens")?, row.getattr("output_tokens")?),))?;
        let output = get(&response, "output")?;
        if !ids.is_none() && output.is_instance_of::<PyList>() {
            for row in output.try_iter()? {
                search(ids, &row?)?;
            }
        }
        Ok(())
    }
}

#[pyfunction]
fn prompt_terminal_usage<'p>(
    parsed: &Obj<'p>,
    ids: &Obj<'p>,
    retained: &Obj<'p>,
    attempt: usize,
) -> PyResult<Obj<'p>> {
    let py = parsed.py();
    let host = py.import(HOST)?;
    if retained.len()? != 1 {
        return Err(PyErr::from_value(
            host.call_method1("_ProviderUsageError", ("conversation provider usage is missing",))?,
        ));
    }
    let count = if !ids.is_none() {
        ids.len()?
    } else {
        usize::from(
            parsed.is_instance_of::<pyo3::types::PyTuple>()
                && parsed.len()? >= 2
                && parsed.get_item(1)?.is_instance(&host.getattr("ConversationActionCall")?)?,
        )
    };
    let args = PyDict::new(py);
    args.set_item("model_attempts", attempt + 1)?;
    args.set_item("tool_calls", count)?;
    args.set_item("input_tokens", retained.get_item(0)?.get_item(0)?)?;
    args.set_item("output_tokens", retained.get_item(0)?.get_item(1)?)?;
    host.getattr("ConversationModelUsage")?.call_method("measured", (), Some(&args))
}

fn safe(name: &str, module: bool) -> bool {
    name.len() <= (if module { 120 } else { 80 })
        && name.bytes().enumerate().all(|(i, b)| {
            b.is_ascii_alphabetic() || b == b'_' || (i != 0 && (b.is_ascii_digit() || (module && b == b'.')))
        })
        && !name.is_empty()
}

// Keep only allowlisted categories, frame identifiers and transport counters.
// Never serialize exception messages, user prompts or provider response text.
#[pyfunction]
fn prompt_failure(error: &Obj<'_>, request: &Obj<'_>, transport: &Obj<'_>) -> PyResult<String> {
    let py = error.py();
    let group = py.import("builtins")?.getattr("BaseExceptionGroup")?;
    let provider = py.import(HOST)?.getattr("CodexProviderError")?;
    let out = PyDict::new(py);
    let mut pending = VecDeque::from([(error.clone(), 0usize)]);
    let mut seen = HashSet::new();
    let chain = PyList::empty(py);
    let details = PyList::empty(py);
    let mut grouped = false;
    out.set_item("provider_category", py.None())?;
    out.set_item("usage_limit", py.None())?;
    if request.is_truthy()? {
        out.set_item("request_id_sha256", sha256_hex(request.extract::<String>()?.as_bytes()))?;
    } else {
        out.set_item("request_id_sha256", py.None())?;
    }
    while let Some((current, depth)) = pending.pop_front() {
        if chain.len() >= 16 {
            break;
        }
        if depth > 8 || !seen.insert(current.as_ptr() as usize) {
            continue;
        }
        if current.is_instance(&group)? {
            let children = current.getattr("exceptions")?;
            grouped |= children.is_truthy()?;
            for item in children.try_iter()?.take(16) {
                pending.push_back((item?, depth + 1));
            }
        }
        let mut cause = current.getattr("__cause__")?;
        if !cause.is_truthy()? {
            cause = current.getattr("__context__")?;
        }
        if !cause.is_none() {
            pending.push_back((cause, depth + 1));
        }
        let mut trace = current.getattr("__traceback__")?;
        let mut frames = VecDeque::new();
        for _ in 0..128 {
            if trace.is_none() {
                break;
            }
            let frame = trace.getattr("tb_frame")?;
            let module =
                get(&frame.getattr("f_globals")?, "__name__")?.extract::<String>().unwrap_or_default();
            let function = field(&frame.getattr("f_code")?, "co_name")?;
            if safe(&module, true) && safe(&function, false) {
                let item = PyDict::new(py);
                item.set_item("module", module)?;
                item.set_item("function", function)?;
                item.set_item("line", trace.getattr("tb_lineno")?)?;
                frames.push_back(item);
                if frames.len() > 4 {
                    frames.pop_front();
                }
            }
            trace = trace.getattr("tb_next")?;
        }
        let info = PyDict::new(py);
        info.set_item("depth", depth)?;
        info.set_item("locations", PyList::new(py, frames)?)?;
        details.append(info)?;
        let name = field(&current.get_type(), "__name__")?;
        chain.append(if safe(&name, false) { &name } else { "UnknownError" })?;
        if current.is_instance(&provider)? {
            let diagnostic = current.getattr("diagnostic")?;
            if !diagnostic.is_none() {
                out.set_item("provider_failure", diagnostic)?;
            }
            let category = field(&current, "category")?;
            out.set_item(
                "provider_category",
                match category.as_str() {
                    "unavailable"
                    | "rate_limited"
                    | "deadline"
                    | "credentials_rejected"
                    | "configuration"
                    | "protocol"
                    | "response_too_large"
                    | "request_too_large" => category.as_str(),
                    _ => "other",
                },
            )?;
        }
        if name == "UsageLimitExceeded" {
            let message = text(&current)?;
            out.set_item(
                "usage_limit",
                ["input_tokens", "output_tokens", "total_tokens", "tool_calls", "request"]
                    .into_iter()
                    .find(|k| message.contains(*k))
                    .unwrap_or("unknown"),
            )?;
        }
    }
    out.set_item("exception_chain", chain)?;
    if grouped {
        out.set_item("exception_locations", details)?;
    }
    if !transport.is_none() {
        out.set_item("transport", transport)?;
    }
    encoded(&out, false)
}

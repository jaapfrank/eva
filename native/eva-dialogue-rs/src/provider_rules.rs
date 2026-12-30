//! Single-use transport evidence, retry eligibility and provider admission.
//! HTTP, cancellation, external writes and SDK lifetimes stay with the async adapter.
use pyo3::exceptions::{PyAttributeError, PyRecursionError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyDict, PyFloat, PyInt, PyList};
use std::collections::{HashSet, VecDeque};

mod fallback;
const SDK: &str = "eva.adapters.model.openai_codex_provider";
const CONVERSATION: &str = "eva.adapters.model.pydantic_conversation";
type Obj<'p> = Bound<'p, PyAny>;
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    fallback::register(m)?;
    m.add_class::<ProviderLedger>()?;
    m.add_class::<ProviderAttempt>()?;
    m.add_function(wrap_pyfunction!(provider_settings, m)?)?;
    m.add_function(wrap_pyfunction!(provider_failure_origin, m)?)?;
    m.add_function(wrap_pyfunction!(provider_sanitized, m)?)?;
    m.add_function(wrap_pyfunction!(provider_conversation_settings, m)?)?;
    m.add_function(wrap_pyfunction!(provider_request_scope, m)?)?;
    Ok(())
}
fn optional<'p>(obj: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    match obj.getattr(key) {
        Err(e) if e.is_instance_of::<PyAttributeError>(obj.py()) => {
            Ok(obj.py().None().into_bound(obj.py()))
        }
        x => x,
    }
}
fn error(py: Python<'_>, module: &str, class: &str, message: &str) -> PyErr {
    match py.import(module).and_then(|m| m.call_method1(class, (message,))) {
        Ok(obj) => PyErr::from_value(obj),
        Err(e) => e,
    }
}
fn provider_err(py: Python<'_>, category: &str) -> PyErr {
    error(py, SDK, "CodexProviderError", category)
}
fn invalid(py: Python<'_>, message: &str) -> PyErr {
    error(py, CONVERSATION, "ConversationModelError", message)
}
fn effort(s: &str) -> bool {
    matches!(s, "none" | "low" | "medium" | "high" | "xhigh" | "max")
}

#[pyfunction]
fn provider_settings(settings: &Obj<'_>, profile: &Obj<'_>, tool_search: &Obj<'_>) -> PyResult<Py<PyDict>> {
    let py = settings.py();
    let model = settings.getattr("model_name")?.extract::<String>()?;
    if model.trim().is_empty() || model.chars().count() > 120 {
        return Err(PyValueError::new_err("Codex model name is invalid"));
    }
    let timeout = settings.getattr("timeout_seconds")?;
    if timeout.is_instance_of::<PyBool>()
        || !(timeout.is_instance_of::<PyInt>() || timeout.is_instance_of::<PyFloat>())
        || !timeout.extract::<f64>()?.is_finite()
        || timeout.le(0)?
    {
        return Err(PyValueError::new_err("Codex phase timeout must be positive and finite"));
    }
    let reasoning = settings.getattr("reasoning_effort")?;
    if !effort(&reasoning.extract::<String>().unwrap_or_default()) {
        return Err(PyValueError::new_err("Codex reasoning effort is invalid"));
    }
    for key in ["maximum_request_bytes", "maximum_response_bytes"] {
        let limit = settings.getattr(key)?;
        if !limit.ge(4096)? || !limit.le(8 * 1024 * 1024)? {
            return Err(PyValueError::new_err("Codex byte limit is invalid"));
        }
    }
    let out = PyDict::new(py);
    if !profile.is_none() {
        // Temporary compatibility for Pydantic 2.37's incomplete hosted tool-search profiles.
        if matches!(
            model.as_str(),
            "gpt-6-astra"
                | "gpt-6-sol"
                | "gpt-6-luna"
                | "gpt-6.3-astra"
                | "gpt-6.2-astra"
                | "gpt-6.2-sol"
                | "gpt-6.2-luna"
        ) {
            let tools =
                profile.get_item("supported_native_tools")?.call_method1("union", ((tool_search,),))?;
            profile.set_item("supported_native_tools", tools)?;
        }
        profile.set_item("openai_responses_supports_reasoning_context", false)?;
        out.set_item("openai_reasoning_effort", &reasoning)?;
        if !reasoning.eq("none")? {
            out.set_item("openai_reasoning_summary", "auto")?
        }
        for key in ["openai_store", "openai_send_reasoning_ids", "parallel_tool_calls"] {
            out.set_item(key, false)?
        }
        out.set_item("timeout", timeout)?;
    }
    Ok(out.unbind())
}
#[pyfunction]
fn provider_conversation_settings(
    model: &str,
    endpoint: &str,
    timeout: &Obj<'_>,
    research_timeout: &Obj<'_>,
    reasoning: &Obj<'_>,
    tools: &Obj<'_>,
    reserved: &Obj<'_>,
    maximum_calls: &Obj<'_>,
) -> PyResult<()> {
    if model.trim().is_empty() {
        return Err(PyValueError::new_err("conversation model is required"));
    }
    if !(endpoint.starts_with("https://") || endpoint.starts_with("http://")) {
        return Err(PyValueError::new_err("conversation endpoint must be absolute HTTP(S)"));
    }
    if !timeout.ge(1)? || !timeout.le(120)? {
        return Err(PyValueError::new_err("conversation timeout must be 1..120 seconds"));
    }
    if !research_timeout.ge(10)? || !research_timeout.le(180)? {
        return Err(PyValueError::new_err("research timeout must be 10..180 seconds"));
    }
    if !effort(&reasoning.extract::<String>().unwrap_or_default()) {
        return Err(PyValueError::new_err("conversation reasoning effort is invalid"));
    }
    let mut names = HashSet::new();
    for tool in tools.try_iter()? {
        let name = tool?.getattr("name")?;
        if reserved.contains(&name)? || !names.insert(name.extract::<String>()?) {
            return Err(PyValueError::new_err("conversation tool catalog contains duplicate names"));
        }
    }
    if !maximum_calls.is_none()
        && (!maximum_calls.is_exact_instance_of::<PyInt>()
            || maximum_calls.lt(1)?
            || maximum_calls.gt(64)?)
    {
        return Err(PyValueError::new_err("research tool-call limit must be 1..64"));
    }
    Ok(())
}
#[pyfunction]
fn provider_request_scope(
    managed: bool,
    research: bool,
    usage: bool,
    autonomous: bool,
    body: &Bound<'_, PyDict>,
    subscription: bool,
    limit: &Obj<'_>,
) -> PyResult<()> {
    let py = body.py();
    if managed {
        let search = PyDict::new(py);
        search.set_item("search_context_size", "low")?;
        search.set_item("type", "web_search")?;
        if !research
            || !usage
            || autonomous
            || !subscription
            || !body.call_method1("get", ("tools",))?.eq(PyList::new(py, [search])?)?
        {
            return Err(invalid(py, "provider-managed research input scope is invalid"));
        }
    }
    if !limit.is_none() && (!managed || !limit.is_exact_instance_of::<PyInt>() || limit.le(0)?) {
        return Err(invalid(py, "task research output allowance is invalid"));
    }
    Ok(())
}
#[derive(Default)]
struct Closure {
    pending: usize,
    success: bool,
    failed: bool,
}
impl Closure {
    fn closed(&self) -> bool {
        self.success && !self.failed && self.pending == 0
    }
}
#[derive(Default)]
struct Stream {
    closure: Closure,
    received: usize,
    attest: bool,
}
/// Exactly one successful model stream is admissible. Do not retain response
/// bodies, transport wrappers or HTTP clients in the session's counters.
#[pyclass(module = "eva_dialogue_rs")]
#[derive(Default)]
struct ProviderLedger {
    max_request: usize,
    max_response: usize,
    #[pyo3(get)]
    model_requests: usize,
    #[pyo3(get)]
    local_count_requests: usize,
    #[pyo3(get, set)]
    provider_scope_closed: bool,
    network: Closure,
    streams: Vec<Stream>,
    bytes: usize,
    chunks: usize,
    consumed: bool,
    decoder: Option<Py<PyAny>>,
    closed_counts: [u64; 5],
    terminal: Option<Py<PyAny>>,
    cached_tokens: Option<Py<PyAny>>,
    failure: Option<Py<PyAny>>,
    failed: bool,
    started: f64,
    network_ms: Option<i64>,
    headers_ms: Option<i64>,
    status: Option<i32>,
}
impl ProviderLedger {
    fn closure(&mut self, py: Python<'_>, id: Option<usize>) -> PyResult<&mut Closure> {
        match id {
            None => Ok(&mut self.network),
            Some(i) => {
                self.streams.get_mut(i).map(|s| &mut s.closure).ok_or_else(|| provider_err(py, "protocol"))
            }
        }
    }
    fn decode(&mut self, py: Python<'_>, chunk: &Bound<'_, PyBytes>, last: bool) -> PyResult<()> {
        if self.failed {
            return Err(provider_err(py, "protocol"));
        }
        let decoder = self.decoder.as_ref().ok_or_else(|| provider_err(py, "protocol"))?;
        let result = decoder.call_method1(py, "feed", (chunk, last))?.into_bound(py);
        if !result.is_none() {
            let data = py.import("json")?.call_method1("loads", (result.get_item(1)?,))?;
            let sdk = py.import(SDK)?;
            if !result.get_item(0)?.is_truthy()? {
                let kw = PyDict::new(py);
                kw.set_item("provider_event", data)?;
                let e = sdk.getattr("CodexProviderError")?.call(("protocol",), Some(&kw))?;
                self.failure = Some(e.getattr("diagnostic")?.unbind());
                return Err(PyErr::from_value(e));
            }
            let receipt = sdk.getattr("RawUsageAttestation")?.call_method1("read", (data,))?;
            self.terminal = Some(receipt.get_item(0)?.unbind());
            self.cached_tokens = receipt.get_item(1)?.extract()?;
        }
        if last && self.terminal.is_none() {
            return Err(provider_err(py, "protocol"));
        }
        Ok(())
    }
}
#[pymethods]
impl ProviderLedger {
    #[getter]
    fn terminal(&self, py: Python<'_>) -> Option<Py<PyAny>> {
        self.terminal.as_ref().map(|x| x.clone_ref(py))
    }
    #[getter]
    fn cached_tokens(&self, py: Python<'_>) -> Option<Py<PyAny>> {
        self.cached_tokens.as_ref().map(|x| x.clone_ref(py))
    }
    #[getter]
    fn failure(&self, py: Python<'_>) -> Option<Py<PyAny>> {
        self.failure.as_ref().map(|x| x.clone_ref(py))
    }
    #[new]
    fn new(max_request: usize, max_response: usize, started: f64) -> Self {
        Self { max_request, max_response, started, ..Self::default() }
    }
    #[staticmethod]
    fn standalone(py: Python<'_>) -> PyResult<Self> {
        let mut ledger = Self::new(0, usize::MAX, 0.);
        ledger.headers(py, 0., 200, true, &py.None().into_bound(py))?;
        Ok(ledger)
    }
    fn feed(&mut self, py: Python<'_>, chunk: &Bound<'_, PyBytes>) -> PyResult<()> {
        self.receive(py, 0, chunk, false)?;
        Ok(())
    }
    fn finish(&mut self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        self.receive(py, 0, &PyBytes::new(py, b""), true)?;
        self.terminal.as_ref().map(|t| t.clone_ref(py)).ok_or_else(|| provider_err(py, "protocol"))
    }
    fn request(&mut self, py: Python<'_>, path: &str, size: usize) -> PyResult<(bool, Option<usize>)> {
        self.check_size(py, size)?;
        if path.ends_with("/responses/input_tokens") {
            self.local_count_requests += 1;
            return Ok((false, Some((size + 256).min(2_000_000))));
        }
        let model = path.ends_with("/responses");
        if model {
            self.model_requests += 1;
            if self.model_requests != 1 {
                return Err(provider_err(py, "protocol"));
            }
        }
        Ok((model, None))
    }
    fn check_size(&self, py: Python<'_>, size: usize) -> PyResult<()> {
        if size > self.max_request {
            return Err(provider_err(py, "request_too_large"));
        }
        Ok(())
    }
    fn dispatched(&mut self, now: f64) {
        self.network_ms = Some(((now - self.started) * 1000.).round_ties_even() as i64)
    }
    fn headers(
        &mut self,
        py: Python<'_>,
        now: f64,
        status: i32,
        model: bool,
        declared: &Obj<'_>,
    ) -> PyResult<usize> {
        self.headers_ms = Some(((now - self.started) * 1000.).round_ties_even() as i64);
        self.status = Some(status);
        if !declared.is_none() {
            let n = py.get_type::<PyInt>().call1((declared,)).map_err(|_| provider_err(py, "protocol"))?;
            if n.gt(self.max_response)? {
                return Err(provider_err(py, "response_too_large"));
            }
        }
        // Some valid SSE responses omit Content-Type. Only the decoder may attest usage.
        let attest = model && (200..300).contains(&status);
        if attest {
            if self.streams.iter().any(|s| s.attest) {
                return Err(provider_err(py, "protocol"));
            }
            self.decoder = Some(
                py.import("eva.adapters.local_tokenizer")?
                    .call_method0("native_text")?
                    .call_method0("ProviderStream")?
                    .unbind(),
            )
        }
        self.streams.push(Stream { attest, ..Stream::default() });
        Ok(self.streams.len() - 1)
    }
    fn receive(
        &mut self,
        py: Python<'_>,
        id: usize,
        chunk: &Bound<'_, PyBytes>,
        last: bool,
    ) -> PyResult<bool> {
        let body = self.streams.get_mut(id).ok_or_else(|| provider_err(py, "protocol"))?;
        if !last {
            self.chunks += 1;
            self.bytes += chunk.as_bytes().len();
            body.received += chunk.as_bytes().len();
            if body.received > self.max_response {
                return Ok(false);
            }
        }
        if body.attest {
            if let Err(e) = self.decode(py, chunk, last) {
                self.failed = true;
                self.terminal = None;
                self.cached_tokens = None;
                if e.is_instance_of::<PyValueError>(py)
                    || e.is_instance_of::<PyTypeError>(py)
                    || e.is_instance_of::<PyRecursionError>(py)
                {
                    return Err(provider_err(py, "protocol"));
                }
                return Err(e);
            }
        }
        Ok(true)
    }
    fn begin_close(&mut self, py: Python<'_>, id: Option<usize>) -> PyResult<()> {
        self.closure(py, id)?.pending += 1;
        Ok(())
    }
    fn end_close(&mut self, py: Python<'_>, id: Option<usize>, success: bool) -> PyResult<()> {
        let close = self.closure(py, id)?;
        close.pending = close.pending.checked_sub(1).ok_or_else(|| provider_err(py, "protocol"))?;
        close.success |= success;
        close.failed |= !success;
        // A cancelled SSE response can leave almost the entire byte budget in
        // a fragmented line. Retain only its counters once the body closes.
        if close.closed() && id.is_some_and(|i| self.streams[i].attest) {
            if let Some(decoder) = self.decoder.take() {
                self.closed_counts = decoder.bind(py).call_method0("counts")?.extract()?;
            }
        }
        Ok(())
    }
    #[getter]
    fn local_stream_closed(&self) -> Option<bool> {
        (self.provider_scope_closed
            && self.network.closed()
            && !self.streams.is_empty()
            && self.streams.iter().all(|body| body.closure.closed()))
        .then_some(true)
    }
    fn consume_attestation(&mut self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        let Some(t) = self.terminal.as_ref().filter(|_| !self.consumed && self.model_requests == 1) else {
            return Err(provider_err(py, "protocol"));
        };
        self.consumed = true;
        Ok(t.clone_ref(py))
    }
    #[getter]
    fn event_counts<'p>(&self, py: Python<'p>) -> PyResult<Bound<'p, PyDict>> {
        let counts: [u64; 5] = match &self.decoder {
            Some(decoder) => decoder.bind(py).call_method0("counts")?.extract()?,
            None => self.closed_counts,
        };
        let out = PyDict::new(py);
        for (k, v) in
            ["sse_events", "text_deltas", "tool_argument_deltas", "reasoning_deltas", "completed_events"]
                .into_iter()
                .zip(counts)
        {
            out.set_item(k, v)?
        }
        Ok(out)
    }
    fn observation<'p>(&self, py: Python<'p>, measurement: &Obj<'p>) -> PyResult<Bound<'p, PyDict>> {
        let out = self.event_counts(py)?;
        if !measurement.is_none() {
            if let Some(t) = &self.terminal {
                let t = t.bind(py);
                measurement.call_method1(
                    "usage",
                    (
                        t.getattr("input_tokens")?,
                        t.getattr("output_tokens")?,
                        self.cached_tokens.as_ref().map(|x| x.bind(py)),
                    ),
                )?;
            } else {
                let fields = measurement.getattr("fields")?;
                for k in ["input_tokens", "output_tokens", "cached_input_tokens"] {
                    fields.set_item(k, py.None())?
                }
            }
            out.call_method1("update", (measurement.call_method0("observation")?,))?;
        }
        out.set_item("network_started_ms", self.network_ms)?;
        out.set_item("headers_received_ms", self.headers_ms)?;
        out.set_item("response_status", self.status)?;
        out.set_item("received_bytes", self.bytes)?;
        out.set_item("received_chunks", self.chunks)?;
        if let Some(f) = &self.failure {
            if !f.is_none(py) {
                out.set_item("provider_failure", f.bind(py).call_method0("copy")?)?
            }
        }
        Ok(out)
    }
}

fn safe_identifier(s: &str, max: usize, module: bool) -> bool {
    !s.is_empty()
        && s.len() <= max
        && s.bytes().enumerate().all(|(i, b)| {
            b == b'_' || b.is_ascii_alphabetic() || i > 0 && (b.is_ascii_digit() || module && b == b'.')
        })
}
fn cause<'p>(e: &Obj<'p>) -> PyResult<Obj<'p>> {
    let direct = e.getattr("__cause__")?;
    if direct.is_truthy()? {
        Ok(direct)
    } else {
        e.getattr("__context__")
    }
}
#[pyfunction]
fn provider_failure_origin<'p>(py: Python<'p>, error: &Obj<'p>) -> PyResult<Bound<'p, PyList>> {
    let records = PyList::empty(py);
    let groups = py.import("builtins")?.getattr("BaseExceptionGroup")?;
    let mut pending = VecDeque::from([(error.clone(), 0u8)]);
    let mut seen = HashSet::new();
    while let Some((e, depth)) = pending.pop_front() {
        if records.len() == 16 {
            break;
        }
        if depth > 8 || !seen.insert(e.as_ptr()) {
            continue;
        }
        let name = e.get_type().getattr("__name__")?.extract::<String>().unwrap_or_default();
        let mut frames = VecDeque::with_capacity(4);
        let mut trace = e.getattr("__traceback__")?;
        for _ in 0..128 {
            if trace.is_none() {
                break;
            }
            let frame = trace.getattr("tb_frame")?;
            let module = frame
                .getattr("f_globals")?
                .call_method1("get", ("__name__",))?
                .extract::<String>()
                .unwrap_or_default();
            let func = frame.getattr("f_code")?.getattr("co_name")?.extract::<String>().unwrap_or_default();
            if safe_identifier(&module, 120, true) && safe_identifier(&func, 80, false) {
                let item = PyDict::new(py);
                item.set_item("module", module)?;
                item.set_item("function", func)?;
                item.set_item("line", trace.getattr("tb_lineno")?)?;
                if frames.len() == 4 {
                    frames.pop_front();
                }
                frames.push_back(item);
            }
            trace = trace.getattr("tb_next")?;
        }
        let row = PyDict::new(py);
        row.set_item(
            "type",
            if safe_identifier(&name, 80, false) { name.as_str() } else { "UnknownError" },
        )?;
        row.set_item("depth", depth)?;
        row.set_item("locations", PyList::new(py, frames)?)?;
        records.append(row)?;
        if e.is_instance(&groups)? {
            for child in e.getattr("exceptions")?.try_iter()?.take(16) {
                pending.push_back((child?, depth + 1))
            }
        }
        let next = cause(&e)?;
        if !next.is_none() {
            pending.push_back((next, depth + 1))
        }
    }
    Ok(records)
}
#[pyfunction]
fn provider_sanitized<'p>(py: Python<'p>, original: &Obj<'p>) -> PyResult<Obj<'p>> {
    let sdk = py.import(SDK)?;
    let http = sdk.getattr("httpx2")?;
    let kind = sdk.getattr("CodexProviderError")?;
    let builtins = py.import("builtins")?;
    let mut seen = HashSet::new();
    let mut e = original.clone();
    let category = loop {
        if e.is_none() || !seen.insert(e.as_ptr()) {
            e = original.clone();
            break "protocol";
        }
        if e.is_instance(&kind)? {
            return Ok(e);
        }
        let status = optional(&e, "status_code")?;
        if status.eq(401)? || status.eq(403)? {
            break "credentials_rejected";
        }
        if status.eq(429)? {
            break "rate_limited";
        }
        if status.eq(408)? || status.is_exact_instance_of::<PyInt>() && status.ge(500)? && status.le(599)? {
            break "unavailable";
        }
        if status.is_exact_instance_of::<PyInt>()
            || e.is_instance(&py.import("pydantic_ai")?.getattr("UnexpectedModelBehavior")?)?
            || e.is_instance(&http.getattr("ProtocolError")?)?
        {
            break "protocol";
        }
        if e.is_instance(&http.getattr("TimeoutException")?)?
            || e.is_instance(&http.getattr("TransportError")?)?
            || e.is_instance(&builtins.getattr("TimeoutError")?)?
            || e.is_instance(&builtins.getattr("ConnectionError")?)?
        {
            break "unavailable";
        }
        e = cause(&e)?;
    };
    let kw = PyDict::new(py);
    kw.set_item("http_error", e)?;
    kind.call((category,), Some(&kw))
}

/// A terminal usage attestation may be consumed only once, including when
/// validation fails after consumption. Keep no journal or provider references.
#[pyclass(module = "eva_dialogue_rs")]
struct ProviderAttempt {
    first: bool,
    receipt: bool,
    consumed: bool,
    raw: Option<Py<PyAny>>,
}
fn usage<'p>(py: Python<'p>, source: &Obj<'p>, measured: bool, action: bool) -> PyResult<Obj<'p>> {
    let mode = if measured { "measured" } else { "partial" };
    py.import(CONVERSATION)?.call_method1(
        "ConversationModelUsage",
        (mode, 1, u8::from(action), source.getattr("input_tokens")?, source.getattr("output_tokens")?),
    )
}
#[pymethods]
impl ProviderAttempt {
    #[getter]
    fn raw(&self, py: Python<'_>) -> Option<Py<PyAny>> {
        self.raw.as_ref().map(|x| x.clone_ref(py))
    }
    #[new]
    fn new(index: usize, receipt: bool) -> Self {
        Self { first: index == 0, receipt, consumed: false, raw: None }
    }
    #[staticmethod]
    fn phase<'p>(
        py: Python<'p>,
        reported: &Obj<'p>,
        text: &Obj<'p>,
        action: &Obj<'p>,
        first: Option<i64>,
        elapsed: f64,
    ) -> PyResult<(Obj<'p>, Obj<'p>, Obj<'p>, Obj<'p>)> {
        if !reported.getattr("requests")?.eq(1)? {
            return Err(invalid(py, "conversation provider request count is invalid"));
        }
        let result = usage(py, reported, true, !action.is_none())?;
        let completed = ((elapsed * 1000.).round_ties_even() as i64).max(0);
        let start = if first.is_none() && text.is_truthy()? { Some(completed) } else { first };
        let timing =
            py.import(CONVERSATION)?.call_method1("ConversationModelTiming", (start, completed))?;
        Ok((text.clone(), action.clone(), result, timing))
    }
    fn capture(&mut self, py: Python<'_>, session: &Obj<'_>) -> PyResult<()> {
        if self.consumed {
            return Err(provider_err(py, "protocol"));
        }
        self.consumed = true;
        self.raw = Some(session.call_method0("consume_raw_usage")?.unbind());
        Ok(())
    }
    fn verify(&self, py: Python<'_>, reported: &Obj<'_>) -> PyResult<()> {
        let raw = self.raw.as_ref().ok_or_else(|| provider_err(py, "protocol"))?.bind(py);
        if !reported.getattr("measurement")?.eq("measured")?
            || !reported.getattr("input_tokens")?.eq(raw.getattr("input_tokens")?)?
            || !reported.getattr("output_tokens")?.eq(raw.getattr("output_tokens")?)?
        {
            return Err(invalid(py, "conversation provider usage attestation differs"));
        }
        Ok(())
    }
    fn failure_usage<'p>(
        &mut self,
        py: Python<'p>,
        error: &Obj<'p>,
        session: &Obj<'p>,
    ) -> PyResult<Obj<'p>> {
        let reported = optional(error, "model_usage")?;
        if !reported.is_none() {
            return Ok(reported);
        }
        if !session.is_none() && !self.consumed {
            if let Err(e) = self.capture(py, session) {
                if !e.is_instance(py, &py.import(SDK)?.getattr("CodexProviderError")?) {
                    return Err(e);
                }
            }
        }
        if let Some(raw) = &self.raw {
            return usage(py, raw.bind(py), false, false);
        }
        py.import(CONVERSATION)?.getattr("ConversationModelUsage")?.call_method0("unmeasured")
    }
    fn retry_empty(
        &self,
        py: Python<'_>,
        error: &Obj<'_>,
        session: &Obj<'_>,
        stream: &Obj<'_>,
    ) -> PyResult<bool> {
        if !self.first
            || stream.getattr("started")?.is_truthy()?
            || (session.is_none() && !self.receipt && !stream.getattr("thinking")?.is_truthy()?)
        {
            return Ok(false);
        }
        let module = py.import(CONVERSATION)?;
        Ok(error.is_instance(&module.getattr("ConversationModelError")?)?
            && error
                .getattr("__cause__")?
                .is_instance(&py.import("pydantic_ai")?.getattr("UnexpectedModelBehavior")?)?)
    }
    /// A retry on unavailability is allowed only before the first published content.
    fn provider_failure<'p>(
        &self,
        py: Python<'p>,
        category: &str,
        started: bool,
    ) -> PyResult<Option<Obj<'p>>> {
        let (kind, message) = match category {
            "unavailable" if self.first && !started => return Ok(None),
            "unavailable" => ("_ProviderUnavailable", "conversation provider is unavailable"),
            "deadline" => ("ConversationModelDeadlineExceeded", "conversation provider deadline exceeded"),
            "rate_limited" => ("ConversationModelRateLimited", "conversation provider rate limited"),
            "credentials_rejected" => ("ConversationModelError", "conversation credentials were rejected"),
            _ => ("ConversationModelError", "conversation provider returned an invalid response"),
        };
        let module = if category == "rate_limited" { "eva.adapters.model.contracts" } else { CONVERSATION };
        Ok(Some(py.import(module)?.call_method1(kind, (message,))?))
    }
}

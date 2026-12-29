//! Physical evidence for the isolated component evaluator. No process starts,
//! provider calls or writes here. Native decisions run under the host ledger lock.
use super::Obj;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PyList, PyString};
use std::collections::{BTreeMap, HashMap, HashSet};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<ComponentObserver>()?;
    m.add_function(wrap_pyfunction!(component_observe, m)?)?;
    m.add_function(wrap_pyfunction!(component_executions, m)?)?;
    m.add_function(wrap_pyfunction!(component_command, m)?)?;
    m.add_function(wrap_pyfunction!(component_usage, m)?)?;
    m.add_function(wrap_pyfunction!(component_budget, m)?)?;
    m.add_function(wrap_pyfunction!(component_cleanup, m)?)?;
    m.add_function(wrap_pyfunction!(component_launch, m)?)?;
    m.add_function(wrap_pyfunction!(component_settings, m)?)?;
    m.add_function(wrap_pyfunction!(component_check, m)?)?;
    m.add_function(wrap_pyfunction!(component_sse, m)?)
}

fn get<'p>(d: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    d.call_method1("get", (key,))
}
fn literal(v: &Obj<'_>, expected: bool) -> bool {
    v.is(PyBool::new(v.py(), expected))
}
fn fail<T>(error: &Obj<'_>, reason: &str) -> PyResult<T> {
    Err(PyErr::from_value(error.call1((reason,))?))
}
fn ascii_name(s: &str) -> bool {
    s.starts_with(|c: char| c.is_ascii_alphanumeric())
        && s.bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"_.-".contains(&c))
}

#[pyfunction]
fn component_command(words: Vec<String>) -> bool {
    let args: Vec<_> = words.iter().map(String::as_str).collect();
    let args = args
        .strip_prefix(&["cd", "/workspace", "&&"])
        .unwrap_or(&args);
    let ["python" | "python3" | "/usr/local/bin/python" | "/usr/local/bin/python3", "main.py" | "./main.py" | "/workspace/main.py", tail @ ..] =
        args
    else {
        return false;
    };
    let mut seen = HashSet::new();
    tail.chunks(2).all(|pair| {
        let [op @ ("<" | ">"), path] = pair else {
            return false;
        };
        let name = path.strip_prefix("/workspace/").unwrap_or(path);
        seen.insert(*op) && name != "main.py" && ascii_name(name)
    })
}

fn result_text(receipt: &Obj<'_>) -> PyResult<Option<String>> {
    let out = get(receipt, "output")?;
    if !out.is_instance_of::<PyDict>()
        || !get(&out, "status")?.eq("verified")?
        || !get(&out, "workspace")?.eq("/workspace")?
    {
        return Ok(None);
    }
    let result = get(&out, "programming_result")?;
    if !result.is_instance_of::<PyDict>() || !literal(&get(&result, "isError")?, false) {
        return Ok(None);
    }
    let content = get(&result, "content")?;
    if !content.is_instance_of::<PyList>() || content.len()? != 1 {
        return Ok(None);
    }
    let first = content.get_item(0)?;
    if !first.is_instance_of::<PyDict>() || !get(&first, "type")?.eq("text")? {
        return Ok(None);
    }
    Ok(get(&first, "text")?.extract().ok())
}

struct Pending {
    start: Py<PyDict>,
    digest: Option<String>,
    writes: Vec<i64>,
}

#[pyclass(module = "eva_dialogue_rs")]
struct ComponentObserver {
    #[pyo3(get)]
    rows: Py<PyList>,
    scope: Option<(String, String, String)>,
    content: Option<String>,
    writes: Vec<i64>,
    pending: HashMap<i64, Pending>,
    uncertain: bool,
    canonical: Py<PyAny>,
    direct: Py<PyAny>,
}

#[pyfunction]
fn component_observe(py: Python<'_>, canonical: Py<PyAny>, direct: Py<PyAny>) -> ComponentObserver {
    ComponentObserver {
        rows: PyList::empty(py).unbind(),
        scope: None,
        content: None,
        writes: Vec::new(),
        pending: HashMap::new(),
        uncertain: false,
        canonical,
        direct,
    }
}

impl ComponentObserver {
    fn invalidate(&mut self, uncertain: bool) {
        self.content = None;
        self.writes.clear();
        for start in self.pending.values_mut() {
            start.digest = None;
        }
        self.uncertain |= uncertain;
    }
}

#[pymethods]
impl ComponentObserver {
    fn observe<'p>(
        &mut self,
        py: Python<'p>,
        receipt: &Obj<'p>,
        identity: &Obj<'p>,
        step_index: i64,
        session_key: &Obj<'p>,
        workspace_key: &Obj<'p>,
    ) -> PyResult<Bound<'p, PyDict>> {
        let row = PyDict::new(py);
        let copy = py.import("copy")?.getattr("deepcopy")?;
        row.set_item("identity", copy.call1((identity,))?)?;
        row.set_item("receipt", copy.call1((receipt,))?)?;
        row.set_item("step_index", step_index)?;
        row.set_item("native_program_source_sha256", py.None())?;
        self.rows.bind(py).append(&row)?;
        if !session_key.is_truthy()? || !workspace_key.is_truthy()? {
            return Ok(row);
        }
        row.set_item("programming_session_key", session_key)?;
        row.set_item("workspace_key", workspace_key)?;
        let scope = (
            self.canonical.bind(py).call1((identity,))?.extract()?,
            session_key.extract()?,
            workspace_key.extract()?,
        );
        if self.scope.as_ref() != Some(&scope) {
            self.scope = Some(scope);
            self.pending.clear();
            self.invalidate(false);
            self.uncertain = false;
        }
        let call = get(receipt, "call")?;
        if call.is_none() {
            return Ok(row);
        }
        let name = get(&call, "name")?;
        let args = call.call_method1("get", ("arguments", PyDict::new(py)))?;
        let tool = if name.eq("use_programming_tool")? {
            get(&args, "tool_name")?
        } else {
            py.None().into_bound(py)
        };
        let args = if tool.is_truthy()? {
            match py
                .import("json")?
                .call_method1("loads", (get(&args, "arguments_json")?,))
            {
                Ok(v) => v,
                Err(e)
                    if e.is_instance_of::<pyo3::exceptions::PyValueError>(py)
                        || e.is_instance_of::<pyo3::exceptions::PyTypeError>(py) =>
                {
                    self.invalidate(true);
                    return Ok(row);
                }
                Err(e) => return Err(e),
            }
        } else {
            args
        };
        if !args.is_instance_of::<PyDict>() {
            self.invalidate(false);
            return Ok(row);
        }
        let text = result_text(receipt)?.unwrap_or_default();
        let lines: Vec<String> = PyString::new(py, &text)
            .call_method0("splitlines")?
            .extract()?;
        let first = lines.first().map_or("", |v| v.trim());
        let last = lines.last().map_or("", |v| v.trim());
        let re = py.import("re")?.getattr("fullmatch")?;
        if name.eq("write_programming_file")? || tool.eq("write_file")? {
            let previous = self.content.take();
            let writes = std::mem::take(&mut self.writes);
            self.invalidate(false);
            if self.uncertain
                || !self.pending.is_empty()
                || !get(&args, "path")?.eq("/workspace/main.py")?
            {
                return Ok(row);
            }
            let content = get(&args, "content")?;
            let Ok(value) = content.extract::<&str>() else {
                return Ok(row);
            };
            let mode = args.call_method1("get", ("mode", "rewrite"))?;
            if mode.eq("rewrite")?
                && !re
                    .call1((
                        r"Successfully wrote to /workspace/main[.]py \(\d+ lines\)",
                        first,
                    ))?
                    .is_none()
            {
                self.content = Some(value.to_owned());
                self.writes.push(step_index);
            } else if mode.eq("append")?
                && !re
                    .call1((
                        r"Successfully appended to /workspace/main[.]py \(\d+ lines\)",
                        first,
                    ))?
                    .is_none()
            {
                if let Some(mut old) = previous {
                    old.push_str(value);
                    self.content = Some(old);
                    self.writes = writes;
                    self.writes.push(step_index);
                }
            }
        } else if name.eq("start_programming_process")? || tool.eq("start_process")? {
            let start = re.call1((
                r"Process started with PID ([1-9]\d*) \(shell: /bin/(?:bash|sh)\)",
                first,
            ))?;
            let digest = match self.content.take() {
                Some(src)
                    if self.pending.is_empty()
                        && !self.uncertain
                        && self
                            .direct
                            .bind(py)
                            .call1((get(&args, "command")?,))?
                            .is_truthy()? =>
                {
                    let bytes = pyo3::types::PyBytes::new(py, src.as_bytes());
                    Some(
                        py.import("hashlib")?
                            .call_method1("sha256", (bytes,))?
                            .call_method0("hexdigest")?
                            .extract()?,
                    )
                }
                _ => None,
            };
            let writes = std::mem::take(&mut self.writes);
            if !self.pending.is_empty() {
                self.invalidate(false);
            }
            if !start.is_none() {
                let pid = py
                    .import("builtins")?
                    .call_method1("int", (start.get_item(1)?,))?
                    .extract()?;
                if !self.pending.contains_key(&pid) {
                    self.pending.insert(
                        pid,
                        Pending {
                            start: row.clone().unbind(),
                            digest,
                            writes,
                        },
                    );
                    return Ok(row);
                }
            }
            self.invalidate(true);
        } else if tool.eq("read_process_output")? {
            let raw = get(&args, "pid")?;
            if !raw.is_exact_instance_of::<PyInt>() {
                return Ok(row);
            }
            let Ok(pid) = raw.extract::<i64>() else {
                return Ok(row);
            };
            if !self.pending.contains_key(&pid)
                || re
                    .call1((r"\[Reading \d+ new lines \(total: \d+ lines\)\]", first))?
                    .is_none()
                || lines
                    .iter()
                    .filter(|l| l.contains("Process completed with exit code "))
                    .count()
                    != 1
            {
                return Ok(row);
            }
            let end = re.call1((
                r"✅ Process completed with exit code (-?\d+) \(runtime: \d+(?:\.\d+)?s\)",
                last,
            ))?;
            if !end.is_none() {
                if let Some(Pending {
                    start,
                    digest: Some(hash),
                    writes,
                }) = self.pending.remove(&pid)
                {
                    let start = start.bind(py);
                    start.set_item("native_program_source_sha256", hash)?;
                    start.set_item("native_program_write_steps", writes)?;
                    start.set_item("native_program_pid", pid)?;
                    start.set_item("native_program_exit_step_index", step_index)?;
                    start.set_item(
                        "native_program_exit_code",
                        py.import("builtins")?
                            .call_method1("int", (end.get_item(1)?,))?,
                    )?;
                }
            }
        } else if tool.is_truthy()?
            && !matches!(
                tool.extract::<&str>().ok(),
                Some(
                    "read_file"
                        | "read_multiple_files"
                        | "list_directory"
                        | "get_file_info"
                        | "list_processes"
                        | "list_sessions"
                )
            )
        {
            self.invalidate(true);
        }
        Ok(row)
    }
}

#[pyfunction]
fn component_executions<'p>(
    py: Python<'p>,
    raw: &Obj<'p>,
    digest: &Obj<'p>,
    canonical: &Obj<'p>,
    direct: Py<PyAny>,
) -> PyResult<Bound<'p, PyList>> {
    let output = PyList::empty(py);
    if digest.is_none() {
        return Ok(output);
    }
    let mut observer = component_observe(py, canonical.clone().unbind(), direct);
    let mut actual = BTreeMap::new();
    for row in raw.get_item("action_receipts")?.try_iter()? {
        let row = row?;
        let step = row.get_item("step_index")?;
        if !step.is_exact_instance_of::<PyInt>() {
            return Ok(output);
        }
        let Ok(step) = step.extract::<i64>() else {
            return Ok(output);
        };
        if actual
            .last_key_value()
            .is_some_and(|(&prior, _)| prior >= step)
            || get(&row, "identity")?.ne(raw.get_item("identity")?)?
        {
            return Ok(output);
        }
        let session = get(&row, "programming_session_key")?;
        let workspace = get(&row, "workspace_key")?;
        if session.is_truthy()?
            && (session.ne(raw.get_item("programming_session_key")?)?
                || workspace.ne(raw.get_item("workspace_key")?)?)
        {
            return Ok(output);
        }
        observer.observe(
            py,
            &row.get_item("receipt")?,
            &row.get_item("identity")?,
            step,
            &session,
            &workspace,
        )?;
        actual.insert(step, row);
    }
    'rows: for row in observer.rows.bind(py).iter() {
        if row.get_item("native_program_source_sha256")?.ne(digest)? {
            continue;
        }
        let step = row.get_item("step_index")?.extract::<i64>()?;
        let Some(saved) = actual.get(&step) else {
            continue;
        };
        for key in [
            "native_program_source_sha256",
            "native_program_write_steps",
            "native_program_pid",
            "native_program_exit_step_index",
            "native_program_exit_code",
        ] {
            if get(&row, key)?.ne(get(saved, key)?)? {
                continue 'rows;
            }
        }
        let item = PyDict::new(py);
        let receipt = row.get_item("receipt")?;
        let exit_index = row
            .get_item("native_program_exit_step_index")?
            .extract::<i64>()?;
        let Some(exit) = actual.get(&exit_index) else {
            continue;
        };
        let exit = exit.get_item("receipt")?;
        let writes = PyList::empty(py);
        for id in row
            .get_item("native_program_write_steps")?
            .extract::<Vec<i64>>()?
        {
            let Some(write) = actual.get(&id) else {
                continue 'rows;
            };
            writes.append(canonical.call1((write.get_item("receipt")?,))?)?;
        }
        item.set_item("step_index", step)?;
        item.set_item("source_sha256", digest)?;
        item.set_item("action_name", receipt.get_item("call")?.get_item("name")?)?;
        item.set_item("receipt_sha256", canonical.call1((&receipt,))?)?;
        item.set_item("receipt", receipt)?;
        item.set_item("pid", row.get_item("native_program_pid")?)?;
        item.set_item("exit_code", row.get_item("native_program_exit_code")?)?;
        item.set_item("exit_step_index", exit_index)?;
        item.set_item("exit_receipt_sha256", canonical.call1((&exit,))?)?;
        item.set_item("exit_receipt", exit)?;
        item.set_item("write_receipt_sha256s", writes)?;
        output.append(item)?;
    }
    Ok(output)
}

#[pyfunction]
fn component_check<'p>(
    py: Python<'p>,
    report: &Obj<'p>,
    check_id: &Obj<'p>,
    digest: &str,
) -> PyResult<Bound<'p, PyDict>> {
    let result = report.get_item("result")?;
    let item = PyDict::new(py);
    item.set_item("check_id", check_id)?;
    item.set_item("program_sha256", report.get_item("source_sha256")?)?;
    item.set_item("stdin_sha256", report.get_item("input_sha256")?)?;
    item.set_item("receipt_sha256", digest)?;
    if get(&result, "stdout_truncated")?.is_truthy()?
        || get(&result, "stderr_truncated")?.is_truthy()?
        || get(&result, "cancelled")?.is_truthy()?
    {
        let actual = PyDict::new(py);
        for key in [
            "status",
            "stdout_truncated",
            "stderr_truncated",
            "cancelled",
            "timed_out",
        ] {
            if result.contains(key)? {
                actual.set_item(key, result.get_item(key)?)?;
            }
        }
        item.set_item("status", "incomplete")?;
        item.set_item("actual_report_sha256", digest)?;
        item.set_item("actual", actual)?;
    } else {
        for key in ["stdout", "stderr", "exit_code", "timed_out"] {
            item.set_item(key, result.get_item(key)?)?;
        }
    }
    Ok(item)
}

#[pyfunction]
fn component_cleanup(raw: &Obj<'_>, required: bool, error: &Obj<'_>) -> PyResult<bool> {
    let session = get(raw, "programming_session_key")?;
    let valid_session = session.is_instance_of::<PyString>() && session.is_truthy()?;
    if !required && !valid_session {
        return Ok(false);
    }
    let controls = if required {
        raw.get_item("control_receipts")?
    } else {
        get(raw, "control_receipts")?
    };
    if !required && controls.is_none() {
        return Ok(false);
    }
    let mut verified = false;
    let mut started = None;
    for control in controls.try_iter()? {
        let row = control?;
        if get(&row, "identity")?.ne(raw.get_item("identity")?)?
            || get(&row, "session_key")?.ne(&session)?
        {
            continue;
        }
        let kind = get(&row, "kind")?;
        if required && kind.eq("programming_finally")? {
            let value = row.get_item("started")?;
            if started.is_some() || !value.is_exact_instance_of::<PyBool>() {
                return fail(error, "original programming finally state unknown");
            }
            started = Some(value.is_truthy()?);
        }
        let result = get(&row, "result")?;
        if valid_session
            && result.is_instance_of::<PyDict>()
            && ((kind.eq("idle")? && literal(&get(&result, "idle")?, true))
                || (kind.eq("close")?
                    && ((result.len()? == 1 && literal(&get(&result, "closed")?, true))
                        || (get(&result, "status")?.eq("closed")?
                            && literal(&get(&result, "workspace_preserved")?, true)))))
        {
            verified = true;
        }
    }
    if required {
        if started.is_none() {
            return fail(error, "original programming finally state unknown");
        }
        if started == Some(true) && !verified {
            return fail(
                error,
                "started programming lacks original idle or close proof",
            );
        }
    }
    Ok(verified)
}

fn count(value: &Obj<'_>, error: &Obj<'_>, message: &str) -> PyResult<u64> {
    if value.is_exact_instance_of::<PyInt>() {
        if let Ok(n) = value.extract::<u64>() {
            return Ok(n);
        }
    }
    fail(error, message)
}

const BAD_USAGE: &str = "physical budget usage is incoherent";
fn tokens(usage: &Obj<'_>, error: &Obj<'_>) -> PyResult<(u64, u64)> {
    if !usage.is_instance_of::<PyDict>() || usage.len()? != 3 {
        return fail(error, BAD_USAGE);
    }
    let input = count(&get(usage, "input_tokens")?, error, BAD_USAGE)?;
    let output = count(&get(usage, "output_tokens")?, error, BAD_USAGE)?;
    let total = count(&get(usage, "total_tokens")?, error, BAD_USAGE)?;
    if input.checked_add(output) != Some(total) {
        return fail(error, BAD_USAGE);
    }
    Ok((input, output))
}

#[pyfunction]
fn component_usage<'p>(
    py: Python<'p>,
    raw: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<Bound<'p, PyDict>> {
    let rows = raw.get_item("physical_requests")?;
    if !rows.is_instance_of::<PyList>() {
        return fail(error, "physical usage incomplete");
    }
    let ids = PyList::empty(py);
    let mut seen = HashSet::new();
    let mut counts = BTreeMap::new();
    let (mut input, mut output) = (0u128, 0u128);
    for row in rows.try_iter()? {
        let row = row?;
        let usage = row.get_item("usage")?;
        if usage.is_none() {
            return fail(error, "physical usage incomplete");
        }
        let id = row.get_item("request_id")?.extract::<String>()?;
        if !seen.insert(id.clone()) {
            return fail(error, "physical request replay");
        }
        ids.append(id)?;
        let key = (
            row.get_item("role")?.extract::<String>()?,
            row.get_item("model")?.extract::<String>()?,
            row.get_item("reasoning_effort")?.extract::<String>()?,
        );
        *counts.entry(key).or_insert(0usize) += 1;
        let (i, o) = tokens(&usage, error)?;
        input += i as u128;
        output += o as u128;
    }
    let journal = raw.get_item("journal_usage")?;
    if ids.is_empty() {
        let msg = "empty physical export lacks original zero-request attestation";
        if !literal(&get(raw, "complete_physical_usage")?, true)
            || !literal(&get(raw, "original_journal_zero_requests_verified")?, true)
            || journal.get_item("measurement")?.ne("unmeasured")?
        {
            return fail(error, msg);
        }
        for k in [
            "model_attempts",
            "input_tokens",
            "output_tokens",
            "tool_calls",
        ] {
            if !journal.get_item(k)?.is_none() {
                return fail(error, msg);
            }
        }
    } else if journal.get_item("measurement")?.ne("measured")?
        || journal.get_item("model_attempts")?.ne(ids.len())?
        || journal.get_item("input_tokens")?.ne(input)?
        || journal.get_item("output_tokens")?.ne(output)?
    {
        return fail(
            error,
            "original model journal and physical transport usage differ",
        );
    }
    let roles = PyList::empty(py);
    for ((role, model, effort), attempts) in counts {
        let r = PyDict::new(py);
        r.set_item("role", role)?;
        r.set_item("model", model)?;
        r.set_item("reasoning_effort", effort)?;
        r.set_item("attempts", attempts)?;
        roles.append(r)?;
    }
    let out = PyDict::new(py);
    out.set_item("measurement", "measured")?;
    out.set_item("provider_attempts", ids.len())?;
    out.set_item("input_tokens", input)?;
    out.set_item("output_tokens", output)?;
    out.set_item("total_tokens", input + output)?;
    out.set_item("unknown_attempts", 0)?;
    out.set_item("request_ids", ids)?;
    out.set_item("roles", roles)?;
    Ok(out)
}

#[pyfunction]
fn component_budget<'p>(
    py: Python<'p>,
    state: &Obj<'p>,
    policy: &Obj<'p>,
    context: &Obj<'p>,
    grant: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>, u64, Bound<'p, PyDict>)> {
    let key = ["leg", "stage", "case_id"]
        .into_iter()
        .map(|k| context.get_item(k)?.extract::<String>())
        .collect::<PyResult<Vec<_>>>()?
        .join(":");
    if !state.get_item("started_cases")?.contains(key)? {
        return fail(error, "physical budget context precedes case admission");
    }
    let rows = state.get_item("requests")?;
    let mut unknown = 0usize;
    let (mut input, mut output, mut case_in, mut case_out, mut attempts) =
        (0u128, 0u128, 0u128, 0u128, 0u128);
    let case = context.get_item("case_id")?;
    let source = context.get_item("source_sha256")?;
    for row in rows.try_iter()? {
        let row = row?;
        let identity = row.get_item("identity")?;
        let own = identity.get_item("source_sha256")?.eq(&source)?
            && identity.get_item("case_id")?.eq(&case)?;
        if own {
            attempts += 1;
        }
        let usage = row.get_item("usage")?;
        if usage.is_none() {
            unknown += 1;
            continue;
        }
        let (i, o) = tokens(&usage, error)?;
        input += i as u128;
        output += o as u128;
        if own {
            case_in += i as u128;
            case_out += o as u128;
        }
    }
    let measured = unknown == 0;
    let remaining = policy
        .get_item("total_tokens")?
        .extract::<u128>()?
        .saturating_sub(input + output);
    let provider_limit = policy
        .get_item("total_provider_attempts")?
        .extract::<u128>()?;
    let case_limit = policy
        .get_item("case_provider_limits")?
        .get_item(case)?
        .extract::<u128>()?;
    let mut ceiling = case_limit
        .min(grant.getattr("maximum_model_runs")?.extract()?)
        .min(attempts + provider_limit.saturating_sub(rows.len()? as u128));
    if measured && remaining == 0 {
        ceiling = ceiling.min(attempts);
    }
    let tools = state.get_item("tools")?;
    let mut case_tools = 0u64;
    for tool in tools.try_iter()? {
        case_tools += u64::from(tool?.get_item("identity")?.eq(context)?);
    }
    let mut pending = 0u128;
    let mut reserved = false;
    for row in state.get_item("cleanup_reservations")?.try_iter()? {
        let row = row?;
        pending += row.get_item("remaining")?.extract::<u64>()? as u128;
        reserved |= row.get_item("identity")?.eq(context)?;
    }
    let space = if !measured || remaining == 0 {
        0
    } else {
        policy
            .get_item("total_tool_calls")?
            .extract::<u128>()?
            .saturating_sub(tools.len()? as u128 + pending + if reserved { 0 } else { 2 })
    };
    let namespace = py.import("types")?.getattr("SimpleNamespace")?;
    let limits = namespace.call0()?;
    for (key, n) in [
        ("maximum_model_runs", ceiling),
        ("maximum_completed_model_responses", ceiling),
        ("maximum_input_tokens", case_in + remaining),
        ("maximum_output_tokens", case_out + remaining),
        ("maximum_tool_calls", case_tools as u128 + space),
    ] {
        limits.setattr(key, n.min(grant.getattr(key)?.extract()?))?;
    }
    let actual = namespace.call0()?;
    let mode = if measured { "measured" } else { "unmeasured" };
    actual.setattr("measurement", mode)?;
    actual.setattr("model_attempts", attempts)?;
    actual.setattr("input_tokens", measured.then_some(case_in))?;
    actual.setattr("output_tokens", measured.then_some(case_out))?;
    let physical = PyDict::new(py);
    physical.set_item("measurement", mode)?;
    physical.set_item("case_provider_attempts", attempts)?;
    physical.set_item("case_provider_limit", case_limit)?;
    physical.set_item("shared_provider_attempts", rows.len()?)?;
    physical.set_item("shared_provider_limit", provider_limit)?;
    physical.set_item(
        "remaining_provider_attempts",
        measured.then_some(ceiling.saturating_sub(attempts)),
    )?;
    physical.set_item("shared_input_tokens", measured.then_some(input))?;
    physical.set_item("shared_output_tokens", measured.then_some(output))?;
    physical.set_item(
        "shared_remaining_combined_tokens",
        measured.then_some(remaining),
    )?;
    physical.set_item("shared_token_limit_kind", "combined_only")?;
    physical.set_item("shared_remaining_output_tokens", py.None())?;
    physical.set_item("physical_tools", tools.len()?)?;
    physical.set_item("cleanup_reserved", pending)?;
    physical.set_item("unknown_attempts", unknown)?;
    Ok((limits, actual, case_tools, physical))
}

#[pyfunction]
fn component_launch(actual: &Obj<'_>, plan: &Obj<'_>, error: &Obj<'_>) -> PyResult<()> {
    for (key, reason) in [
        ("image", "image/network changed"),
        ("networks", "image/network changed"),
        ("environment", "environment changed"),
        ("user", "runner config changed"),
        ("working_dir", "runner config changed"),
        ("command", "runner config changed"),
        ("entrypoint", "runner config changed"),
        ("mounts", "exact mount binding differs"),
    ] {
        if actual.get_item(key)?.ne(plan.get_item(key)?)? {
            return fail(error, reason);
        }
    }
    let health = actual.get_item("healthcheck")?;
    if !health.is_instance_of::<PyDict>() || get(&health, "Test")?.ne(vec!["NONE"])? {
        return fail(error, "unexpected healthcheck");
    }
    if !actual.get_item("readonly_rootfs")?.is_truthy()?
        || actual.get_item("cap_drop")?.ne(vec!["ALL"])?
        || actual
            .get_item("security_opt")?
            .ne(vec!["no-new-privileges:true"])?
        || actual.get_item("privileged")?.is_truthy()?
        || actual.get_item("ports")?.is_truthy()?
    {
        return fail(error, "container privilege changed");
    }
    Ok(())
}
fn digest(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || matches!(b, b'a'..=b'f'))
}
#[pyfunction]
fn component_settings(runtime: &Obj<'_>, inputs: &Obj<'_>, error: &Obj<'_>) -> PyResult<()> {
    let name = runtime
        .get_item("core_container")?
        .extract::<String>()
        .unwrap_or_default();
    if !ascii_name(&name) || name.len() > 128 {
        return fail(error, "fixed core container required");
    }
    let image = runtime
        .get_item("image_id")?
        .extract::<String>()
        .unwrap_or_default();
    if !image.strip_prefix("sha256:").is_some_and(digest) {
        return fail(error, "fixed runtime image required");
    }
    let hash = |v: &Obj<'_>| v.extract::<String>().is_ok_and(|s| digest(&s));
    if !hash(inputs)
        || !hash(&runtime.get_item("configuration_sha256")?)
        || !hash(&runtime.get_item("client_sha256")?)
    {
        return fail(error, "fixed host source hash required");
    }
    let src = runtime.get_item("source_hashes")?;
    let Ok(sources) = src.cast::<PyDict>() else {
        return fail(error, "fixed runtime sources required");
    };
    if sources.is_empty() {
        return fail(error, "fixed runtime sources required");
    }
    for (path, value) in sources.iter() {
        let path = path.extract::<String>().unwrap_or_default();
        if !path.ends_with(".py")
            || path.starts_with('/')
            || path.contains('\\')
            || path.split('/').any(|p| p == "..")
            || !hash(&value)
        {
            return fail(error, "unsafe runtime source manifest");
        }
    }
    let release = runtime.get_item("release")?;
    let keys = [
        "worker_profile_release_sha256",
        "model_profile_release_sha256",
        "worker_program_sha256",
        "engine_release_sha256",
        "output_schema_sha256",
    ];
    if !release.is_instance_of::<PyDict>() || release.len()? != keys.len() {
        return fail(error, "registered producer fields differ");
    }
    for key in keys {
        if !release.contains(key)? {
            return fail(error, "registered producer fields differ");
        }
        if !hash(&release.get_item(key)?) {
            return fail(error, "fixed factory release required");
        }
    }
    let caps = runtime.get_item("capability_ids")?;
    let mut seen = HashSet::new();
    if !caps.is_instance_of::<PyList>()
        || caps.len()? == 0
        || !caps.try_iter()?.all(|c| {
            c.and_then(|v| v.extract::<String>())
                .is_ok_and(|s| seen.insert(s))
        })
    {
        return fail(error, "fixed factory capabilities required");
    }
    let model = runtime.get_item("model_profile_id")?;
    if !model.is_instance_of::<PyString>() || !model.is_truthy()? {
        return fail(error, "fixed factory model required");
    }
    Ok(())
}

#[pyfunction]
fn component_sse<'p>(
    py: Python<'p>,
    chunk: &[u8],
    hosted: &Obj<'p>,
) -> PyResult<Bound<'p, pyo3::types::PyBytes>> {
    use pyo3::types::PyBytes;
    let loads = py.import("json")?.getattr("loads")?;
    let mut pos = 0;
    for line in chunk.split_inclusive(|&b| b == b'\n') {
        if !line.ends_with(b"\n") {
            break;
        }
        pos += line.len();
        if let Some(raw) = line.strip_prefix(b"data: ") {
            match loads.call1((PyBytes::new(py, raw),)) {
                Ok(event) if event.is_instance_of::<PyDict>() => {
                    let item = get(&event, "item")?;
                    if item.is_instance_of::<PyDict>()
                        && get(&item, "type")?.eq("web_search_call")?
                    {
                        let id = get(&item, "id")?;
                        if id.is_instance_of::<PyString>() {
                            hosted.call_method1("add", (id,))?;
                        }
                    }
                }
                Err(e) if !e.is_instance_of::<pyo3::exceptions::PyValueError>(py) => return Err(e),
                _ => {}
            }
        }
    }
    Ok(PyBytes::new(py, &chunk[pos..]))
}

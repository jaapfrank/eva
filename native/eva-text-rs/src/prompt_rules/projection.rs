//! Request-local presentation and admission. Preserve current reader authority
//! and the original evidence; never authorize from a historical summary.
use super::*;
use pyo3::types::{PyBytes, PyInt, PyTuple};
use sha2::{Digest, Sha256};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PromptCount>()?;
    m.add_function(wrap_pyfunction!(prompt_archive, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_cache_key, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_tool_free, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_receipt, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_views, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_finish, m)?)
}

// The same envelope is checked both when choosing history and at dispatch.
// Reuse the count only within that generate call. All authority checks and
// current budget comparisons still run. No prompt or digest survives it.
#[pyclass(module = "eva_text_rs")]
struct PromptCount {
    previous: Option<([u8; 32], usize, usize)>,
}
#[pymethods]
impl PromptCount {
    #[new]
    fn new() -> Self {
        Self { previous: None }
    }
    fn tokens(&mut self, raw: &Bound<'_, PyBytes>, tokenizer: &Obj<'_>, count: &Obj<'_>) -> PyResult<usize> {
        let digest: [u8; 32] = Sha256::digest(raw.as_bytes()).into();
        if let Some((prior, size, _)) = self.previous {
            if prior == digest {
                return Ok(size);
            }
        }
        let text = raw.call_method0("decode")?;
        let size = count.call1((tokenizer.call0()?, &text))?.extract::<usize>()?;
        self.previous = Some((digest, size, text.len()?));
        Ok(size)
    }

    // Measurements may read the last successful count, never seed admission.
    // Label names come from this allowlist; no text or digest leaves this call.
    fn sizes<'p>(
        &self,
        blocks: &Bound<'p, PyDict>,
        envelope: &Obj<'p>,
        tokenizer: &Obj<'p>,
        count: &Obj<'p>,
    ) -> PyResult<Bound<'p, PyDict>> {
        let py = blocks.py();
        let canonical = py.import(HOST)?.getattr("canonical_json_bytes")?;
        let totals = PyDict::new(py);
        let add = |name: &str, chars: usize, tokens: usize| -> PyResult<()> {
            let item = PyDict::new(py);
            item.set_item("chars", chars)?;
            item.set_item("local_tokens", tokens)?;
            totals.set_item(name, item)
        };
        let measure = |name: &str, text: Obj<'p>| -> PyResult<()> {
            add(name, text.len()?, count.call1((tokenizer, text))?.extract()?)
        };
        for name in ["fixed", "identity", "working_memory", "history", "memory", "devices", "task_policy"] {
            if let Some(value) = blocks.get_item(name)? {
                measure(name, value)?;
            }
        }
        measure("instructions", envelope.get_item("instructions")?)?;
        let descriptions = PyList::empty(py);
        let schemas = PyList::empty(py);
        for tool in envelope.get_item("tools")?.try_iter()? {
            let tool = tool?;
            descriptions.append(tool.call_method1("get", ("description", ""))?)?;
            schemas.append(tool.call_method1("get", ("parameters", PyDict::new(py)))?)?;
        }
        for (name, value) in [
            ("tool_descriptions", descriptions.into_any()),
            ("schemas", schemas.into_any()),
            ("input", envelope.get_item("input")?),
        ] {
            measure(name, canonical.call1((value,))?.call_method0("decode")?)?;
        }
        let raw = canonical.call1((envelope,))?;
        if let Some((prior, size, chars)) = self.previous {
            let digest: [u8; 32] = Sha256::digest(raw.cast::<PyBytes>()?.as_bytes()).into();
            if digest == prior {
                add("envelope", chars, size)?;
                return Ok(totals);
            }
        }
        measure("envelope", raw.call_method0("decode")?)?;
        Ok(totals)
    }
}

fn hex(value: &str) -> String {
    sha256_hex(value.as_bytes())
}
#[pyfunction]
fn prompt_cache_key(turn: &Obj<'_>) -> PyResult<String> {
    let project = turn.getattr("project_id")?;
    let key = format!(
        "{}\0{}\0{}\0{}",
        field(turn, "tenant_id")?,
        field(turn, "installation_id")?,
        field(turn, "principal_id")?,
        if project.is_truthy()? { text(&project)? } else { String::new() }
    );
    Ok(format!("eva-conversation-{}", &hex(&key)[..32]))
}
#[pyfunction]
fn prompt_tool_free(prompt: &Obj<'_>, instructions: &Obj<'_>) -> PyResult<String> {
    let valid = |item: &Obj<'_>, bound: usize| -> PyResult<bool> {
        Ok(item.is_instance_of::<PyString>()
            && item.call_method0("strip")?.is_truthy()?
            && item.call_method0("encode")?.len()? <= bound)
    };
    if !valid(prompt, 128 * 1024)? || !valid(instructions, 32 * 1024)? {
        return Err(PyValueError::new_err("tool-free conversation input is invalid"));
    }
    let seed = format!("{}\n{}", text(instructions)?, text(prompt)?);
    Ok(format!("eva-tool-free-{}", &hex(&seed)[..32]))
}
#[pyfunction]
fn prompt_receipt<'p>(model: &Obj<'p>, receipt: &Obj<'p>, ancestor: bool) -> PyResult<Obj<'p>> {
    let output = receipt.getattr("output")?;
    let mut view = receipt.getattr("model_output")?;
    if view.is_none() {
        return Ok(output);
    }
    let providers = receipt.py().import("eva.providers.receipt_policies")?;
    let name = receipt.getattr("call")?.getattr("name")?;
    if !providers.call_method1("retains_action_body", (&name,))?.is_truthy()? {
        return Ok(output);
    }
    if view.contains("ancestor_model_projection")? {
        let pair =
            model.call_method1("_ancestor_pair", (receipt, view.get_item("ancestor_model_projection")?))?;
        if ancestor {
            return pair.get_item(1);
        }
        view = view.call_method0("copy")?;
        view.del_item("ancestor_model_projection")?;
        if !view.is_truthy()? {
            return Ok(output);
        }
    }
    let policy = providers.call_method1("receipt_policy", (name,))?;
    if policy.is_none() {
        return Ok(output);
    }
    policy.call_method1("receipt_presentation", (receipt, view))
}

#[pyfunction]
fn prompt_views<'p>(
    model: &Obj<'p>,
    engine: &Obj<'p>,
    receipts: &Obj<'p>,
    literal: bool,
) -> PyResult<Obj<'p>> {
    let py = model.py();
    let mut ids = HashSet::new();
    let mut views = Vec::with_capacity(receipts.len()?);
    let kw = PyDict::new(py);
    for (i, item) in receipts.try_iter()?.enumerate() {
        let receipt = item?;
        ids.insert(field(&receipt.getattr("call")?, "call_id")?);
        kw.set_item("ancestor", i + 1 < receipts.len()?)?;
        let view = model.call_method("_receipt_presentation", (receipt,), Some(&kw))?;
        views.push(model.call_method1("_receipt_model_view", (view,))?);
    }
    let views = PyTuple::new(py, views)?;
    if ids.len() != views.len() {
        return Ok(views.into_any());
    }
    let host = py.import(HOST)?;
    engine.call_method1(
        "render_receipts",
        (
            receipts,
            views,
            literal,
            host.getattr("canonical_json_bytes")?,
            host.getattr("hashlib")?.getattr("sha256")?,
        ),
    )
}

fn reader_bound(manifest: &Obj<'_>, digest: &str, size: usize) -> PyResult<bool> {
    if !manifest.is_instance_of::<PyDict>()
        || !get(manifest, "contract")?.eq("EvaStoredConnectorResult/v1")?
        || !yes(&get(manifest, "stored_complete")?)
        || !no(&get(manifest, "external_state_verified")?)
        || !get(manifest, "sha256")?.eq(digest)?
        || !get(manifest, "byte_length")?.eq(size)?
    {
        return Ok(false);
    }
    let reader = get(manifest, "reader")?;
    if !reader.is_instance_of::<PyDict>() || !get(&reader, "action")?.eq("use_connector_tool")? {
        return Ok(false);
    }
    let Ok(tool) = get(&reader, "tool_id")?.extract::<String>() else {
        return Ok(false);
    };
    let Some((id, seal)) = tool.strip_prefix("eva-stored-result:").and_then(|v| v.split_once(':')) else {
        return Ok(false);
    };
    Ok(seal == digest
        && id.len() == 64
        && id.bytes().all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase()))
}

#[pyfunction]
fn prompt_archive(turn: &Obj<'_>, overview: &str, archive: &Obj<'_>, engine: &Obj<'_>) -> PyResult<String> {
    let Some((_, body)) = overview.split_once('\n') else {
        return Ok(overview.to_owned());
    };
    if archive.is_none() {
        return Ok(overview.to_owned());
    }
    let py = turn.py();
    let index = py.import("json")?.call_method1("loads", (body,))?;
    let checkpoint = get(&index, "saved_work_progress")?;
    let contract = get(&index, "contract")?;
    if !(contract.eq("EvaDeferredLocalReadsModelIndex/v1")?
        || contract.eq("EvaDeferredLocalReadsModelIndex/v2")?)
        || !checkpoint.is_instance_of::<PyDict>()
        || !get(&checkpoint, "call_id")?.is_instance_of::<PyString>()
        || !get(&checkpoint, "revision")?.get_type().is(&py.get_type::<PyInt>())
    {
        return Ok(overview.to_owned());
    }
    let canonical = py.import(HOST)?.getattr("canonical_json_bytes")?;
    let raw = canonical.call1((&index,))?;
    let manifest = archive.call1((turn, &index))?;
    let seal = sha256_hex(raw.cast::<PyBytes>()?.as_bytes());
    if !reader_bound(&manifest, &seal, raw.len()?)? {
        return Err(error(py, "historical context archive binding differs")?);
    }
    let compact = PyDict::new(py);
    for k in ["contract", "stored_complete", "sha256", "byte_length", "external_state_verified", "reader"] {
        compact.set_item(k, manifest.get_item(k)?)?;
    }
    let pages = PyList::empty(py);
    let mut omitted = 0usize;
    let history = index.call_method1("get", ("historical_discovery_reads", PyTuple::empty(py)))?;
    for (i, row) in history.try_iter()?.enumerate() {
        let row = row?;
        if !yes(&get(&row, "installed_source_history")?) {
            continue;
        }
        let result = row.get_item("receipt")?.get_item("operation_result")?;
        let start = get(&row.get_item("call")?.get_item("arguments")?, "start_line")?;
        let page = PyList::empty(py);
        page.append(i)?;
        page.append(result.get_item("path")?)?;
        if start.is_truthy()? {
            page.append(start)?;
        } else {
            page.append(1)?;
        }
        page.append(result.get_item("next_line")?)?;
        pages.append(page)?;
        while canonical.call1((&pages,))?.len()? > 2048 {
            pages.del_item(0)?;
            omitted += 1;
        }
    }
    if !pages.is_empty() {
        compact.set_item("installed_pages", &pages)?;
        compact.set_item("older_pages_omitted", omitted)?;
    }
    let prefix =
        engine.call_method1("receipt_navigation", (index, true, !pages.is_empty()))?.extract::<String>()?;
    let note = prefix + &canonical.call1((compact,))?.call_method0("decode")?.extract::<String>()?;
    Ok(if note.len() < overview.len() { note } else { overview.to_owned() })
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn prompt_finish<'p>(
    model: &Obj<'p>,
    response: &str,
    call: &Obj<'p>,
    available: &Obj<'p>,
    memory: bool,
    usages: &Obj<'p>,
    timings: &Obj<'p>,
    output: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = model.py();
    let host = py.import(HOST)?;
    if !call.is_none() {
        let name = call.getattr("name")?;
        if !available.contains(&name)? && !(memory && name.eq("search_personal_memory")?) {
            return Err(error(py, "conversation model requested an unavailable action")?);
        }
    }
    let stripped = response.trim();
    if stripped.is_empty() && call.is_none() {
        return Err(error(py, "conversation model returned no text or action")?);
    }
    let aggregate = |class: &str, sequence: &Obj<'p>| -> PyResult<Obj<'p>> {
        host.getattr(class)?
            .call_method1("aggregate", (py.import("builtins")?.getattr("tuple")?.call1((sequence,))?,))
    };
    let usage = aggregate("ConversationModelUsage", usages)?;
    let limits = PyDict::new(py);
    limits.set_item("maximum_model_attempts", 2 * usages.len()?)?;
    limits.set_item("output_tokens_limit", output)?;
    model.call_method("_enforce_reported_usage", (&usage,), Some(&limits))?;
    let kw = PyDict::new(py);
    kw.set_item("text", (!stripped.is_empty()).then_some(stripped))?;
    kw.set_item("provider", format!("chatgpt-codex:{}", field(model, "_model")?))?;
    kw.set_item("action_call", call)?;
    kw.set_item("text_phase", (!call.is_none() && !stripped.is_empty()).then_some("commentary"))?;
    kw.set_item("usage", usage)?;
    kw.set_item("timing", aggregate("ConversationModelTiming", timings)?)?;
    host.call_method("ConversationModelResult", (), Some(&kw))
}

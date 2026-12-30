//! Restore only verified reads. Raw receipts, grants and task completion
//! remain outside the projection.
use super::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(prompt_checkpoint, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_discovery, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_selection, m)?)
}
fn record<'p>(call: &Obj<'p>) -> PyResult<Bound<'p, PyDict>> {
    let py = call.py();
    let result = PyDict::new(py);
    let source = PyDict::new(py);
    for key in ["call_id", "name", "arguments"] {
        source.set_item(key, call.getattr(key)?)?;
    }
    result.set_item("call", source)?;
    result.set_item("status", "verified")?;
    result.set_item("task_completion_verified", false)?;
    Ok(result)
}

#[pyfunction]
fn prompt_checkpoint<'p>(model: &Obj<'p>, receipt: &Obj<'p>) -> PyResult<Option<Bound<'p, PyDict>>> {
    let py = model.py();
    let call = receipt.getattr("call")?;
    let policy = py
        .import("eva.providers.receipt_policies")?
        .call_method1("receipt_policy", (call.getattr("name")?,))?;
    if policy.is_none() {
        return Ok(None);
    }
    let read = policy.call_method1("checkpoint_source_read", (receipt,))?;
    if read.is_none() {
        return Ok(None);
    }
    let key = read.get_item(0)?.extract::<String>()?;
    let view = receipt.getattr("model_output")?;
    if !view.is_truthy()? {
        return Ok(None);
    }
    let body = get(&view, "ancestor_model_projection")?;
    let (manifest, pointer, source, rkey, pkey) = if !body.is_none() {
        let kw = PyDict::new(py);
        kw.set_item("ancestor", true)?;
        model.call_method("_receipt_presentation", (receipt,), Some(&kw))?;
        (
            body.get_item("manifest")?,
            format!("/output/{key}"),
            body.get_item("source")?,
            "receipt_sha256",
            "proof_sha256",
        )
    } else if view.contains("model_projection")? {
        model.call_method1("_receipt_presentation", (receipt,))?;
        (
            view.get_item(key)?,
            String::new(),
            view.get_item("model_projection")?,
            "source_receipt_sha256",
            "source_proof_sha256",
        )
    } else {
        return Ok(None);
    };
    let result = record(&call)?;
    result.set_item("read_only_observation", true)?;
    result.set_item("source_receipt_sha256", source.get_item(rkey)?)?;
    result.set_item("source_proof_sha256", source.get_item(pkey)?)?;
    result.set_item("reader_tool_id", manifest.get_item("reader")?.get_item("tool_id")?)?;
    result.set_item("pointer", pointer)?;
    result.set_item("source_version", manifest.get_item("sha256")?)?;
    result.set_item("byte_length", manifest.get_item("byte_length")?)?;
    result.set_item("observation_metadata", read.get_item(1)?)?;
    Ok(Some(result))
}
fn clean(data: &Obj<'_>) -> PyResult<bool> {
    for k in ["error", "errors", "selection_error"] {
        if get(data, k)?.is_truthy()? {
            return Ok(false);
        }
    }
    Ok(!no(&get(data, "success")?))
}
fn digest<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
    value.py().import("eva.contracts.canonical_json")?.call_method1("canonical_sha256", (value,))
}
fn proven(output: &Obj<'_>) -> PyResult<bool> {
    let proof = get(output, "proof")?;
    let observed = get(output, "result")?;
    if !get(output, "contract")?.eq("EvaConversationActionReceipt/v1")?
        || !yes(&get(output, "durable")?)
        || !get(output, "status")?.eq("verified")?
        || yes(&get(output, "external_state_verified")?)
        || !clean(output)?
        || !proof.is_instance_of::<PyDict>()
        || !observed.is_instance_of::<PyDict>()
        || !clean(&observed)?
    {
        return Ok(false);
    }
    let expected = get(&proof, "expected")?;
    let evidence = get(&proof, "evidence")?;
    Ok(expected.is_instance_of::<PyDict>()
        && expected.eq(get(&proof, "observed")?)?
        && evidence.is_instance_of::<PyDict>()
        && get(&evidence, "observation")?.eq(&observed)?
        && get(&evidence, "observation_sha256")?.eq(digest(&observed)?)?)
}

#[pyfunction]
fn prompt_discovery<'p>(receipt: &Obj<'p>) -> PyResult<Option<Bound<'p, PyDict>>> {
    let call = receipt.getattr("call")?;
    let args = call.getattr("arguments")?;
    let out = receipt.getattr("output")?;
    let installed = match field(&call, "name")?.as_str() {
        "read_own_component_source" => {
            if !receipt
                .py()
                .import("eva.application.component_improvements")?
                .call_method1("installed_source_page", (&args, &out))?
                .is_truthy()?
            {
                return Ok(None);
            }
            true
        }
        "manage_connected_services" if args.len()? == 1 && get(&args, "action")?.eq("status")? => false,
        "discover_connector_tools"
            if args.len()? == 1
                && get(&args, "connector_id")?.is_instance_of::<PyString>()
                && get(&args, "connector_id")?.is_truthy()? =>
        {
            false
        }
        _ => return Ok(None),
    };
    if !installed && !proven(&out)? {
        return Ok(None);
    }
    let result = record(&call)?;
    result.set_item("read_only_discovery", true)?;
    if installed {
        result.set_item("installed_source_history", true)?;
    }
    result.set_item("receipt", &out)?;
    result.set_item("source_receipt_sha256", digest(&out)?)?;
    Ok(Some(result))
}

fn small_directory(rows: &Obj<'_>, canonical: &Obj<'_>) -> PyResult<bool> {
    let mut directory = false;
    let mut bytes = 0;
    for row in rows.try_iter()? {
        let row = row?;
        if !get(&row, "installed_source_history")?.is_truthy()? {
            return Ok(false);
        }
        let receipt = row.get_item("receipt")?;
        directory |= receipt.get_item("operation_result")?.get_item("kind")?.eq("directory")?;
        bytes += canonical.call1((receipt,))?.len()?;
    }
    Ok(directory && bytes < 4096)
}

#[pyfunction]
fn prompt_selection<'p>(
    model: &Obj<'p>,
    engine: &Obj<'p>,
    receipts: &Obj<'p>,
    defer: bool,
    archive: bool,
) -> PyResult<(Obj<'p>, String)> {
    let unchanged = || Ok((receipts.clone(), String::new()));
    if receipts.len()? < 2 {
        return unchanged();
    }
    let mut refresh = false;
    for item in receipts.try_iter()? {
        let r = item?;
        if !r.getattr("model_output")?.is_none()
            || r.getattr("call")?.getattr("name")?.eq("save_work_progress")?
        {
            refresh = true;
            break;
        }
    }
    if !refresh {
        return unchanged();
    }
    let py = model.py();
    let kw = PyDict::new(py);
    kw.set_item("_literal_slices", false)?;
    let latest =
        |items: &Obj<'p>| model.call_method("_receipt_model_views", (items,), Some(&kw))?.get_item(-1);
    let baseline = latest(receipts)?;
    let protected = engine.call_method1("referenced_calls", (&baseline,))?;
    if !defer {
        protected
            .call_method1("update", (engine.call_method1("working_artifact_page_calls", (receipts,))?,))?;
    }
    let rows = engine.call_method1("context_selection_rows", (model, receipts, protected, defer, archive))?;
    let selected = rows.get_item(0)?;
    let overview = rows.get_item(1)?;
    let reads = rows.get_item(2)?;
    let superseded = rows.get_item(3)?;
    let sources = rows.get_item(4)?;
    let discoveries = rows.get_item(5)?;
    let other = reads.is_truthy()? || superseded.is_truthy()? || sources.is_truthy()?;
    let canonical = py.import(HOST)?.getattr("canonical_json_bytes")?;
    if !other
        && !overview.is_truthy()?
        && (!discoveries.is_truthy()? || small_directory(&discoveries, &canonical)?)
    {
        return unchanged();
    }
    let selected = py.import("builtins")?.getattr("tuple")?.call1((selected,))?;
    if !latest(&selected)?.eq(baseline)? {
        return unchanged();
    }
    if defer || other || discoveries.is_truthy()? {
        let index = model.call_method1("_deferred_read_index", (rows.get_item(6)?, reads))?;
        let checkpoint = rows.get_item(7)?;
        if !checkpoint.is_none() {
            let progress = PyDict::new(py);
            progress.set_item(
                "call_id",
                receipts.get_item(checkpoint.get_item(0)?)?.getattr("call")?.getattr("call_id")?,
            )?;
            progress.set_item("revision", checkpoint.get_item(1)?)?;
            index.set_item("saved_work_progress", progress)?;
        }
        if sources.is_truthy()? {
            let columns = py.import("builtins")?.getattr("list")?.call1((sources.get_item(0)?,))?;
            let values = PyList::empty(py);
            for row in sources.try_iter()? {
                let row = row?;
                let data = PyList::empty(py);
                for key in columns.try_iter()? {
                    data.append(row.get_item(key?)?)?;
                }
                values.append(data)?;
            }
            index.set_item("checkpoint_source_read_columns", columns)?;
            index.set_item("checkpoint_source_reads", values)?;
        }
        for (key, value) in [
            ("historical_discovery_reads", discoveries),
            ("superseded_work_progress", superseded),
            ("covered_local_reads", overview),
        ] {
            if value.is_truthy()? {
                index.set_item(key, value)?;
            }
        }
        let mut note =
            engine.call_method1("receipt_navigation", (&index, false, false))?.extract::<String>()?;
        note += &canonical.call1((index,))?.call_method0("decode")?.extract::<String>()?;
        return Ok((selected, note));
    }
    let body = canonical.call1((overview,))?.call_method0("decode")?.extract::<String>()?;
    Ok((selected, format!("{OVERVIEW}{body}")))
}

//! Preserve the user's current authored document across a model checkpoint.
//! A newer version only supersedes earlier pages after its actual readback.
use crate::context_plan::{field, flag, pages, projection};
use crate::Obj;
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::pybacked::{PyBackedBytes, PyBackedStr};
use pyo3::types::{PyBytes, PyDict, PyString, PyTuple};
use std::collections::{HashMap, HashSet};

type Scope = (String, String);
type Range = (usize, usize, usize, PyBackedStr);
type Readers = HashMap<String, (Scope, usize)>;

fn digest<'py>(sha: &Obj<'py>, text: &str) -> PyResult<PyBackedBytes> {
    Ok(sha
        .call1((PyBytes::new(sha.py(), text.as_bytes()),))?
        .call_method0("digest")?
        .extract()?)
}

fn origins(receipts: &Bound<'_, PyTuple>) -> PyResult<(Readers, Option<Scope>)> {
    let py = receipts.py();
    let loads = py.import("json")?.getattr("loads")?;
    let sha = py.import("hashlib")?.getattr("sha256")?;
    let mut written: HashMap<Scope, HashSet<PyBackedBytes>> = HashMap::new();
    let mut readers = Readers::new();
    let mut active = None;
    for (position, receipt) in receipts.iter().enumerate() {
        let output = receipt.getattr("output")?;
        if !field!(&output, "contract")?.eq("EvaConversationActionReceipt/v1")?
            || !flag(&field!(&output, "durable")?, true)
            || !field!(&output, "status")?.eq("verified")?
        {
            continue;
        }
        let call = receipt.getattr("call")?;
        let name = call.getattr("name")?;
        let mut args = call.getattr("arguments")?;
        if name.eq("use_connector_tool")? {
            args = match loads.call1((field!(&args, "arguments_json")?,)) {
                Ok(value) => value,
                Err(err)
                    if err.is_instance_of::<PyValueError>(py)
                        || err.is_instance_of::<PyTypeError>(py) =>
                {
                    continue
                }
                Err(err) => return Err(err),
            };
        } else if !name.eq("save_workspace_document")? {
            continue;
        }
        if !args.is_instance_of::<PyDict>() {
            continue;
        }
        let path = field!(&args, "path")?;
        if !path.is_instance_of::<PyString>() || !path.is_truthy()? {
            continue;
        }
        let proof = field!(&output, "proof")?;
        let projection = projection(&receipt)?;
        if !proof.is_instance_of::<PyDict>() || !projection.is_instance_of::<PyDict>() {
            continue;
        }
        let ingress = projection
            .get_item("source")?
            .get_item("source_ingress_sha256")?;
        let scope = (path.extract()?, ingress.extract()?);
        let content = field!(&args, "content")?;
        let expected = field!(&proof, "expected")?;
        if content.is_instance_of::<PyString>()
            && expected.is_instance_of::<PyDict>()
            && expected.eq(field!(&proof, "observed")?)?
            && (!expected.contains("path")? || expected.get_item("path")?.eq(&path)?)
            && field!(&expected, "content")?.eq(&content)?
        {
            let text: PyBackedStr = content.extract()?;
            let versions = written.entry(scope.clone()).or_default();
            versions.insert(digest(&sha, &text)?);
            // The workspace reader may remove exactly one final LF.
            if let Some(trimmed) = text.strip_suffix('\n') {
                versions.insert(digest(&sha, trimmed)?);
            }
            active = Some(scope);
            continue;
        }
        let result = field!(&output, "result")?;
        let evidence = field!(&proof, "evidence")?;
        if !result.is_instance_of::<PyDict>()
            || result.len()? != 1
            || !field!(&result, "content")?.is_instance_of::<PyString>()
            || !evidence.is_instance_of::<PyDict>()
            || !field!(&evidence, "observation")?.eq(&result)?
        {
            continue;
        }
        let text: PyBackedStr = result.get_item("content")?.extract()?;
        let hash = digest(&sha, &text)?;
        if written
            .get(&scope)
            .is_some_and(|versions| versions.contains(&hash))
        {
            let reader = projection
                .get_item("manifest")?
                .get_item("reader")?
                .get_item("tool_id")?;
            readers.insert(reader.extract()?, (scope, position));
        }
    }
    Ok((readers, active))
}

#[pyfunction]
pub(crate) fn working_artifact_page_calls(
    receipts: &Bound<'_, PyTuple>,
) -> PyResult<HashSet<String>> {
    let (readers, active) = origins(receipts)?;
    let Some(active) = active else {
        return Ok(HashSet::new());
    };
    let mut latest = None;
    let mut retained: HashMap<Vec<Range>, String> = HashMap::new();
    'receipt: for receipt in receipts.iter() {
        let call = receipt.getattr("call")?;
        let reader = field!(&call.getattr("arguments")?, "tool_id")?;
        if !reader.is_instance_of::<PyString>() {
            continue;
        }
        let Some((scope, at)) = readers.get(&reader.extract::<String>()?) else {
            continue;
        };
        if *scope != active || latest.is_some_and(|newest| newest > *at) {
            continue;
        }
        let output = receipt.getattr("output")?;
        let projection = projection(&receipt)?;
        if !call.getattr("name")?.eq("use_connector_tool")?
            || !field!(&output, "status")?.eq("verified")?
            || !field!(&output, "source")?.eq("stored_connector_result")?
            || !projection.is_instance_of::<PyDict>()
            || !projection
                .get_item("source")?
                .get_item("source_ingress_sha256")?
                .eq(&scope.1)?
        {
            continue;
        }
        let mut ranges = Vec::new();
        for page in pages(&output.get_item("result")?)? {
            if !flag(&field!(&page, "found")?, true)
                || !field!(&page, "text")?.is_truthy()?
                || !field!(&page, "pointer")?.eq("/output/result/content")?
            {
                continue 'receipt;
            }
            ranges.push((
                page.get_item("offset")?.extract()?,
                page.get_item("next_offset")?.extract()?,
                page.get_item("selection_length")?.extract()?,
                page.get_item("text")?.extract()?,
            ));
        }
        if latest != Some(*at) {
            retained.clear();
            latest = Some(*at);
        }
        // Identical page ranges keep the most recent call ID.
        retained.insert(ranges, call.getattr("call_id")?.extract()?);
    }
    Ok(retained.into_values().collect())
}

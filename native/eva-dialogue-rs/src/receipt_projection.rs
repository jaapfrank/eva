//! Compress an individual durable proof before indexing the history.
//! Compare complete canonical bytes, then reuse those exact bytes for hashes.
use crate::context_plan::{field, flag};
use crate::Obj;
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedStr;
use pyo3::types::{PyBytes, PyDict, PyList, PyString};
use std::collections::HashMap;

type Dict<'py> = Bound<'py, PyDict>;
type Bytes<'py> = Bound<'py, PyBytes>;

fn guidance<'py>(tool: &Obj<'py>) -> PyResult<Option<PyBackedStr>> {
    if !tool.is_instance_of::<PyDict>() {
        return Ok(None);
    }
    let text = field!(tool, "completion_guidance")?;
    if text.is_instance_of::<PyString>() && text.is_truthy()? {
        Ok(Some(text.extract()?))
    } else {
        Ok(None)
    }
}

fn catalogue<'py>(
    tools_result: &Dict<'py>,
    original_size: usize,
    canonical: &Obj<'py>,
) -> PyResult<Option<(Dict<'py>, Bytes<'py>)>> {
    const SHARED: &str = "model_view_shared_tool_guidance";
    let py = tools_result.py();
    let Some(tools) = tools_result.get_item("tools")? else {
        return Ok(None);
    };
    let Ok(tools) = tools.cast::<PyList>() else {
        return Ok(None);
    };
    if tools_result.contains(SHARED)? {
        return Ok(None);
    }
    // Preserve first-seen order when assigning indexes to repeated guidance.
    let mut groups = HashMap::<PyBackedStr, usize>::new();
    let mut counts = Vec::new();
    let mut positions = Vec::new();
    for tool in tools.iter() {
        let group = guidance(&tool)?.map(|text| {
            let group = *groups.entry(text).or_insert_with(|| {
                counts.push(0usize);
                counts.len() - 1
            });
            counts[group] += 1;
            group
        });
        positions.push(group);
    }
    if counts.iter().all(|count| *count < 2) {
        return Ok(None);
    }
    let shared = PyList::empty(py);
    let viewed = PyList::empty(py);
    let mut references = HashMap::new();
    for (tool, group) in tools.iter().zip(positions) {
        let Some(group) = group.filter(|&index| counts[index] > 1) else {
            viewed.append(tool)?;
            continue;
        };
        let id = match references.get(&group) {
            Some(id) => *id,
            None => {
                let id = shared.len();
                shared.append(tool.get_item("completion_guidance")?)?;
                references.insert(group, id);
                id
            }
        };
        let item = tool.cast::<PyDict>()?.copy()?;
        let reference = PyDict::new(py);
        reference.set_item("model_view_reference", format!("/result/{SHARED}/{id}"))?;
        item.set_item("completion_guidance", reference)?;
        viewed.append(item)?;
    }
    let view = tools_result.copy()?;
    view.set_item(SHARED, shared)?;
    view.set_item("tools", viewed)?;
    let encoded = canonical.call1((&view,))?.cast_into::<PyBytes>()?;
    Ok((encoded.as_bytes().len() < original_size).then_some((view, encoded)))
}

#[pyfunction]
pub(crate) fn receipt_projection<'py>(
    output: &Dict<'py>,
    canonical: &Obj<'py>,
    sha256: &Obj<'py>,
) -> PyResult<Dict<'py>> {
    let py = output.py();
    let raw = output.as_any();
    if !field!(raw, "contract")?.eq("EvaConversationActionReceipt/v1")?
        || !flag(&field!(raw, "durable")?, true)
        || !field!(raw, "status")?.eq("verified")?
    {
        return Ok(output.clone());
    }
    let proof = field!(raw, "proof")?;
    let Ok(proof) = proof.cast::<PyDict>() else {
        return Ok(output.clone());
    };
    let encode = |value: &Obj<'py>| -> PyResult<Bytes<'py>> {
        Ok(canonical.call1((value,))?.cast_into::<PyBytes>()?)
    };
    let size = |value: &Obj<'py>| -> PyResult<usize> { Ok(encode(value)?.as_bytes().len()) };
    let digest = |bytes: &Bytes<'py>| sha256.call1((bytes,))?.call_method0("hexdigest");
    let reference = |pointer: &str, observed: Bytes<'py>| -> PyResult<Dict<'py>> {
        let out = PyDict::new(py);
        out.set_item("model_view_reference", pointer)?;
        out.set_item("observation_sha256", digest(&observed)?)?;
        drop(observed);
        out.set_item("durable_proof_sha256", digest(&encode(proof.as_any())?)?)?;
        Ok(out)
    };
    let expected = field!(proof.as_any(), "expected")?;
    if expected.is_instance_of::<PyDict>() {
        let expected = encode(&expected)?;
        let observed = encode(&field!(proof.as_any(), "observed")?)?;
        if expected.as_bytes() == observed.as_bytes() {
            drop(expected);
            let proof_view = proof.copy()?;
            proof_view.set_item("observed", reference("/proof/expected", observed)?)?;
            let candidate = output.copy()?;
            candidate.set_item("proof", proof_view)?;
            if size(candidate.as_any())? < size(raw)? {
                return Ok(candidate);
            }
        }
    }
    let evidence = field!(proof.as_any(), "evidence")?;
    let Ok(evidence) = evidence.cast::<PyDict>() else {
        return Ok(output.clone());
    };
    let observation = field!(evidence.as_any(), "observation")?;
    let primary = field!(raw, "result")?;
    let (key, result) = if primary.is_instance_of::<PyDict>() {
        ("result", primary)
    } else {
        ("inventory", field!(raw, "inventory")?)
    };
    let Ok(result) = result.cast::<PyDict>() else {
        return Ok(output.clone());
    };
    if !observation.is_instance_of::<PyDict>() {
        return Ok(output.clone());
    }
    let observed = encode(&observation)?;
    if observed.as_bytes() != encode(result.as_any())?.as_bytes() {
        return Ok(output.clone());
    }
    let original_size = observed.as_bytes().len();
    let pointer = reference(&format!("/{key}"), observed)?;
    let make_view = |reference: &Dict<'py>| -> PyResult<Dict<'py>> {
        let evidence_view = evidence.copy()?;
        evidence_view.set_item("observation", reference)?;
        let proof_view = proof.copy()?;
        proof_view.set_item("evidence", evidence_view)?;
        let view = output.copy()?;
        view.set_item("proof", proof_view)?;
        Ok(view)
    };
    let baseline = make_view(&pointer)?;
    if key == "inventory" {
        return Ok(if size(baseline.as_any())? < size(raw)? {
            baseline
        } else {
            output.clone()
        });
    }
    if field!(evidence.as_any(), "source")?.eq("registered_mcp_catalog")? {
        if let Some((view, bytes)) = catalogue(result, original_size, canonical)? {
            let encoded = pointer.copy()?;
            encoded.set_item("model_view_encoding", "shared_tool_guidance_v1")?;
            encoded.set_item("model_view_sha256", digest(&bytes)?)?;
            drop(bytes);
            let candidate = make_view(&encoded)?;
            candidate.set_item(key, view)?;
            if size(candidate.as_any())? < size(baseline.as_any())? {
                return Ok(candidate);
            }
        }
    }
    Ok(baseline)
}

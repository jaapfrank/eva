//! Render a validated receipt history. A protected literal is an exact
//! dependency of the newest receipt. Discover dependencies only when a
//! partial fragment would actually replace an earlier literal.
use crate::context_plan::{field, flag};
use crate::receipt_index::ReceiptIndex;
use crate::Obj;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString, PyTuple};
use std::collections::HashSet;

type Dict<'py> = Bound<'py, PyDict>;

fn referenced(value: &Obj<'_>, ids: &mut HashSet<String>, depth: usize) -> PyResult<()> {
    if depth > 128 {
        return Err(PyValueError::new_err(
            "maximum receipt nesting depth exceeded",
        ));
    }
    if let Ok(fields) = value.cast::<PyDict>() {
        if let Some(id) = fields.get_item("model_view_call_id")? {
            if id.is_instance_of::<PyString>() {
                ids.insert(id.extract()?);
            }
        }
        for (_, child) in fields.iter() {
            referenced(&child, ids, depth + 1)?;
        }
    } else if let Ok(items) = value.cast::<PyList>() {
        for child in items.iter() {
            referenced(&child, ids, depth + 1)?;
        }
    }
    Ok(())
}

#[pyfunction]
pub(crate) fn referenced_calls(value: &Obj<'_>) -> PyResult<HashSet<String>> {
    let mut ids = HashSet::new();
    referenced(value, &mut ids, 0)?;
    Ok(ids)
}

struct Row<'py> {
    local: Dict<'py>,
    output: Obj<'py>,
    call: String,
    verified: bool,
    source: bool,
    latest: bool,
    raw_hash: Option<String>,
    equal_proof: Option<bool>,
}

impl<'py> Row<'py> {
    fn new(receipt: Obj<'py>, local: Dict<'py>, latest: bool) -> PyResult<Self> {
        let py = receipt.py();
        let call = receipt.getattr(pyo3::intern!(py, "call"))?;
        let output = receipt.getattr(pyo3::intern!(py, "output"))?;
        let verified = field!(&output, "status")?.eq(pyo3::intern!(py, "verified"))?;
        let source = verified
            && call
                .getattr(pyo3::intern!(py, "name"))?
                .eq("use_connector_tool")?
            && field!(local.as_any(), "source")?.eq("stored_connector_result")?
            && {
                let model = receipt.getattr("model_output")?;
                model.is_truthy()? && model.contains("ancestor_model_projection")?
            };
        Ok(Self {
            local,
            output,
            call: call.getattr(pyo3::intern!(py, "call_id"))?.extract()?,
            verified,
            source,
            latest,
            raw_hash: None,
            equal_proof: None,
        })
    }

    fn proven(&mut self, index: &ReceiptIndex) -> PyResult<bool> {
        if let Some(valid) = self.equal_proof {
            return Ok(valid);
        }
        let proof = field!(&self.output, "proof")?;
        let valid = field!(&self.output, "contract")?.eq("EvaConversationActionReceipt/v1")?
            && proof.is_instance_of::<PyDict>()
            && field!(&proof, "expected")?.is_instance_of::<PyDict>()
            && index.encode(&proof.get_item("expected")?)?.as_bytes()
                == index.encode(&field!(&proof, "observed")?)?.as_bytes()
            && flag(&field!(&self.output, "durable")?, true);
        self.equal_proof = Some(valid);
        Ok(valid)
    }

    fn proof_view(&mut self, index: &ReceiptIndex, local: &Dict<'py>) -> PyResult<Dict<'py>> {
        if !self.proven(index)? {
            return Ok(local.clone());
        }
        let Some(proof) = local.get_item("proof")? else {
            return Ok(local.clone());
        };
        let Ok(proof) = proof.cast::<PyDict>() else {
            return Ok(local.clone());
        };
        let Some(observation) = proof.get_item("observed")? else {
            return Ok(local.clone());
        };
        if !observation.is_instance_of::<PyDict>()
            || !field!(&observation, "model_view_reference")?.eq("/proof/expected")?
        {
            return Ok(local.clone());
        }
        let expected = proof.as_any().get_item("expected")?;
        let replacement = index.encoded_string_view(&expected)?;
        let bytes = index.encode(&replacement)?;
        if bytes.as_bytes() == index.encode(&expected)?.as_bytes() {
            return Ok(local.clone());
        }
        let observed = observation.cast::<PyDict>()?.copy()?;
        observed.set_item("model_view_encoding", "json_string_fragments_v1")?;
        observed.set_item("model_view_sha256", index.digest(&bytes)?)?;
        let projected = proof.copy()?;
        projected.set_item("observed", observed)?;
        projected.set_item("expected", replacement)?;
        let view = local.copy()?;
        view.set_item("proof", projected)?;
        Ok(view)
    }

    fn render(&mut self, index: &mut ReceiptIndex, local: Dict<'py>) -> PyResult<Dict<'py>> {
        if !self.verified {
            return Ok(local);
        }
        let projected = self.proof_view(index, &local)?;
        let viewed = index.compress(&projected)?;
        if !self.latest {
            let hash = match &self.raw_hash {
                Some(value) => value,
                None => self
                    .raw_hash
                    .insert(index.digest(&index.encode(&self.output)?)?),
            };
            index.retain(viewed.as_any(), "", &self.call, hash, self.source)?;
        }
        Ok(viewed)
    }
}

fn protected_suffix(rows: &mut [Row<'_>], index: &ReceiptIndex) -> PyResult<HashSet<String>> {
    let Some((latest, earlier)) = rows.split_last_mut() else {
        return Ok(HashSet::new());
    };
    if !latest.verified {
        // Uncertain results are always unmodified. Keep any literal anchors
        // they already contain without indexing the rest of the history twice.
        return referenced_calls(latest.local.as_any());
    }
    let mut exact = index.exact_snapshot(latest.local.py());
    for row in earlier {
        row.render(&mut exact, row.local.clone())?;
    }
    let last = latest.render(&mut exact, latest.local.clone())?;
    referenced_calls(last.as_any())
}

#[pyfunction]
pub(crate) fn render_receipts<'py>(
    receipts: &Bound<'py, PyTuple>,
    local_views: &Bound<'py, PyTuple>,
    literal_slices: bool,
    canonical: Py<PyAny>,
    sha256: Py<PyAny>,
) -> PyResult<Bound<'py, PyTuple>> {
    let py = receipts.py();
    if receipts.len() != local_views.len() {
        return Err(PyValueError::new_err("receipt presentation count mismatch"));
    }
    let mut rows = Vec::with_capacity(receipts.len());
    for (i, (receipt, local)) in receipts.iter().zip(local_views.iter()).enumerate() {
        rows.push(Row::new(
            receipt,
            local.cast_into::<PyDict>()?,
            i + 1 == receipts.len(),
        )?);
    }
    let mut index = ReceiptIndex::new(py, canonical, sha256);
    let mut protected: Option<HashSet<String>> = None;
    let mut views = Vec::with_capacity(rows.len());
    for i in 0..rows.len() {
        let mut local = rows[i].local.clone();
        if literal_slices
            && rows[i].source
            && !rows[i].latest
            && protected
                .as_ref()
                .is_none_or(|ids| !ids.contains(&rows[i].call))
        {
            let candidate = index
                .literal_slice_view(local.as_any())?
                .cast_into::<PyDict>()?;
            if !candidate.eq(&local)? {
                if protected.is_none() {
                    protected = Some(protected_suffix(&mut rows[i..], &index)?);
                }
                if !protected
                    .as_ref()
                    .is_some_and(|ids| ids.contains(&rows[i].call))
                {
                    local = candidate;
                }
            }
        }
        views.push(rows[i].render(&mut index, local)?);
    }
    PyTuple::new(py, views)
}

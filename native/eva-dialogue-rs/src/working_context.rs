//! Request-local preparation of eligible working reads. Only the latest
//! ingress participates; archived navigation metadata is not new evidence.
use crate::context_plan::{field, flag, pages, progress_snapshots, projection};
use crate::working_reads::{ranked, Origins, Page, Read};
use crate::Obj;
use pyo3::exceptions::{PyKeyError, PyValueError};
use pyo3::prelude::*;
use pyo3::pybacked::{PyBackedBytes, PyBackedStr};
use pyo3::types::{PyBytes, PyDict, PyInt, PyList, PyString, PyTuple};
use std::collections::{HashMap, HashSet};
use std::hash::BuildHasher;

type Tuple<'py> = Bound<'py, PyTuple>;
type Group = (
    PyBackedStr,
    PyBackedStr,
    usize,
    PyBackedStr,
    usize,
    PyBackedBytes,
);

pub(crate) struct Plan<'py> {
    pub selected: HashSet<PyBackedStr>,
    pub ordered: Vec<usize>,
    pub historical: HashSet<usize>,
    pub pairs: HashMap<usize, (Obj<'py>, Obj<'py>)>,
}

pub(crate) fn call_id(receipt: &Obj<'_>) -> PyResult<PyBackedStr> {
    let py = receipt.py();
    Ok(receipt
        .getattr(pyo3::intern!(py, "call"))?
        .getattr(pyo3::intern!(py, "call_id"))?
        .extract()?)
}

fn ingress<'py>(projection: &Obj<'py>) -> PyResult<Obj<'py>> {
    projection
        .get_item("source")?
        .get_item("source_ingress_sha256")
}

fn newest<'py>(receipts: &Tuple<'py>) -> PyResult<Obj<'py>> {
    for receipt in receipts.iter().rev() {
        let model = receipt.getattr("model_output")?;
        if model.is_truthy()? && model.contains("ancestor_model_projection")? {
            return ingress(&model.get_item("ancestor_model_projection")?);
        }
    }
    Ok(receipts.py().None().into_bound(receipts.py()))
}

fn scope<'py>(receipt: &Obj<'py>, current: &Obj<'py>) -> PyResult<Option<Obj<'py>>> {
    let source = projection(receipt)?;
    if source.is_instance_of::<PyDict>() && ingress(&source)?.eq(current)? {
        return Ok(Some(source));
    }
    Ok(None)
}

fn observation(output: &Obj<'_>) -> PyResult<bool> {
    if !field!(output, "contract")?.eq("EvaConversationActionReceipt/v1")?
        || !flag(&field!(output, "durable")?, true)
        || !field!(output, "status")?.eq("verified")?
        || field!(output, "source")?.eq("stored_connector_result")?
        || flag(&field!(output, "external_state_verified")?, true)
    {
        return Ok(false);
    }
    let result = field!(output, "result")?;
    let proof = field!(output, "proof")?;
    if !result.is_instance_of::<PyDict>() || !proof.is_instance_of::<PyDict>() {
        return Ok(false);
    }
    let evidence = field!(&proof, "evidence")?;
    Ok(evidence.is_instance_of::<PyDict>()
        && field!(&evidence, "observation")?.eq(&result)?
        && !field!(&result, "error")?.is_truthy()?
        && !field!(&result, "errors")?.is_truthy()?
        && !field!(&result, "selection_error")?.is_truthy()?)
}

fn reader<'py>(manifest: &Obj<'py>) -> PyResult<Obj<'py>> {
    manifest.get_item("reader")?.get_item("tool_id")
}

fn origins<'py>(
    adapter: &Obj<'py>,
    receipts: &Tuple<'py>,
    current: &Obj<'py>,
    canonical: &Obj<'py>,
) -> PyResult<Origins> {
    let mut origins = Origins::new();
    for (position, receipt) in receipts.iter().enumerate() {
        let Some(source) = scope(&receipt, current)? else {
            continue;
        };
        let root = adapter.call_method1("_checkpoint_source_read", (&receipt,))?;
        let output = receipt.getattr("output")?;
        let primary = if !root.is_none() {
            root.get_item("reader_tool_id")?
        } else if observation(&output)? {
            reader(&source.get_item("manifest")?)?
        } else {
            continue;
        };
        let call = receipt.getattr("call")?;
        let operation = PyDict::new(receipts.py());
        operation.set_item("name", call.getattr("name")?)?;
        operation.set_item("arguments", call.getattr("arguments")?)?;
        let encoded = canonical.call1((operation,))?;
        let mut bind = |id: Obj<'py>| -> PyResult<()> {
            origins.insert(id.extract()?, (encoded.extract()?, position));
            Ok(())
        };
        bind(primary)?;
        // A legacy alias is authoritative only after its own policy validates it.
        if receipt
            .getattr("model_output")?
            .contains("model_projection")?
        {
            let legacy = adapter.call_method1("_receipt_presentation", (&receipt,))?;
            let key = legacy
                .get_item("model_projection")?
                .get_item("observation_key")?;
            bind(reader(&legacy.get_item(key)?)?)?;
        }
        let result = field!(&output, "result")?;
        if result.is_instance_of::<PyDict>() {
            let manifest = field!(&result, "source_response_manifest")?;
            if manifest.is_instance_of::<PyDict>()
                && field!(&manifest, "reader")?.is_instance_of::<PyDict>()
            {
                bind(reader(&manifest)?)?;
            }
        }
    }
    Ok(origins)
}

fn invalid<T>(py: Python<'_>) -> PyResult<T> {
    Err(PyErr::from_value(
        py.import("eva.adapters.model.contracts")?.call_method1(
            "ConversationModelError",
            ("retained action body projection differs",),
        )?,
    ))
}

// Buckets contain borrowed results, not a second serialized copy of every
// document. Hash equality only selects candidates; compare exact canonical
// bytes before suppressing a previously observed result.
#[derive(Default)]
struct Seen<'py>(HashMap<(PyBackedStr, u64), Vec<Obj<'py>>>);

impl<'py> Seen<'py> {
    fn repeated(
        &mut self,
        reader: PyBackedStr,
        result: &Obj<'py>,
        canonical: &Obj<'py>,
    ) -> PyResult<bool> {
        let encoded = canonical.call1((result,))?.cast_into::<PyBytes>()?;
        let key = (reader, self.0.hasher().hash_one(encoded.as_bytes()));
        let prior = self.0.entry(key).or_default();
        for other in prior.iter() {
            if other.is(result)
                || canonical.call1((other,))?.cast::<PyBytes>()?.as_bytes() == encoded.as_bytes()
            {
                return Ok(true);
            }
        }
        prior.push(result.clone());
        Ok(false)
    }
}

fn spans<'py>(
    pages: &[Obj<'py>],
    data: &Obj<'py>,
    reader: &Obj<'py>,
    groups: &mut HashMap<Group, usize>,
    canonical: &Obj<'py>,
) -> PyResult<Vec<Page>> {
    let py = data.py();
    let arguments = py.import("json")?.call_method1("loads", (data,))?;
    let selections = if let Some(items) = arguments.cast::<PyDict>()?.get_item("selections")? {
        items.try_iter()?.collect::<PyResult<Vec<_>>>()?
    } else {
        vec![arguments]
    };
    if pages.len() != selections.len() {
        return Err(PyValueError::new_err("page and selector counts differ"));
    }
    let mut spans = Vec::with_capacity(pages.len());
    for (page, selection) in pages.iter().zip(selections) {
        let filters = PyDict::new(py);
        for key in ["query", "json_filter"] {
            if selection.contains(key)? {
                filters.set_item(key, selection.get_item(key)?)?;
            }
        }
        // The entire map is confined to the current ingress.
        let group = (
            reader.extract()?,
            page.get_item("sha256")?.extract()?,
            page.get_item("byte_length")?.extract()?,
            page.get_item("pointer")?.extract()?,
            page.get_item("selection_length")?.extract()?,
            canonical.call1((filters,))?.extract()?,
        );
        let offset = page.get_item("offset")?;
        let end = page.get_item("next_offset")?;
        let text = page.get_item("text")?;
        if offset.cast_exact::<PyInt>().is_err()
            || end.cast_exact::<PyInt>().is_err()
            || !text.is_instance_of::<PyString>()
            || offset.lt(0)?
            || end.le(&offset)?
        {
            return invalid(py);
        }
        let next = groups.len();
        let id = *groups.entry(group).or_insert(next);
        spans.push((id, offset.extract()?, end.extract()?, text.extract()?));
    }
    Ok(spans)
}

pub(crate) fn plan<'py>(
    adapter: &Obj<'py>,
    receipts: &Tuple<'py>,
    prior: &Tuple<'py>,
    completed: &Obj<'py>,
    canonical: &Obj<'py>,
) -> PyResult<Plan<'py>> {
    let py = receipts.py();
    let selected = || prior.iter().chain(std::iter::once(completed.clone()));
    let mut plan = Plan {
        selected: selected().map(|r| call_id(&r)).collect::<PyResult<_>>()?,
        ordered: Vec::new(),
        historical: HashSet::new(),
        pairs: HashMap::new(),
    };
    let current = newest(receipts)?;
    let roots = origins(adapter, receipts, &current, canonical)?;
    let mut positions = HashMap::new();
    for (i, receipt) in receipts.iter().enumerate() {
        positions.insert(call_id(&receipt)?, i);
    }
    let position = |id: &str| {
        positions
            .get(id)
            .copied()
            .ok_or_else(|| PyKeyError::new_err(id.to_owned()))
    };
    let mut groups = HashMap::new();
    let mut seen = Seen::default();
    let mut reads: Vec<Read> = Vec::new();
    for receipt in selected().chain(receipts.iter()) {
        let call = receipt.getattr("call")?;
        if !call.getattr("name")?.eq("use_connector_tool")? || scope(&receipt, &current)?.is_none()
        {
            continue;
        }
        let output = receipt.getattr("output")?;
        if !field!(&output, "status")?.eq("verified")?
            || !field!(&output, "source")?.eq("stored_connector_result")?
            || !flag(&field!(&output, "external_state_verified")?, false)
        {
            continue;
        }
        // This verifies the actual body, proof and reader. Keep the approved
        // pair only until its token cost is measured, never across requests.
        let pair = adapter.call_method1("_input_pair", (&receipt, true))?;
        let result = output.get_item("result")?;
        let arguments = call.getattr("arguments")?;
        let reader = arguments.get_item("tool_id")?;
        let data = arguments.get_item("arguments_json")?;
        if !result.is_instance_of::<PyDict>()
            || !reader.is_instance_of::<PyString>()
            || !data.is_instance_of::<PyString>()
        {
            return invalid(py);
        }
        let batch = field!(&result, "pages")?;
        if batch.is_truthy()? && !batch.is_instance_of::<PyList>() {
            return invalid(py);
        }
        let items = pages(&result)?;
        let mut valid = true;
        for page in &items {
            if !page.is_instance_of::<PyDict>()
                || !flag(&field!(page, "found")?, true)
                || !field!(page, "text")?.is_truthy()?
            {
                valid = false;
                break;
            }
        }
        if !valid {
            continue;
        }
        let id = call_id(&receipt)?;
        let at = position(&id)?;
        if seen.repeated(reader.extract()?, &result, canonical)? {
            reads.push((at, reader.extract()?, true, Vec::new()));
            continue;
        }
        let ranges = spans(&items, &data, &reader, &mut groups, canonical)?;
        let included = plan.selected.contains(&id);
        reads.push((at, reader.extract()?, included, ranges));
        if !included && receipt.is(&receipts.get_item(at)?) {
            plan.pairs.insert(at, pair.extract()?);
        }
    }
    if !reads.is_empty() {
        let (_, checkpoint) = progress_snapshots(receipts)?;
        let boundary = checkpoint.map(|(at, _)| at);
        let mut authored = HashSet::new();
        if boundary.is_some() {
            for id in crate::artifact_pages::working_artifact_page_calls(receipts)? {
                authored.insert(position(&id)?);
            }
        }
        plan.ordered = py.detach(|| ranked(&reads, &roots, boundary, &authored));
        if let Some(at) = boundary {
            plan.historical.extend(
                plan.ordered
                    .iter()
                    .copied()
                    .filter(|pos| *pos < at && !authored.contains(pos)),
            );
        }
    }
    Ok(plan)
}

//! Admission (including original provenance and active consent) happens in
//! memory_rules::recall before shortening identifiers for Eva's wire format.
use super::*;
use pyo3::types::{PyList, PyTuple};
use std::collections::HashSet;
const HS: &str = "eva.adapters.projection.hindsight";
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(retention_candidates, m)?)
}
fn protocol<T>(py: Python<'_>, message: &str) -> PyResult<T> {
    Err(PyErr::from_value(py.import(HS)?.call_method1("HindsightProjectionProtocolError", (message,))?))
}

fn short_reference<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
    if value.len()? <= 192 {
        return Ok(value.clone());
    }
    let text = value.extract::<&str>()?;
    if !text.as_bytes()[0].is_ascii_alphanumeric()
        || text.bytes().any(|b| !b.is_ascii_alphanumeric() && !b":._/@+-=".contains(&b))
    {
        return protocol(value.py(), "Hindsight memory reference is invalid");
    }
    Ok(PyString::new(value.py(), &format!("hindsight-ref:sha256:{}", sha(value)?)).into_any())
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn append_recalled<'p>(
    query: &Obj<'p>,
    raw: &Obj<'p>,
    metadata: &Obj<'p>,
    fact: &str,
    subject: &Obj<'p>,
    kind: &str,
    trust: &str,
    selected: &Bound<'p, PyList>,
    confirmed: &Bound<'p, PyList>,
) -> PyResult<()> {
    let py = query.py();
    let api = py.import(HS)?;
    let mentioned = get(raw, "mentioned_at")?;
    let mut time = mentioned.clone();
    if !time.is_truthy()? {
        time = get(raw, "occurred_start")?;
    }
    if !time.is_truthy()? {
        time = query.getattr("requested_valid_at")?;
    }
    if !time.is_instance_of::<PyString>() {
        return protocol(py, "Hindsight memory timestamp is not text");
    }
    let observed = api.call_method1("_canonical_timestamp", (time,))?;
    let value = PyDict::new(py);
    let provenance = PyDict::new(py);
    let fields = PyDict::new(py);
    for key in ["source_ref", "evidence_ref"] {
        let mut reference = get(metadata, key)?;
        if key == "source_ref" && !reference.is_truthy()? {
            reference = get(raw, "document_id")?;
        }
        if !reference.is_instance_of::<PyString>() || !reference.is_truthy()? {
            reference = PyString::new(py, fact).into_any();
        }
        let short = short_reference(&reference)?;
        if short.ne(&reference)? {
            provenance.set_item(key, reference)?;
        }
        fields.set_item(key, short)?;
    }
    if !provenance.is_empty() {
        value.set_item("reference_provenance", provenance)?;
    }
    let sources = PyList::empty(py);
    let refs = get(raw, "_eva_observation_source_refs")?;
    if kind == "observation" && refs.is_truthy()? {
        let mut seen = HashSet::new();
        for entry in refs.try_iter()? {
            let source = short_reference(&entry?.get_item("source_ref")?)?;
            if seen.insert(source.extract::<String>()?) {
                sources.append(source)?;
            }
        }
        value.set_item("observation_source_refs", refs)?;
    } else {
        sources.append(
            fields
                .get_item("source_ref")?
                .ok_or_else(|| pyo3::exceptions::PyValueError::new_err("missing source reference"))?,
        )?;
    }
    let ranked = PyDict::new(py);
    ranked.set_item("rank", selected.len() + 1)?;
    ranked.set_item("fact_id", fact)?;
    ranked.set_item("source_event_ids", sources)?;
    ranked.set_item(
        "trust",
        match trust {
            "direct_user" => "confirmed_direct_user",
            "verified_external" | "legacy_unverified" => trust,
            _ => "model_inference_unconfirmed",
        },
    )?;
    ranked.set_item("ranking_reason", "hindsight_temporal_semantic_match")?;
    // Like SQL recollection, pass wire rows to MemoryRecall for validation in rank order.
    selected.append(ranked)?;
    value.set_item("context", get(raw, "context")?)?;
    value.set_item("memory_type", kind)?;
    value.set_item("semantic_trust", trust)?;
    value.set_item(
        "source_observed_at",
        if mentioned.is_truthy()? { observed.clone() } else { py.None().into_bound(py) },
    )?;
    value.set_item("text", raw.get_item("text")?)?;
    if query.getattr("query_purpose")?.eq("owner_memory_view")? {
        let names = PyList::empty(py);
        if let Ok(entities) = get(raw, "entities")?.cast::<PyList>() {
            for name in entities.iter() {
                if name.is_instance_of::<PyString>() && (1..=120).contains(&name.len()?) {
                    names.append(name)?;
                }
                if names.len() == 32 {
                    break;
                }
            }
        }
        value.set_item("mentioned_names", names)?;
    }
    fields.set_item("fact_id", fact)?;
    fields.set_item("subject", subject)?;
    fields.set_item("predicate", format!("memory.{kind}"))?;
    fields.set_item("value", value)?;
    fields.set_item("observed_at", observed)?;
    fields.set_item(
        "trust",
        if matches!(trust, "direct_user" | "verified_external") { trust } else { "host_policy" },
    )?;
    confirmed.append(py.import("eva.contracts.planning")?.call_method("ConfirmedFact", (), Some(&fields))?)
}

#[pyfunction]
fn retention_candidates<'p>(
    py: Python<'p>,
    response: &Obj<'p>,
    limit: usize,
) -> PyResult<Bound<'p, PyTuple>> {
    let raw = get(response, "results")?;
    let Ok(items) = raw.cast::<PyList>() else {
        return protocol(py, "Hindsight recall response has no result list");
    };
    let mut ids = Vec::new();
    let mut seen = HashSet::new();
    for row in items.iter() {
        if !row.is_instance_of::<PyDict>() {
            return protocol(py, "Hindsight recall result is not an object");
        }
        let meta = get(&row, "metadata")?;
        let mut id = if meta.is_truthy()? {
            if !meta.is_instance_of::<PyDict>() {
                return protocol(py, "Hindsight recall metadata is not an object");
            }
            get(&meta, "fact_id")?
        } else {
            py.None().into_bound(py)
        };
        if !id.is_truthy()? {
            id = get(&row, "document_id")?;
        }
        if id.is_none() {
            continue;
        }
        if !id.is_instance_of::<PyString>() || !(1..=512).contains(&id.len()?) {
            return protocol(py, "Hindsight returned an invalid fact ID");
        }
        if seen.insert(id.extract::<String>()?) {
            ids.push(id);
        }
        if ids.len() >= limit {
            break;
        }
    }
    PyTuple::new(py, ids)
}

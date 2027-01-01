//! Request-local, source-bound projection. Resolve all corrections before applying the
//! byte limit, retaining neither memory objects nor private source text after the turn.
use super::Obj;
use crate::continuity_rules::{learning_context, learning_entry, learning_limit, learning_timestamp};
use pyo3::exceptions::{PyKeyError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PySet, PyString};

const API: &str = "eva.application.human_understanding";
type Dict<'p> = Bound<'p, PyDict>;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(person_projection, m)?)?;
    m.add_function(wrap_pyfunction!(person_context_fact_ids, m)?)?;
    m.add_function(wrap_pyfunction!(owner_card_evidence, m)?)
}

fn get<'p>(d: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    d.call_method1("get", (key,))
}

fn learning_heads<'p>(facts: &Obj<'p>, limit: usize) -> PyResult<(Dict<'p>, Bound<'p, PySet>)> {
    let py = facts.py();
    let heads = PyDict::new(py);
    let replaced = PySet::empty(py)?;
    for (i, fact) in facts.try_iter()?.enumerate() {
        let fact = fact?;
        let value = fact.getattr("value")?;
        if !value.is_instance_of::<PyDict>() { continue; }
        let chain = get(&value, "learning_context")?;
        if chain.is_none() { continue; }
        let origin = value.call_method1("get", ("reference_provenance", PyDict::new(py)))?;
        if !origin.is_instance_of::<PyDict>() { continue; }
        let reference = |key: &str| origin.call_method1("get", (key, fact.getattr(key)?));
        let source = reference("source_ref")?;
        let evidence = reference("evidence_ref")?;
        let checked = match learning_context(&chain, &source, &evidence, limit) {
            Ok(valid) => valid,
            Err(e) if e.is_instance_of::<PyValueError>(py) || e.is_instance_of::<PyTypeError>(py)
                || e.is_instance_of::<PyKeyError>(py) => continue,
            Err(e) => return Err(e),
        };
        let subject = fact.getattr("subject")?;
        for (j, item) in checked.get_item("records")?.try_iter()?.enumerate() {
            let item = item?;
            let key = (&subject, item.get_item("source_ref")?, item.get_item("evidence_ref")?);
            if j == 0 { heads.set_item(i, key)?; } else { replaced.add(key)?; }
        }
    }
    Ok((heads, replaced))
}

fn excluded<'p>(facts: &Obj<'p>, entries: &Obj<'p>, heads: &Dict<'p>,
                replaced: &Bound<'p, PySet>) -> PyResult<Bound<'p, PySet>> {
    let ids = PySet::empty(facts.py())?;
    for entry in entries.try_iter()? { ids.add(entry?.get_item("fact_id")?)?; }
    for (index, key) in heads.iter() {
        if ids.contains(facts.get_item(index)?.getattr("fact_id")?)? { replaced.add(key)?; }
    }
    for (index, key) in heads.iter() {
        if replaced.contains(key)? { ids.add(facts.get_item(index)?.getattr("fact_id")?)?; }
    }
    Ok(ids)
}

#[pyfunction]
fn person_context_fact_ids<'p>(memory: &Obj<'p>, context: &Obj<'p>) -> PyResult<Bound<'p, PySet>> {
    let facts = memory.getattr("confirmed_facts")?;
    let limit = learning_limit(memory.py())?;
    let (heads, replaced) = learning_heads(&facts, limit)?;
    excluded(&facts, &context.get_item("entries")?, &heads, &replaced)
}

fn observed_sources<'p>(value: &Obj<'p>, now: &Obj<'p>) -> PyResult<Option<Bound<'p, PyList>>> {
    let py = value.py();
    let sources = get(value, "observation_sources")?;
    let refs = get(value, "observation_source_refs")?;
    if !sources.is_instance_of::<PyList>() || !(1..=3).contains(&sources.len()?)
        || !refs.is_instance_of::<PyList>() || sources.len()? != refs.len()?
        || !get(value, "semantic_trust")?.eq("model_inference_unconfirmed")?
        || !get(value, "text")?.is_instance_of::<PyString>() { return Ok(None); }
    let api = py.import(API)?;
    let result = PyList::empty(py);
    for (s, r) in sources.try_iter()?.zip(refs.try_iter()?) {
        let (s, r) = (s?, r?);
        if !s.is_instance_of::<PyDict>() || !r.is_instance_of::<PyDict>() { return Ok(None); }
        let row = PyDict::new(py);
        for k in ["principal_id", "source_ref", "evidence_ref"] {
            let field = get(&s, k)?;
            if !field.is_instance_of::<PyString>() || !field.eq(get(&r, k)?)? { return Ok(None); }
            row.set_item(k, field)?;
        }
        let time = match learning_timestamp(&get(&s, "occurred_at")?) {
            Ok(time) if now.ge(&time)? => time,
            Ok(_) => return Ok(None),
            Err(e) if e.is_instance_of::<PyValueError>(py) => return Ok(None),
            Err(e) => return Err(e),
        };
        let text = get(&s, "text")?;
        let digest = if get(&s, "raw_state")?.eq("compacted")? {
            let digest = get(&s, "content_sha256")?;
            if !text.is_instance_of::<PyString>()
                && (!text.is_none() || !digest.extract::<&str>().is_ok_and(crate::valid_sha256))
            {
                return Ok(None);
            }
            s.get_item("content_sha256")?
        } else if text.is_instance_of::<PyString>() {
            api.getattr("hashlib")?.call_method1("sha256", (text.call_method0("encode")?,))?.call_method0("hexdigest")?
        } else { return Ok(None); };
        row.set_item("source_text_sha256", digest)?;
        row.set_item("occurred_at", time)?;
        result.append(row)?;
    }
    Ok(Some(result))
}

#[pyfunction]
fn person_projection<'p>(memory: &Obj<'p>, maximum_bytes: &Obj<'p>) -> PyResult<(Dict<'p>, Bound<'p, PySet>)> {
    let py = memory.py();
    let api = py.import(API)?;
    let facts = memory.getattr("confirmed_facts")?;
    let recall = memory.getattr("recall")?;
    let now = recall.getattr("requested_valid_at")?;
    let limit = learning_limit(memory.py())?;
    let (heads, replaced) = learning_heads(&facts, limit)?;
    let seen = PySet::empty(py)?;
    let entries = PyList::empty(py);
    let context = PyDict::new(py);
    context.set_item("contract", "EvaCurrentPersonContext/v1")?;
    context.set_item("as_of", &now)?;
    context.set_item("coverage", "selected_current_sources_only")?;
    context.set_item("history_deferred", recall.getattr("projection_version")?.eq("conversation-not-retrieved-v1")?)?;
    context.set_item("is_execution_permission", false)?;
    context.set_item("entries", &entries)?;
    context.set_item("omitted_by_limit", 0)?;
    let encode = api.getattr("canonical_json_bytes")?;
    let mut omitted = 0usize;
    let mut size = None;
    for (i, fact) in facts.try_iter()?.enumerate() {
        let fact = fact?;
        let value = fact.getattr("value")?;
        if !value.is_instance_of::<PyDict>() { continue; }
        let (key, entry) = if let Some(key) = heads.get_item(i)? {
            if replaced.contains(&key)? { continue; }
            let head = value.get_item("learning_context")?.get_item("records")?.get_item(0)?;
            (key, learning_entry(&fact, &head, &now)?)
        } else if get(&value, "learning_context")?.is_none() && fact.getattr("predicate")?.eq("memory.observation")? {
            let Some(sources) = observed_sources(&value, &now)? else { continue; };
            let id = fact.getattr("fact_id")?;
            let entry = PyDict::new(py);
            entry.set_item("fact_id", &id)?;
            entry.set_item("kind", "native_observation")?;
            entry.set_item("text", value.get_item("text")?)?;
            entry.set_item("recorded_at", get(&value, "source_observed_at")?)?;
            entry.set_item("epistemic_status", "model_inference_unconfirmed")?;
            entry.set_item("source_refs", sources)?;
            (("observation", id).into_pyobject(py)?.into_any(), entry.into_any())
        } else { continue; };
        if seen.contains(&key)? { continue; }
        seen.add(key)?;
        // Canonical arrays add one comma after the first element. The base object
        // includes the initial single-digit omission count. Never re-encode old entries.
        if entries.len() < limit {
            let base = match size { Some(n) => n, None => encode.call1((&context,))?.len()? };
            let trial = base + encode.call1((&entry,))?.len()? + usize::from(!entries.is_empty());
            if !maximum_bytes.lt(trial + 32 + omitted.max(1).ilog10() as usize)? {
                size = Some(trial);
                entries.append(entry)?;
                continue;
            }
        }
        omitted += 1;
    }
    context.set_item("omitted_by_limit", omitted)?;
    Ok((context, excluded(&facts, entries.as_any(), &heads, &replaced)?))
}

#[pyfunction]
fn owner_card_evidence<'p>(memory: &Obj<'p>, installation_id: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = memory.py();
    let api = py.import(API)?;
    let hash = api.getattr("canonical_sha256")?;
    let (context, _) = person_projection(memory, 8192usize.into_pyobject(py)?.as_any())?;
    let recall = memory.getattr("recall")?;
    let principal = recall.getattr("principal_id")?;
    let entries = PyList::empty(py);
    for item in context.as_any().get_item("entries")?.try_iter()? {
        let item = item?;
        let row = PyDict::new(py);
        row.set_item("source_sha256", hash.call1((item.get_item("source_refs")?,))?)?;
        for key in ["recorded_at", "epistemic_status", "outcome", "review_at", "kind"] {
            row.set_item(key, get(&item, key)?)?;
        }
        entries.append(row)?;
    }
    let result = PyDict::new(py);
    let scope = PyList::new(py, [recall.getattr("tenant_id")?, installation_id.clone(), principal.clone()])?;
    result.set_item("contract", "EvaOwnerPersonCard/v2")?;
    result.set_item("updated_at", context.as_any().get_item("as_of")?)?;
    result.set_item("owner_principal_sha256", api.getattr("hashlib")?.call_method1("sha256",
        (principal.call_method0("encode")?,))?.call_method0("hexdigest")?)?;
    result.set_item("scope_sha256", hash.call1((scope,))?)?;
    result.set_item("fact_count", entries.len())?;
    result.set_item("entries", entries)?;
    result.set_item("is_execution_permission", false)?;
    Ok(result)
}

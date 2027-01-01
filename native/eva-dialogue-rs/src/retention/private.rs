//! On every cache hit, re-authorize all contributors to derived observations.
//! Keep original host evidence separate from provisional model interpretations.
use super::*;
use pyo3::types::{PyList, PyTuple};
use std::collections::{BTreeSet, HashMap, HashSet};
const HS: &str = "eva.adapters.projection.hindsight";
const HUMAN: &str = "eva.application.human_understanding";
type Ref = (String, String, String);
type Sources<'p> = HashMap<Ref, Obj<'p>>;
fn reference(row: &Obj<'_>) -> PyResult<Ref> {
    Ok((
        row.get_item("principal_id")?.extract()?,
        row.get_item("source_ref")?.extract()?,
        row.get_item("evidence_ref")?.extract()?,
    ))
}
fn triple<'p>(py: Python<'p>, key: &Ref) -> PyResult<Bound<'p, PyTuple>> {
    (&key.0, &key.1, &key.2).into_pyobject(py)
}
fn contributions(items: &Obj<'_>, primary: &Ref) -> PyResult<Vec<Ref>> {
    if !items.is_instance_of::<PyList>() || !(1..=3).contains(&items.len()?) {
        return Ok(vec![]);
    }
    let mut refs = vec![];
    for item in items.try_iter()? {
        let item = item?;
        if !item.is_instance_of::<PyDict>() {
            return Ok(vec![]);
        }
        let Ok(key) = reference(&item) else { return Ok(vec![]) };
        if refs.contains(&key)
            || [&key.0, &key.1, &key.2].iter().any(|s| s.is_empty() || s.chars().count() > 1024)
        {
            return Ok(vec![]);
        }
        refs.push(key);
    }
    if !refs.contains(primary) {
        refs.clear();
    }
    Ok(refs)
}

struct Learning<'p> {
    api: Bound<'p, PyModule>,
    limit: usize,
    used: HashSet<Ref>,
    records: HashSet<Ref>,
}
impl<'p> Learning<'p> {
    fn is(&self, key: &Ref) -> PyResult<bool> {
        self.api.call_method1("is_human_understanding_reference", (&key.2,))?.is_truthy()
    }
    fn value(&mut self, key: &Ref, source: &Obj<'p>) -> PyResult<Option<Bound<'p, PyDict>>> {
        let py = source.py();
        let context = match self.api.call_method1("current_learning_chain", (triple(py, key)?, source)) {
            Ok(context) => context,
            Err(e)
                if e.is_instance_of::<pyo3::exceptions::PyValueError>(py)
                    || e.is_instance_of::<pyo3::exceptions::PyKeyError>(py)
                    || e.is_instance_of::<pyo3::exceptions::PyTypeError>(py) =>
            {
                return Ok(None)
            }
            Err(e) => return Err(e),
        };
        let rows = context.get_item("records")?;
        let mut added = HashSet::new();
        for (i, row) in rows.try_iter()?.enumerate() {
            let row = row?;
            let k = (
                key.0.clone(),
                row.get_item("source_ref")?.extract()?,
                row.get_item("evidence_ref")?.extract()?,
            );
            if i == 0 && self.used.contains(&k) {
                return Ok(None);
            }
            added.insert(k);
        }
        if self.records.union(&added).count() > self.limit {
            return Ok(None);
        }
        let head = rows.get_item(0)?;
        self.used.insert((
            key.0.clone(),
            head.get_item("source_ref")?.extract()?,
            head.get_item("evidence_ref")?.extract()?,
        ));
        self.records.extend(added);
        let record = head.get_item("record")?;
        let value = PyDict::new(py);
        value.set_item("text", record.get_item("interpretation")?)?;
        value.set_item("source_observed_at", record.get_item("recorded_at")?)?;
        value.set_item("semantic_trust", "model_inference_unconfirmed")?;
        value.set_item("learning_context", context)?;
        Ok(Some(value))
    }
}
fn resolve<'p>(
    owner: &Obj<'p>,
    query: &Obj<'p>,
    refs: &[Ref],
    learning: &Learning<'p>,
) -> PyResult<(Sources<'p>, Obj<'p>, Obj<'p>)> {
    let py = query.py();
    let api = py.import(HS)?;
    let feedback = py.import("eva.application.preference_feedback")?;
    let request = PyTuple::new(py, refs.iter().map(|r| (&r.0, &r.1, &r.2)))?;
    let resolved = owner.call_method1("_private_source_resolver", (query, request))?;
    let bundled = resolved.is_instance(&api.getattr("PrivateSources")?)?;
    let items = if bundled { resolved.getattr("documents")? } else { resolved.clone() };
    valid(items.len()? <= 3 + learning.limit, "original and learning source count differs")?;
    let principals = owner.call_method1("_private_recall_principals", (query,))?;
    let mut count = 0;
    let mut available = HashMap::new();
    for row in feedback.call_method1("without_local_adjustments", (items,))?.try_iter()? {
        let row = row?;
        let key = reference(&row)?;
        if !learning.is(&key)? {
            count += 1;
            valid(count <= 3 && refs.contains(&key), "original source scope differs")?;
        }
        let truncated = row.get_item("truncated")?;
        let compact = get(&row, "raw_state")?.eq("compacted")?;
        if compact {
            valid(
                get(&row, "text")?.is_none()
                    && !truncated.is_truthy()?
                    && hash(&row.get_item("content_sha256")?),
                "compacted source provenance differs",
            )?;
            api.call_method1("_canonical_timestamp", (row.get_item("compacted_at")?,))?;
        } else {
            let text = row.get_item("text")?;
            valid(
                text.is_instance_of::<PyString>() && (1..=4096).contains(&text.len()?),
                "original source scope differs",
            )?;
        }
        let at = row.get_item("occurred_at")?;
        valid(
            principals.contains(&key.0)?
                && row.get_item("project_id")?.eq(query.getattr("project_id")?)?
                && truncated.is_instance_of::<PyBool>()
                && at.is_instance_of::<PyString>(),
            "original source scope differs",
        )?;
        api.call_method1("_canonical_timestamp", (at,))?;
        available.insert(key, row);
    }
    let hint = if bundled {
        feedback.call_method1("preference_hint", (query, resolved.getattr("exchanges")?, &principals))?
    } else {
        py.None().into_bound(py)
    };
    Ok((available, hint, principals))
}
fn updated<'p>(item: &Obj<'p>, fields: &Bound<'p, PyDict>) -> PyResult<Obj<'p>> {
    let kwargs = PyDict::new(item.py());
    kwargs.set_item("update", fields)?;
    item.call_method("model_copy", (), Some(&kwargs))
}
pub(super) fn current_sources<'p>(
    py: Python<'p>,
    owner: &Obj<'p>,
    query: &Obj<'p>,
    memory: &Obj<'p>,
    checked: &mut Option<Obj<'p>>,
) -> PyResult<(Obj<'p>, Bound<'p, PyTuple>, Obj<'p>)> {
    let api = py.import(HS)?;
    let human = py.import(HUMAN)?;
    let mut learning = Learning {
        limit: human.getattr("MAX_LEARNING_RECORDS")?.extract()?,
        api: human,
        used: HashSet::new(),
        records: HashSet::new(),
    };
    let private = query.getattr("audience")?.getattr("kind")?.eq("private_person")?;
    let mut known = HashSet::new();
    let mut facts = vec![];
    let mut refs = vec![];
    let mut seen = HashSet::new();
    for fact in memory.getattr("confirmed_facts")?.try_iter()? {
        let fact = fact?;
        let value = fact.getattr("value")?;
        let data = if let Ok(dict) = value.cast::<PyDict>() { dict.copy()? } else { PyDict::new(py) };
        let mut host = get(&data, "original_source")?;
        if !host.is_truthy()? {
            host = get(&data, "source_provenance")?;
        }
        if host.is_instance_of::<PyDict>() {
            if let Ok(key) = reference(&host) {
                known.insert(key);
            }
        }
        for name in ["original_source", "source_provenance", "learning_context", "observation_sources"] {
            if data.contains(name)? {
                data.del_item(name)?;
            }
        }
        let provenance = data.get_item("reference_provenance")?.unwrap_or_else(|| PyDict::new(py).into_any());
        let original =
            |key: &str| provenance.call_method1("get", (key, fact.getattr(key)?))?.extract::<String>();
        let key = (
            fact.getattr("subject")?.extract::<String>()?,
            original("source_ref")?,
            original("evidence_ref")?,
        );
        let learned = learning.is(&key)?;
        let observation = if fact.getattr("predicate")?.eq("memory.observation")? && !learned {
            Some(contributions(&get(&data, "observation_source_refs")?, &key)?)
        } else {
            None
        };
        for r in observation.as_deref().unwrap_or(std::slice::from_ref(&key)) {
            if seen.insert(r.clone()) {
                refs.push(r.clone());
            }
        }
        facts.push((fact, key, learned, observation, value.is_instance_of::<PyDict>().then_some(data)));
    }
    let mut resolved = false;
    let mut sources = HashMap::new();
    let mut hint = py.None().into_bound(py);
    if private && !owner.getattr("_private_source_resolver")?.is_none() {
        match resolve(owner, query, &refs, &learning) {
            Ok((rows, preference, principals)) => {
                sources = rows;
                hint = preference;
                *checked = Some(principals);
                resolved = true;
            }
            Err(e) if e.is_instance_of::<pyo3::exceptions::PyException>(py) => {
                api.getattr("_LOGGER")?
                    .call_method1("debug", ("Original private memory sources unavailable",))?;
            }
            Err(e) => return Err(e),
        }
    }
    let mut recall = memory.getattr("recall")?;
    let excluded = py.import("builtins")?.call_method1("dict", (recall.getattr("excluded_reasons")?,))?;
    let mut enriched = vec![];
    let count = facts.len();
    let mut consumed = HashSet::new();
    for (fact, key, learned, observation, data) in facts {
        let id = fact.getattr("fact_id")?;
        if resolved
            && !learned
            && observation.is_none()
            && known.contains(&key)
            && !sources.contains_key(&key)
        {
            excluded.set_item(id, "known_source_unavailable")?;
            continue;
        }
        let source = if let Some(items) = observation.filter(|_| private) {
            if items.is_empty() || items.iter().any(|k| !sources.contains_key(k)) {
                excluded.set_item(id, "observation_source_unavailable")?;
                continue;
            }
            if let Some(value) = &data {
                value.set_item("observation_sources", PyList::new(py, items.iter().map(|k| &sources[k]))?)?;
            }
            sources.get(&key)
        } else if learned || consumed.insert(key.clone()) {
            sources.get(&key)
        } else {
            None
        };
        let changes = PyDict::new(py);
        if learned {
            let Some(source) = source else {
                excluded.set_item(id, "learning_source_unavailable")?;
                continue;
            };
            let Some(value) = learning.value(&key, source)? else {
                excluded.set_item(id, "learning_source_unavailable")?;
                continue;
            };
            if let Some(data) = &data {
                data.call_method1("update", (value,))?;
            }
            changes.set_item("trust", "host_policy")?;
        }
        if let Some(value) = data {
            if let Some(source) = source {
                let name = if get(source, "raw_state")?.eq("compacted")? {
                    "source_provenance"
                } else {
                    "original_source"
                };
                value.set_item(name, source)?;
            }
            changes.set_item("value", value)?;
        }
        enriched.push(if changes.is_empty() { fact } else { updated(&fact, &changes)? });
    }
    let mut remaining = vec![];
    for (key, source) in &sources {
        if !consumed.contains(key) && learning.is(key)? {
            remaining.push((source.get_item("occurred_at")?.extract::<String>()?, key));
        }
    }
    remaining.sort_unstable();
    let mut added = vec![];
    let maximum = query.getattr("maximum_facts")?.extract::<usize>()?;
    for (_, key) in remaining.into_iter().rev() {
        if enriched.len() >= maximum {
            break;
        }
        let source = &sources[key];
        let Some(value) = learning.value(key, source)? else {
            continue;
        };
        let id =
            format!("learning-source:{}", canonical(PyList::new(py, [&key.0, &key.1, &key.2])?.as_any())?);
        let fact = PyDict::new(py);
        fact.set_item("fact_id", &id)?;
        fact.set_item("subject", &key.0)?;
        fact.set_item("predicate", "memory.observation")?;
        fact.set_item("source_ref", &key.1)?;
        fact.set_item("evidence_ref", &key.2)?;
        fact.set_item("observed_at", get(&value, "source_observed_at")?)?;
        fact.set_item("trust", "host_policy")?;
        value.set_item("original_source", source)?;
        fact.set_item("value", value)?;
        enriched.push(py.import("eva.contracts.planning")?.call_method("ConfirmedFact", (), Some(&fact))?);
        let entry = PyDict::new(py);
        entry.set_item("rank", 1)?;
        entry.set_item("fact_id", &id)?;
        entry.set_item("source_event_ids", PyList::new(py, [&key.1])?)?;
        entry.set_item("trust", "model_inference_unconfirmed")?;
        entry.set_item("ranking_reason", "current_scoped_learning_source")?;
        added.push(py.import("eva.contracts.memory")?.call_method("RecalledFact", (), Some(&entry))?);
    }
    if !added.is_empty() || enriched.len() != count {
        let mut ids = BTreeSet::new();
        for fact in &enriched {
            ids.insert(fact.getattr("fact_id")?.extract::<String>()?);
        }
        let selected = PyList::empty(py);
        for item in recall.getattr("selected")?.try_iter()?.chain(added.into_iter().map(Ok)) {
            let item = item?;
            if !ids.contains(&item.getattr("fact_id")?.extract::<String>()?) {
                continue;
            }
            let rank = PyDict::new(py);
            rank.set_item("rank", selected.len() + 1)?;
            selected.append(updated(&item, &rank)?)?;
        }
        let changes = PyDict::new(py);
        changes.set_item("selected", selected)?;
        changes.set_item("excluded_reasons", excluded)?;
        changes.set_item("admitted_fact_ids_sha256", canonical(PyList::new(py, ids)?.as_any())?)?;
        recall = updated(&recall, &changes)?;
    }
    Ok((recall, PyTuple::new(py, enriched)?, hint))
}

//! Learning revisions are validated against one open, read-only snapshot.
//! A newer invalid or erased revision blocks fallback to the old interpretation.
use super::*;
use pyo3::types::{PyList, PyTuple};
use std::collections::{BTreeSet, HashMap, HashSet};
const HUMAN: &str = "eva.application.human_understanding";
const PEOPLE: &str = "eva.adapters.postgres.people_memory_overview";
type Ref = (String, String, String);
type Edges = HashMap<Ref, Option<BTreeSet<(String, String)>>>;
mod private;
pub(super) use private::verify;
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    private::register(m)?;
    m.add_function(wrap_pyfunction!(retention_successors, m)?)?;
    m.add_function(wrap_pyfunction!(retention_learning, m)?)?;
    m.add_function(wrap_pyfunction!(retention_references, m)?)
}

fn parse<'p>(py: Python<'p>, text: &Obj<'p>, evidence: &Obj<'p>) -> PyResult<Obj<'p>> {
    let kwargs = PyDict::new(py);
    kwargs.set_item("evidence_ref", evidence)?;
    py.import(HUMAN)?.call_method("parse_human_understanding_record", (text,), Some(&kwargs))
}

#[pyfunction]
fn retention_successors<'p>(py: Python<'p>, rows: &Obj<'p>) -> PyResult<Bound<'p, PyDict>> {
    let api = py.import(HUMAN)?;
    let limit = api.getattr("MAX_LEARNING_RECORDS")?.extract::<usize>()? * 2;
    let valid_ref = api.getattr("is_human_understanding_reference")?;
    let mut edges = Edges::new();
    for row in rows.try_iter()? {
        let row = row?;
        let payload = row.getattr("payload")?;
        let expected = py
            .import("builtins")?
            .call_method1("bytes", (row.getattr("payload_sha256")?,))?
            .call_method0("hex")?;
        if canonical(&payload)?.ne(expected)? {
            return Err(PyErr::from_value(
                py.import(PEOPLE)?
                    .call_method1("PeopleMemoryOverviewError", ("learning successor hash differs",))?,
            ));
        }
        let value = payload.get_item("data")?;
        let ev = get(&value, "evidence_ref")?;
        let link = if row.getattr("event_type")?.eq("HUMAN_UNDERSTANDING_ADMITTED")? {
            value.clone()
        } else {
            match parse(py, &get(&value, "content")?, &ev) {
                Ok(record) => record,
                Err(err) if err.is_instance_of::<pyo3::exceptions::PyValueError>(py) => continue,
                Err(err) => return Err(err),
            }
        };
        let (Ok(person), Ok(src), Ok(proof)) = (
            get(&value, "principal_id")?.extract::<String>(),
            get(&link, "previous_source_ref")?.extract::<String>(),
            get(&link, "previous_evidence_ref")?.extract::<String>(),
        ) else {
            continue;
        };
        let set = edges.entry((person, src, proof)).or_insert_with(|| Some(BTreeSet::new()));
        if let Some(refs) = set {
            if let Ok(source) = get(&value, "source_ref")?.extract::<String>() {
                if valid_ref.call1((&ev,))?.is_truthy()? {
                    refs.insert((source, ev.extract()?));
                    if refs.len() <= limit {
                        continue;
                    }
                }
            }
            *set = None;
        }
    }
    let result = PyDict::new(py);
    for (key, refs) in edges {
        if let Some(values) = refs {
            result.set_item(key, PyTuple::new(py, values)?)?;
        } else {
            result.set_item(key, py.None())?;
        }
    }
    Ok(result)
}

struct Snapshot<'a, 'p> {
    owner: &'a Obj<'p>,
    conn: &'a Obj<'p>,
    query: &'a Obj<'p>,
    now: &'a Obj<'p>,
    auth: &'a Obj<'p>,
    edges: &'a Obj<'p>,
    cache: &'a Obj<'p>,
    limit: usize,
}
impl<'p> Snapshot<'_, 'p> {
    fn load(&self, reference: &Bound<'p, PyTuple>, initial: Option<&Obj<'p>>) -> PyResult<Obj<'p>> {
        let py = self.owner.py();
        let found = if let Some(doc) = initial.filter(|v| !v.is_none()) {
            doc.clone()
        } else if !self.cache.is_none() && self.cache.contains(reference)? {
            return self.cache.get_item(reference);
        } else {
            let args = PyDict::new(py);
            args.set_item("now", self.now)?;
            args.set_item("limit", 1)?;
            args.set_item("selected_refs", (reference,))?;
            args.set_item("selected_query", self.query)?;
            args.set_item("_connection", self.conn)?;
            args.set_item("_learning_document", true)?;
            args.set_item("_verified_auth", self.auth)?;
            self.owner.call_method("_read", (), Some(&args))?
        };
        if !self.cache.is_none() {
            self.cache.set_item(reference, &found)?;
        }
        Ok(found)
    }

    fn chain(&self, start: &Ref, first: Option<&Obj<'p>>) -> PyResult<Option<Bound<'p, PyList>>> {
        let py = self.owner.py();
        let mut current = start.clone();
        let mut seen = HashSet::new();
        let records = PyList::empty(py);
        let mut child: Option<Obj<'p>> = None;
        while records.len() < self.limit && seen.insert(current.clone()) {
            let reference = (&current.0, &current.1, &current.2).into_pyobject(py)?;
            let found = self.load(&reference, if records.is_empty() { first } else { None })?;
            if found.is_none() {
                return Ok(None);
            }
            let doc = found.get_item(0)?;
            let args = PyDict::new(py);
            for k in [
                "tenant_id",
                "installation_id",
                "principal_id",
                "conversation_id",
                "source_ref",
                "evidence_ref",
            ] {
                args.set_item(k, doc.getattr(k)?)?;
            }
            let parsed =
                parse(py, &doc.getattr("content")?, &doc.getattr("evidence_ref")?).and_then(|record| {
                    let id =
                        py.import(HUMAN)?.call_method("human_understanding_document_id", (), Some(&args))?;
                    Ok((record, id))
                });
            let (record, id) = match parsed {
                Ok(value) => value,
                Err(err) if err.is_instance_of::<pyo3::exceptions::PyValueError>(py) => return Ok(None),
                Err(err) => return Err(err),
            };
            let at = record.get_item("recorded_at")?;
            if doc.getattr("trust")?.ne("model_inference_unconfirmed")?
                || doc.getattr("document_id")?.ne(id)?
                || at.ne(doc.getattr("occurred_at")?)?
                || at.ne(found.get_item(2)?)?
                || record.get_item("source_text_sha256")?.ne(found.get_item(1)?)?
            {
                return Ok(None);
            }
            if let Some(newer) = &child {
                if record.get_item("kind")?.ne(newer.get_item("kind")?)?
                    || at.ge(newer.get_item("recorded_at")?)?
                {
                    return Ok(None);
                }
            } else {
                let purpose = self.query.getattr("query_purpose")?;
                if purpose.ne("human_understanding")?
                    && purpose.ne("owner_memory_view")?
                    && py
                        .import("eva.application.preference_feedback")?
                        .call_method1("unavailable_preference", (found.get_item(3)?, &record))?
                        .is_truthy()?
                {
                    return Ok(None);
                }
            }
            let item = PyDict::new(py);
            item.set_item("source_ref", &current.1)?;
            item.set_item("evidence_ref", &current.2)?;
            item.set_item("record", &record)?;
            records.append(item)?;
            let prev = record.get_item("previous_source_ref")?;
            if prev.is_none() {
                return Ok(Some(records));
            }
            current.1 = prev.extract()?;
            current.2 = record.get_item("previous_evidence_ref")?.extract()?;
            child = Some(record);
        }
        Ok(None)
    }
    fn successors(&self, head: &Obj<'p>, person: &str) -> PyResult<Obj<'p>> {
        let py = head.py();
        let source = head.get_item("source_ref")?;
        let proof = head.get_item("evidence_ref")?;
        if !self.edges.is_none() {
            return self.edges.call_method1("get", ((person, source, proof), PyTuple::empty(py)));
        }
        let args = PyDict::new(py);
        args.set_item("principal_id", person)?;
        args.set_item("source_ref", source)?;
        args.set_item("evidence_ref", proof)?;
        args.set_item("now", self.now)?;
        self.owner.call_method("_learning_successors", (self.conn, self.query), Some(&args))
    }
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn retention_learning<'p>(
    py: Python<'p>,
    owner: &Obj<'p>,
    connection: &Obj<'p>,
    query: &Obj<'p>,
    start: Ref,
    now: &Obj<'p>,
    follow: bool,
    auth: &Obj<'p>,
    edges: &Obj<'p>,
    initial: &Obj<'p>,
    cache: &Obj<'p>,
) -> PyResult<Option<Bound<'p, PyDict>>> {
    let limit = py.import(HUMAN)?.getattr("MAX_LEARNING_RECORDS")?.extract::<usize>()?;
    let snapshot = Snapshot { owner, conn: connection, query, now, auth, edges, cache, limit };
    let Some(mut chain) = snapshot.chain(&start, Some(initial))? else { return Ok(None) };
    for _ in 0..limit {
        let refs = if follow {
            snapshot.successors(&chain.get_item(0)?, &start.0)?
        } else {
            PyTuple::empty(py).into_any()
        };
        if refs.is_none() {
            return Ok(None);
        }
        if !refs.is_truthy()? {
            let result = PyDict::new(py);
            result.set_item("contract", "EvaHumanUnderstandingContext/v1")?;
            result.set_item("records", chain)?;
            return Ok(Some(result));
        }
        let mut best = None;
        for pair in refs.try_iter()? {
            let (source, evidence) = pair?.extract::<(String, String)>()?;
            let next = (start.0.clone(), source, evidence);
            let Some(revised) = snapshot.chain(&next, None)? else { return Ok(None) };
            let mut found = false;
            for item in revised.iter() {
                if item.get_item("source_ref")?.eq(&start.1)? && item.get_item("evidence_ref")?.eq(&start.2)?
                {
                    found = true;
                    break;
                }
            }
            if !found {
                return Ok(None);
            }
            let head = revised.get_item(0)?;
            let rank = (
                head.get_item("record")?.get_item("recorded_at")?.extract::<String>()?,
                head.get_item("evidence_ref")?.extract::<String>()?,
            );
            if best.as_ref().is_none_or(|old| &rank > old) {
                chain = revised;
                best = Some(rank);
            }
        }
    }
    Ok(None)
}

#[pyfunction]
fn retention_references<'p>(
    py: Python<'p>,
    owner: &Obj<'p>,
    query: &Obj<'p>,
    requested: &Obj<'p>,
    person: &Obj<'p>,
    alias: &Obj<'p>,
    write: bool,
) -> PyResult<Option<Bound<'p, PyTuple>>> {
    let principal = query.getattr("principal_id")?;
    let audience = query.getattr("audience")?;
    let conversation = query.getattr("conversation_id")?;
    let text = conversation.extract::<&str>().ok();
    if query.getattr("tenant_id")?.ne(owner.getattr("_tenant")?)?
        || query.getattr("installation_id")?.ne(owner.getattr("_installation")?)?
        || audience.getattr("kind")?.ne("private_person")?
        || audience.getattr("principal_id")?.ne(&principal)?
        || (principal.ne(person)? && (alias.is_none() || principal.ne(alias)? || conversation.ne(alias)?))
        || text.is_some_and(|s| s.starts_with("telegram:-") || s.starts_with("household:"))
    {
        return Ok(None);
    }
    let project = query.getattr("project_id")?;
    let scope = query.getattr("scope")?;
    if write {
        let exact = PyDict::new(py);
        exact.set_item("kind", "private")?;
        if text.is_none_or(|s| s.starts_with("initiative-task:"))
            || scope.ne(&exact)?
            || (!project.is_none() && !bounded(&project, 200))
        {
            return Ok(None);
        }
        return Ok(Some(PyTuple::empty(py)));
    }
    let bad = "selected private memory source references are invalid";
    valid(requested.is_instance_of::<PyTuple>() && requested.len()? <= 32, bad)?;
    let mut unique = HashSet::new();
    let mut keys = HashSet::new();
    let mut selected = Vec::new();
    for reference in requested.try_iter()? {
        let reference = reference?;
        valid(reference.is_instance_of::<PyTuple>() && reference.len()? == 3, bad)?;
        for part in reference.try_iter()? {
            let part = part?;
            valid(part.is_instance_of::<PyString>() && (1..=1024).contains(&part.len()?), bad)?;
        }
        let pid = reference.get_item(0)?;
        if pid.ne(person)? && pid.ne(alias)? {
            continue;
        }
        let key = reference.extract::<Ref>()?;
        let source = (key.0.clone(), key.1.clone());
        if (keys.len() < 3 || keys.contains(&source)) && unique.insert(key) {
            keys.insert(source);
            selected.push(reference);
        }
    }
    let binding = get(&scope, "observation_binding_sha256")?;
    valid(binding.is_none() || hash(&binding), "selected private source observation binding is invalid")?;
    valid(project.is_none() || bounded(&project, 200), "selected private source project is invalid")?;
    Ok(Some(PyTuple::new(py, selected)?))
}

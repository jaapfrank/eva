//! Private batch identity, settlement and document proof, independent of HTTP.
use super::*;
use pyo3::types::PyBool;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(memory_dream_documents, m)?)?;
    m.add_function(wrap_pyfunction!(memory_dream_operation, m)?)?;
    m.add_function(wrap_pyfunction!(memory_dream_count, m)?)
}

#[pyfunction]
fn memory_dream_documents<'p>(py: Python<'p>, documents: &Obj<'p>) -> PyResult<Bound<'p, PyList>> {
    if !(1..=32).contains(&documents.len()?) {
        return scope_error(py, "dream batch must contain 1..32 documents");
    }
    let first = documents.get_item(0)?;
    let owner = first.getattr("audience")?.getattr("audience_id")?;
    let day = first.getattr("occurred_at")?.extract::<String>()?.chars().take(10).collect::<String>();
    let mut ids = HashSet::new();
    let mut bytes = 0;
    let mut rows = Vec::with_capacity(documents.len()?);
    const ERROR: &str = "dream batch is not bounded ordinary private evidence";
    for doc in documents.try_iter()? {
        let doc = doc?;
        for field in ["tenant_id", "installation_id", "principal_id", "privacy_class"] {
            if doc.getattr(field)?.ne(first.getattr(field)?)? {
                return scope_error(py, ERROR);
            }
        }
        let audience = doc.getattr("audience")?;
        let id = doc.getattr("document_id")?.extract::<String>()?;
        bytes += doc.getattr("content")?.extract::<&str>()?.len();
        if audience.getattr("audience_id")?.ne(&owner)?
            || audience.getattr("kind")?.ne("private_person")?
            || !doc.getattr("project_id")?.is_none()
            || doc.getattr("trust")?.ne("direct_user")?
            || !doc.hasattr("retention_mode")?
            || doc.getattr("retention_mode")?.ne("dream")?
            || !doc.getattr("occurred_at")?.extract::<&str>()?.chars().take(10).eq(day.chars())
            || id.chars().count() > 512
            || id != format!("{}:exchange:{}", doc.getattr("conversation_id")?, doc.getattr("source_ref")?)
            || !ids.insert(id.clone())
            || bytes > 262144
        {
            return scope_error(py, ERROR);
        }
        rows.push((id, doc));
    }
    rows.sort_unstable_by(|a, b| a.0.cmp(&b.0));
    PyList::new(py, rows.into_iter().map(|(_, doc)| doc))
}

fn uuid(value: &str) -> bool {
    value.len() == 36
        && value.bytes().enumerate().all(|(i, c)| {
            if matches!(i, 8 | 13 | 18 | 23) {
                c == b'-'
            } else {
                matches!(c,b'0'..=b'9'|b'a'..=b'f')
            }
        })
}

#[pyfunction]
fn memory_dream_operation(response: &Obj<'_>, operation: &str) -> PyResult<()> {
    let py = response.py();
    if get(response, "operation_id")?.ne(operation)? {
        return protocol(py, "Hindsight dream operation identity differs");
    }
    let status = get(response, "status")?;
    let completed = match status.extract::<&str>().ok() {
        Some("not_found") => return Ok(()),
        Some("pending" | "processing") => {
            return reject(py, "HindsightProjectionUnavailable", "Hindsight dream operation is still unsettled")
        }
        Some("completed") => true,
        Some("failed") => false,
        _ => return protocol(py, "Hindsight dream operation has no settled child proof"),
    };
    let metadata = get(response, "result_metadata")?;
    let children = get(response, "child_operations")?;
    const ERROR: &str = "Hindsight dream operation has no settled child proof";
    if !metadata.is_instance_of::<PyDict>() || !children.is_instance_of::<PyList>() {
        return protocol(py, ERROR);
    }
    let parent = get(&metadata, "is_parent")?;
    let count = get(&metadata, "num_sub_batches")?;
    if !parent.is_instance_of::<PyBool>()
        || !parent.is_truthy()?
        || !count.is_exact_instance_of::<PyInt>()
        || children.len()? == 0
        || count.ne(children.len()?)?
    {
        return protocol(py, ERROR);
    }
    let mut ids = HashSet::new();
    for child in children.try_iter()? {
        let child = child?;
        if !child.is_instance_of::<PyDict>() {
            return protocol(py, ERROR);
        }
        let status = get(&child, "status")?;
        let Ok(id) = get(&child, "operation_id")?.extract::<String>() else { return protocol(py, ERROR) };
        if (status.ne("completed")? && (completed || status.ne("failed")?)) || !uuid(&id) || !ids.insert(id) {
            return protocol(py, ERROR);
        }
    }
    Ok(())
}

#[pyfunction]
fn memory_dream_count<'p>(record: &Obj<'p>, bank: &str, item: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = record.py();
    let count = get(record, "memory_unit_count")?;
    let tags = get(record, "tags")?;
    let sorted = py.import("builtins")?.getattr("sorted")?;
    const ERROR: &str = "Hindsight dream document evidence differs";
    if get(record, "id")?.ne(item.get_item("document_id")?)?
        || get(record, "bank_id")?.ne(bank)?
        || get(record, "content_hash")?.ne(sha(&item.get_item("content")?)?)?
        || get(record, "document_metadata")?.ne(item.get_item("metadata")?)?
        || !tags.is_instance_of::<PyList>()
        || tags.extract::<Vec<String>>().is_err()
        || sorted.call1((tags,))?.ne(sorted.call1((item.get_item("tags")?,))?)?
        || !record.contains("original_text")?
        || !record.get_item("original_text")?.is_none()
        || !count.is_exact_instance_of::<PyInt>()
        || count.lt(0)?
    {
        return protocol(py, ERROR);
    }
    Ok(count)
}

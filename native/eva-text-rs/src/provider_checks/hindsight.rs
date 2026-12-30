//! Only the adapter owns transport, consent and persistence. Work on one
//! response or one admitted recall at a time, retaining no cross-turn data.
use super::{get, Map, Obj};
use pyo3::prelude::*;
use pyo3::types::{PyByteArray, PyBytes, PyDict, PyList, PyString};
use regex::Regex;
use std::collections::HashSet;
use std::sync::LazyLock;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(hindsight_response, m)?)?;
    m.add_function(wrap_pyfunction!(hindsight_card, m)?)?;
    m.add_function(wrap_pyfunction!(hindsight_selection, m)?)
}

fn failure<T>(py: Python<'_>, kind: &str, message: &str) -> PyResult<T> {
    Err(PyErr::from_value(py.import("eva.adapters.projection.hindsight")?.call_method1(kind, (message,))?))
}

// A missing allowlist selects the soft knowledge-bank protocol. It exposes
// HTTP errors to its caller, but redirects are never followed or decoded.
#[pyfunction]
fn hindsight_response<'p>(
    status: i64,
    read: &Obj<'p>,
    limit: usize,
    allowed: &Obj<'p>,
    method: &str,
    path: &str,
) -> PyResult<Obj<'p>> {
    let py = read.py();
    let protocol = "HindsightProjectionProtocolError";
    if allowed.is_none() {
        if (300..400).contains(&status) {
            return failure(py, protocol, "Hindsight redirect refused");
        }
    } else if status >= 300 && !allowed.contains(status)? {
        let request = format!("Hindsight {method} {path}");
        if status == 429 || (500..600).contains(&status) {
            return failure(
                py,
                "HindsightProjectionUnavailable",
                &format!("{request} is unavailable (HTTP {status})"),
            );
        }
        let mut detail = Vec::new();
        for part in read.call1((2048,))?.try_iter()? {
            let part = part?;
            let bytes = part.extract::<&[u8]>()?;
            detail.extend_from_slice(&bytes[..bytes.len().min(2048 - detail.len())]);
            if detail.len() == 2048 {
                break;
            }
        }
        return failure(
            py,
            protocol,
            &format!("{request} returned HTTP {status}: {}", String::from_utf8_lossy(&detail)),
        );
    }

    // Borrow a single chunk directly. Only fragmented responses require a
    // mutable buffer. Reject a chunk before copying it into that buffer.
    let mut body = PyBytes::new(py, b"").into_any();
    let mut size = 0;
    for chunk in read.call1((limit.saturating_add(1),))?.try_iter()? {
        let chunk = chunk?;
        let n = chunk.cast::<PyBytes>()?.as_bytes().len();
        if n > limit - size {
            return failure(py, protocol, "Hindsight response is too large");
        }
        if size == 0 {
            body = chunk;
        } else if n != 0 {
            if let Ok(first) = body.cast::<PyBytes>() {
                body = PyByteArray::new(py, first.as_bytes()).into_any();
            }
            body.call_method1("extend", (chunk,))?;
        }
        size += n;
    }
    // A strict UTF-8 decode is required. Passing bytes straight to json.loads
    // would silently accept UTF-16, UTF-32 and BOM-prefixed responses.
    body.call_method1("decode", ("utf-8",))
}

#[pyfunction]
fn hindsight_card<'p>(memory: &Obj<'p>) -> PyResult<Bound<'p, PyList>> {
    static TAG: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r" *\| *(?:Involving|Where|When|Context) *:").unwrap());
    let py = memory.py();
    let facts = PyList::empty(py);
    let mut seen = HashSet::new();
    for row in memory.getattr("confirmed_facts")?.try_iter()? {
        let value = row?.getattr("value")?;
        let text = get(&value, "text")?;
        let Ok(text) = text.cast::<PyString>() else { continue };
        // Python split includes its four extra ASCII whitespace controls.
        let line = PyString::new(py, " ").call_method1("join", (text.call_method0("split")?,))?;
        let line = line.extract::<&str>()?;
        let clean = TAG.find(line).map_or(line, |m| &line[..m.start()]);
        if clean.is_empty() {
            continue;
        }
        let mut display = clean.to_owned();
        if let Some((end, _)) = clean.char_indices().nth(360) {
            let start = &clean[..end];
            let cut =
                start.rsplit_once(' ').map_or(start, |(s, _)| s).trim_end_matches([' ', ',', ';', ':', '-']);
            display = format!("{}…", if cut.is_empty() { start } else { cut });
        }
        // Deduplicate what is actually displayed, including long facts
        // with equal visible prefixes, before charging a card slot.
        let key = PyString::new(py, &display).call_method0("casefold")?.extract::<String>()?;
        if seen.insert(key.trim_end_matches('.').to_owned()) {
            facts.append(display)?;
            if facts.len() == 14 {
                break;
            }
        }
    }
    Ok(facts)
}

#[pyfunction]
fn hindsight_selection<'p>(
    query: &Obj<'p>,
    results: &Obj<'p>,
    recall: &Obj<'p>,
    digest: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = query.py();
    let event = PyDict::new(py);
    let scope = PyDict::new(py);
    for name in ["tenant", "installation", "principal"] {
        scope.set_item(name, query.getattr(format!("{name}_id"))?)?;
    }
    scope.set_item("audience", query.getattr("audience")?.getattr("audience_id")?)?;
    scope.set_item("scope", query.getattr("scope")?)?;
    event.set_item("recall_sha256", digest.call1((query.getattr("recall_id")?,))?)?;
    event.set_item("scope_sha256", digest.call1((scope,))?)?;
    event.set_item("query_sha256", digest.call1((query.getattr("query_text")?,))?)?;

    // Each selection and exclusion normally repeats a candidate id. Reuse
    // exactly its canonical digest, never the clear id or the source text.
    let hashes = PyDict::new(py);
    let fingerprint = |id: Obj<'p>| -> PyResult<Obj<'p>> {
        if let Some(hash) = hashes.get_item(&id)? {
            return Ok(hash);
        }
        let hash = digest.call1((&id,))?;
        hashes.set_item(id, &hash)?;
        Ok(hash)
    };
    let candidates = PyList::empty(py);
    for item in results.try_iter()? {
        let item = item?;
        let id = PyString::new(py, "hindsight:").add(item.get_item("id")?)?;
        let kind = get(&item, "type")?;
        let name = match kind.extract::<&str>() {
            Ok(k @ ("world" | "experience" | "observation")) => k,
            _ => "unknown",
        };
        let field = if name == "observation" { "_eva_source_metadata" } else { "metadata" };
        let row = PyDict::new(py);
        row.set_item("fact_sha256", fingerprint(id)?)?;
        row.set_item("memory_type", name)?;
        row.set_item("final_score", item.get_item("scores")?.get_item("final")?)?;
        row.set_item("source_metadata_present", get(&item, field)?.is_instance_of::<PyDict>())?;
        candidates.append(row)?;
    }
    let selected = PyList::empty(py);
    for row in recall.getattr("selected")?.try_iter()? {
        selected.append(fingerprint(row?.getattr("fact_id")?)?)?;
    }
    let excluded = PyDict::new(py);
    for item in recall.getattr("excluded_reasons")?.call_method0("items")?.try_iter()? {
        let item = item?;
        excluded.set_item(fingerprint(item.get_item(0)?)?, item.get_item(1)?)?;
    }
    event.set_item("candidates", candidates)?;
    event.set_item("selected", selected)?;
    event.set_item("explicit_exclusions", excluded)?;
    Ok(event)
}

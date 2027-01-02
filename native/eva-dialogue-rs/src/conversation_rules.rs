//! Conversation evidence policies shared by first execution and durable replay.
//! SQL transactions, authorization and external effects stay in the host adapter.
use super::{
    actions::{unavailable as fail, API},
    Obj,
};
use pyo3::{
    exceptions::{PyKeyError, PyValueError},
    prelude::*,
    types::{PyBool, PyDict, PyList, PyString, PyTuple},
};
mod files;
mod grounding;
use grounding::*;
mod records;
pub(crate) use files::*;
mod journal;
mod receipts;
use journal::*;
pub(crate) use receipts::*;
pub(crate) use records::conversation_record;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(conversation_source, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_hintable, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_repeat, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_plan, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_choice, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_batch, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_checkpoint, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_recent, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_previous_task, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_arguments, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_document, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_current_document, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_receipt, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_record, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_artifact, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_event, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_intent, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_link, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_claim, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_usage, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_committed, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_journal_data, m)?)?;
    m.add_function(wrap_pyfunction!(conversation_compaction, m)?)
}
pub(crate) type Dict<'p> = Bound<'p, PyDict>;
pub(crate) fn get<'p>(d: &Obj<'p>, k: &str) -> PyResult<Obj<'p>> {
    d.call_method1("get", (k,))
}
pub(crate) fn has(d: &Obj<'_>, keys: &[&str]) -> PyResult<bool> {
    for k in keys {
        if !d.contains(*k)? {
            return Ok(false);
        }
    }
    Ok(true)
}
pub(crate) fn require(ok: bool, py: Python<'_>, msg: &str) -> PyResult<()> {
    if ok {
        Ok(())
    } else {
        fail(py, msg)
    }
}
fn exact(d: &Obj<'_>, keys: &[&str], msg: &str) -> PyResult<()> {
    require(d.len()? == keys.len() && has(d, keys)?, d.py(), msg)
}
pub(crate) fn string(v: &Obj<'_>) -> PyResult<bool> {
    Ok(v.is_instance_of::<PyString>() && v.is_truthy()?)
}
fn text<'p>(v: &Obj<'p>, limit: usize, msg: &str) -> PyResult<Obj<'p>> {
    if !string(v)? || v.len()? > limit {
        return fail(v.py(), msg);
    }
    let s = v.call_method0("strip")?;
    require(s.is_truthy()?, v.py(), msg)?;
    Ok(s)
}
pub(crate) fn attrs<'p>(d: &Dict<'p>, v: &Obj<'p>, keys: &[&str]) -> PyResult<()> {
    for k in keys {
        d.set_item(*k, v.getattr(*k)?)?;
    }
    Ok(())
}
pub(crate) fn copy<'p>(d: &Dict<'p>, v: &Obj<'p>, keys: &[&str]) -> PyResult<()> {
    for k in keys {
        d.set_item(*k, get(v, k)?)?;
    }
    Ok(())
}
fn same(d: &Obj<'_>, t: &Obj<'_>, keys: &[&str]) -> PyResult<bool> {
    for k in keys {
        if get(d, k)?.ne(t.getattr(*k)?)? {
            return Ok(false);
        }
    }
    Ok(true)
}
fn checked<T>(py: Python<'_>, result: PyResult<T>, msg: &str) -> PyResult<T> {
    match result {
        Err(err) if err.is_instance_of::<PyValueError>(py) || err.is_instance_of::<PyKeyError>(py) => {
            let conflict = PyErr::from_value(py.import(API)?.call_method1("ConversationConflict", (msg,))?);
            conflict.set_cause(py, Some(err));
            Err(conflict)
        }
        other => other,
    }
}
const DOCUMENT: &[&str] = &["content", "filename", "mode", "status", "title"];
const PERSONAL: &[&str] = &["title", "motivation", "next_exploration"];
const SCOPE: &[&str] = &["conversation_id", "principal_id", "project_id"];
const BATCH: &[&str] = &["destination_directory", "source_directory"];
#[pyfunction]
fn conversation_event<'p>(event: &Obj<'p>) -> PyResult<Obj<'p>> {
    let payload = event.getattr("payload")?;
    if payload.is_instance_of::<PyDict>() {
        let data = get(&payload, "data")?;
        if data.is_instance_of::<PyDict>() {
            return Ok(data);
        }
    }
    fail(event.py(), "personal intent event data is malformed")
}
#[pyfunction]
fn conversation_arguments<'p>(kind: &str, raw: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = raw.py();
    let d = PyDict::new(py);
    match kind {
        "personal" => {
            exact(raw, PERSONAL, "personal interest has wrong fields")?;
            for k in PERSONAL {
                let limit = if *k == "title" { 160 } else { 800 };
                d.set_item(*k, text(&raw.get_item(*k)?, limit, &format!("personal interest {k} is invalid"))?)?;
            }
        }
        "correction" => {
            exact(raw, &["corrected_name"], "observation identity correction has wrong fields")?;
            let value = raw.get_item("corrected_name")?;
            let msg = "observation identity name is invalid";
            let name = text(&value, 120, msg)?;
            require(!value.extract::<&str>()?.bytes().any(|b| b < 32), py, msg)?;
            d.set_item("corrected_name", name)?;
        }
        "research" => {
            for (key, valid, msg) in [
                ("research_mode", &["topic", "comparison"][..], "current research mode is invalid"),
                (
                    "public_review",
                    &["public_unlinked", "uncertain", "not_applicable"][..],
                    "current research public input review is invalid",
                ),
            ] {
                if raw.contains(key)? {
                    require(raw.get_item(key)?.extract::<&str>().is_ok_and(|s| valid.contains(&s)), py, msg)?;
                }
            }
            let optional = ["research_mode", "public_review", "options"];
            let mut size = 2;
            for k in optional {
                size += usize::from(raw.contains(k)?);
            }
            require(
                raw.len()? == size && has(raw, &["question", "title"])?,
                py,
                "current research has wrong fields",
            )?;
            for (k, n) in [("question", 2000), ("title", 200)] {
                d.set_item(k, text(&raw.get_item(k)?, n, "current research arguments are invalid")?)?;
            }
            for k in ["research_mode", "public_review"] {
                if raw.contains(k)? {
                    d.set_item(k, raw.get_item(k)?)?;
                }
            }
            if raw.contains("options")? {
                let opts = raw.get_item("options")?;
                let msg = "current research options are invalid";
                require(opts.is_instance_of::<PyList>() && (1..=5).contains(&opts.len()?), py, msg)?;
                let choices = PyList::empty(py);
                for option in opts.try_iter()? {
                    choices.append(text(&option?, 120, msg)?)?;
                }
                d.set_item("options", choices)?;
            }
        }
        "document" => {
            exact(raw, DOCUMENT, "documenttaakvelden verschillen")?;
            require(
                matches!(
                    raw.get_item("mode")?.extract::<&str>(),
                    Ok("start_new" | "continue_current" | "replace_current")
                ),
                py,
                "documenttaakmodus is ongeldig",
            )?;
            require(
                matches!(raw.get_item("status")?.extract::<&str>(), Ok("active" | "completed")),
                py,
                "documenttaakstatus is ongeldig",
            )?;
            let title = text(&raw.get_item("title")?, 200, "documenttaaktitel is ongeldig")?;
            let filename = raw.get_item("filename")?;
            let stem = filename.extract::<&str>().ok().and_then(|s| s.strip_suffix(".md")).unwrap_or("");
            require(
                (1..=116).contains(&stem.len())
                    && stem.starts_with(|c: char| c.is_ascii_alphanumeric())
                    && stem.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b"._-".contains(&b)),
                py,
                "documenttaakbestandsnaam is ongeldig",
            )?;
            let content = raw.get_item("content")?;
            let msg = "documenttaakinhoud is ongeldig";
            text(&content, 131072, msg)?;
            require(content.call_method0("encode")?.len()? <= 131072, py, msg)?;
            copy(&d, raw, &["content", "filename", "mode", "status"])?;
            d.set_item("title", title)?;
        }
        "edit" | "batch" | "repository" => {
            let (keys, fields, bad) = match kind {
                "edit" => (
                    &["new_text", "old_text", "target_path", "test_manifest_path"][..],
                    "validated file edit fields differ",
                    "validated file edit value is invalid",
                ),
                "batch" => (BATCH, "bestandsbatchvelden verschillen", "bestandsbatchdirectory is ongeldig"),
                _ => (
                    &["project_directory"][..],
                    "repository improvement fields differ",
                    "repository improvement project is invalid",
                ),
            };
            exact(raw, keys, fields)?;
            for k in keys {
                let value = raw.get_item(*k)?;
                require(string(&value)?, py, bad)?;
                let n = if kind == "edit" { value.call_method0("encode")?.len()? } else { value.len()? };
                let max = if kind == "batch" {
                    200
                } else if matches!(*k, "new_text" | "old_text") {
                    8192
                } else {
                    240
                };
                require(n <= max, py, bad)?;
                d.set_item(*k, value)?;
            }
        }
        _ => return fail(py, "unknown conversation argument contract"),
    }
    Ok(d)
}

#[pyfunction]
fn conversation_document(content: &Obj<'_>) -> PyResult<()> {
    let py = content.py();
    let mut section = None;
    let mut length = 0usize;
    for line in content.call_method0("splitlines")?.try_iter()? {
        let line = line?;
        if line.call_method1("startswith", ("## ",))?.is_truthy()? {
            require(section != Some(false), py, "afgerond document bevat een lege sectie")?;
            section = Some(false);
        } else {
            let line = line.call_method0("strip")?;
            if line.is_truthy()? && !line.call_method1("startswith", ("#",))?.is_truthy()? {
                length += line.len()? + usize::from(length != 0);
                if section.is_some() {
                    section = Some(true);
                }
            }
        }
    }
    require(section.is_some(), py, "afgerond document heeft geen inhoudelijke secties")?;
    require(section == Some(true), py, "afgerond document bevat een lege sectie")?;
    require(length >= 80, py, "afgerond document bevat te weinig bruikbare inhoud")
}

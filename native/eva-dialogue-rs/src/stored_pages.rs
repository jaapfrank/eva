//! Scoped connector reads. Parse each pointer once and reuse repeated projections
//! only within this batch, after the adapter has authenticated the source.
use super::Obj;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PyList, PyString};
use std::collections::HashMap;

type Dict<'p> = Bound<'p, PyDict>;

fn invalid(py: Python<'_>, reason: &str) -> PyErr {
    let make = || {
        py.import("eva.adapters.postgres.connector_results")?
            .call_method1("ConnectorSelectionError", (reason,))
    };
    match make() {
        Ok(error) => PyErr::from_value(error),
        Err(error) => error,
    }
}

fn pointer(value: &Obj<'_>) -> PyResult<bool> {
    Ok(value.is_instance_of::<PyString>()
        && value.len()? <= 2048
        && (!value.is_truthy()? || value.call_method1("startswith", ("/",))?.is_truthy()?))
}

fn validate(v: &Obj<'_>) -> PyResult<usize> {
    let py = v.py();
    let bad = || invalid(py, "stored connector selection is invalid");
    let row = v.cast::<PyDict>().map_err(|_| bad())?;
    let filter = row.get_item("json_filter")?;
    if row.len() != 4 + usize::from(filter.is_some()) {
        return Err(bad());
    }
    let get = |key| row.get_item(key)?.ok_or_else(bad);
    let path = get("pointer")?;
    let offset = get("offset")?;
    let limit = get("limit")?;
    let query = get("query")?;
    if !pointer(&path)?
        || !offset.is_exact_instance_of::<PyInt>()
        || offset.lt(0)?
        || !limit.is_exact_instance_of::<PyInt>()
        || limit.lt(1)?
        || limit.gt(8192)?
        || !(query.is_none()
            || query.is_instance_of::<PyString>() && (1..=256).contains(&query.len()?))
    {
        return Err(invalid(py, "stored connector selection bounds are invalid"));
    }
    if let Some(value) = filter {
        let fail = || invalid(py, "stored connector JSON filter is invalid");
        let f = value.cast::<PyDict>().map_err(|_| fail())?;
        let eq = f.get_item("equals")?.ok_or_else(fail)?;
        if f.len() != 2
            || !pointer(&f.get_item("field")?.ok_or_else(fail)?)?
            || !(eq.is_none()
                || eq.is_exact_instance_of::<PyInt>()
                || eq.is_exact_instance_of::<PyBool>()
                || eq.is_exact_instance_of::<PyString>() && eq.len()? <= 256)
        {
            return Err(fail());
        }
    }
    limit.extract()
}

#[pyfunction]
fn stored_selections<'p>(args: &Obj<'p>) -> PyResult<(bool, Bound<'p, PyList>)> {
    let py = args.py();
    let fail = || invalid(py, "stored connector batch requires 1..8 selections");
    let batch = args
        .cast::<PyDict>()
        .is_ok_and(|d| d.len() == 1 && d.contains("selections").unwrap_or(false));
    let rows = if batch {
        args.get_item("selections")?
            .cast_into::<PyList>()
            .map_err(|_| fail())?
    } else {
        PyList::new(py, [args])?
    };
    if !(1..=8).contains(&rows.len()) {
        return Err(fail());
    }
    let mut total = 0;
    for row in rows.iter() {
        total += validate(&row)?;
    }
    if total > 8192 {
        return Err(invalid(
            py,
            "stored connector combined selection limits exceed 8192 characters",
        ));
    }
    Ok((batch, rows))
}

fn keys(path: &str) -> Vec<String> {
    path.split('/')
        .skip(1)
        .map(|p| p.replace("~1", "/").replace("~0", "~"))
        .collect()
}

fn lookup<'p>(mut value: Obj<'p>, path: &[String]) -> PyResult<Option<Obj<'p>>> {
    for k in path {
        let next = if let Ok(d) = value.cast::<PyDict>() {
            d.get_item(k)?
        } else if let Ok(rows) = value.cast::<PyList>() {
            // Preserve decimal Unicode digits and leading zeros used in archived pointers.
            let key = PyString::new(value.py(), k);
            if !key.call_method0("isdecimal")?.is_truthy()? {
                return Ok(None);
            }
            let index = value.py().import("builtins")?.call_method1("int", (key,))?;
            index
                .extract::<usize>()
                .ok()
                .filter(|i| *i < rows.len())
                .map(|i| rows.get_item(i))
                .transpose()?
        } else {
            None
        };
        let Some(v) = next else { return Ok(None) };
        value = v;
    }
    Ok(Some(value))
}

fn filtered<'p>(value: Obj<'p>, filter: &Obj<'p>, out: &Dict<'p>) -> PyResult<Obj<'p>> {
    let py = value.py();
    let json = py.import("json")?;
    let decoded = value.is_instance_of::<PyString>();
    let map_error = |e: PyErr, message: &str| {
        if e.is_instance_of::<PyValueError>(py) {
            invalid(py, message)
        } else {
            e
        }
    };
    let value = if decoded {
        json.call_method1("loads", (value,))
            .map_err(|e| map_error(e, "stored connector filter requires valid JSON text"))?
    } else {
        value
    };
    let rows = value
        .cast::<PyList>()
        .map_err(|_| invalid(py, "stored connector filter requires a JSON array"))?;
    let path = keys(&filter.get_item("field")?.extract::<String>()?);
    let expected = filter.get_item("equals")?;
    let found = PyList::empty(py);
    for row in rows.iter() {
        if let Some(v) = lookup(row.clone(), &path)? {
            if v.get_type().is(expected.get_type()) && v.eq(&expected)? {
                found.append(row)?;
            }
        }
    }
    out.set_item("json_filter", filter.cast::<PyDict>()?.copy()?)?;
    out.set_item("decoded_json", decoded)?;
    out.set_item("source_items", rows.len())?;
    out.set_item("matched_items", found.len())?;
    let kw = PyDict::new(py);
    kw.set_item("sort_keys", true)?;
    kw.set_item("ensure_ascii", false)?;
    kw.set_item("allow_nan", false)?;
    kw.set_item("separators", (",", ":"))?;
    json.call_method("dumps", (found,), Some(&kw))
        .map_err(|e| map_error(e, "stored connector filter contains invalid JSON numbers"))
}

#[pyfunction]
fn stored_pages<'p>(
    document: &Obj<'p>,
    selections: &Bound<'p, PyList>,
    batch: bool,
    digest: &str,
    size: usize,
    encode: &Obj<'p>,
) -> PyResult<Dict<'p>> {
    let py = document.py();
    let pages = PyList::empty(py);
    let mut total = 0;
    let mut previous: Option<(String, Obj<'p>)> = None;
    let mut paths = HashMap::new();
    for row in selections.iter() {
        let limit = validate(&row)?;
        let path = row.get_item("pointer")?.extract::<String>()?;
        let offset = row
            .get_item("offset")?
            .extract::<usize>()
            .unwrap_or(usize::MAX);
        let query = row.get_item("query")?;
        let fields = PyDict::new(py);
        let parts = paths.entry(path.clone()).or_insert_with(|| keys(&path));
        let text = if let Some(f) = row.cast::<PyDict>()?.get_item("json_filter")? {
            let value = lookup(document.clone(), parts)?
                .ok_or_else(|| invalid(py, "stored connector JSON pointer is absent"))?;
            filtered(value, &f, &fields)?
        } else if let Some((_, v)) = previous.as_ref().filter(|(k, _)| *k == path) {
            v.clone()
        } else {
            let value = lookup(document.clone(), parts)?
                .ok_or_else(|| invalid(py, "stored connector JSON pointer is absent"))?;
            let text = if value.is_instance_of::<PyString>() {
                value
            } else {
                encode.call1((value,))?.call_method0("decode")?
            };
            previous = Some((path.clone(), text.clone()));
            text
        };
        let length = text.len()?;
        let selected = if query.is_none() {
            Some(offset.min(length))
        } else if offset >= length {
            None
        } else {
            usize::try_from(
                text.call_method1("find", (query, offset))?
                    .extract::<isize>()?,
            )
            .ok()
        };
        let start = selected.unwrap_or(length);
        let end = (start + limit).min(length);
        let page = PyDict::new(py);
        page.set_item("contract", "EvaStoredConnectorPage/v1")?;
        page.set_item("sha256", digest)?;
        page.set_item("byte_length", size)?;
        page.set_item("pointer", path)?;
        page.set_item("offset", start)?;
        page.set_item("next_offset", end)?;
        page.set_item("selection_length", length)?;
        page.set_item("found", selected.is_some())?;
        page.set_item(
            "text",
            text.get_item(pyo3::types::PySlice::new(
                py,
                start as isize,
                end as isize,
                1,
            ))?,
        )?;
        page.set_item("has_more", end < length)?;
        page.set_item("external_state_verified", false)?;
        page.update(fields.as_mapping())?;
        if !batch {
            return Ok(page);
        }
        total += end - start;
        pages.append(page)?;
    }
    let out = PyDict::new(py);
    out.set_item("contract", "EvaStoredConnectorPages/v1")?;
    out.set_item("sha256", digest)?;
    out.set_item("byte_length", size)?;
    out.set_item("pages", pages)?;
    out.set_item("selected_characters", total)?;
    out.set_item("external_state_verified", false)?;
    Ok(out)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(stored_selections, m)?)?;
    m.add_function(wrap_pyfunction!(stored_pages, m)?)
}

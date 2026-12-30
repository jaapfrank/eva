//! Local presence observations are hints, never authentication. Network,
//! media, storage and lock lifetimes belong to the Python adapters.
use super::Obj;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

macro_rules! record {
    ($py:expr, $($k:expr => $v:expr),* $(,)?) => {{
        let d = PyDict::new($py);
        $(d.set_item($k,$v)?;)*
        d.into_any()
    }};
}
mod door;
mod shield;
mod speaker;

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    door::register(m)?;
    speaker::register(m)?;
    shield::register(m)
}

fn get<'p>(d: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    if let Ok(dict) = d.cast::<PyDict>() {
        return Ok(dict.get_item(key)?.unwrap_or_else(|| d.py().None().into_bound(d.py())));
    }
    d.call_method1("get", (key,))
}

fn text(d: &Obj<'_>, key: &str) -> PyResult<String> {
    let value = get(d, key)?;
    if !value.is_truthy()? {
        return Ok(String::new());
    }
    value.extract::<String>().or_else(|_| Ok(value.str()?.to_string()))
}
fn resident(row: &Obj<'_>) -> PyResult<bool> {
    Ok(row.is_instance_of::<PyDict>() && matches!(text(row, "role")?.as_str(), "gezinshoofd" | "gezin"))
}
fn invalid(reason: &str) -> PyErr {
    PyValueError::new_err(reason.to_owned())
}

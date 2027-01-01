//! Evaluate immutable development evidence separately from authorization and installation.
use super::Obj;
use crate::context_plan::flag;
use pyo3::exceptions::{PyIndexError, PyKeyError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt, PyList, PySet, PyString};

macro_rules! object {
    ($py:expr, $($name:expr => $value:expr),+ $(,)?) => {{
        let d = PyDict::new($py);
        $(d.set_item($name,$value)?;)+
        d.into_any()
    }}
}

fn invalid<T>(msg: &'static str) -> PyResult<T> {
    Err(PyValueError::new_err(msg))
}
fn get<'p>(d: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    d.call_method1("get", (key,))
}
fn group<'p>(d: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    if d.contains(key)? {
        d.get_item(key)
    } else {
        Ok(PyDict::new(d.py()).into_any())
    }
}
fn fields(d: &Obj<'_>, keys: &[&str]) -> PyResult<bool> {
    if !d.is_instance_of::<PyDict>() || d.len()? != keys.len() {
        return Ok(false);
    }
    for k in keys {
        if !d.contains(*k)? {
            return Ok(false);
        }
    }
    Ok(true)
}
fn text(v: &Obj<'_>, max: usize) -> PyResult<bool> {
    Ok(v.is_instance_of::<PyString>() && (1..=max).contains(&v.len()?))
}
fn hex(s: &str) -> bool {
    s.len() == 64 && s.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}
fn hash(v: &Obj<'_>) -> bool {
    v.extract::<String>().is_ok_and(|s| hex(&s))
}
fn canonical(v: &Obj<'_>) -> PyResult<String> {
    v.py().import("eva.contracts.canonical_json")?.call_method1("canonical_sha256", (v,))?.extract()
}
fn data_error(e: &PyErr, py: Python<'_>) -> bool {
    e.is_instance_of::<PyValueError>(py)
        || e.is_instance_of::<PyTypeError>(py)
        || e.is_instance_of::<PyKeyError>(py)
}
fn uninstalled(report: &Obj<'_>) -> PyResult<bool> {
    Ok(flag(&get(report, "installed")?, false)
        && flag(&get(report, "semantic_improvement_verified")?, false))
}
fn complete(outcome: &Obj<'_>, strict: bool) -> PyResult<bool> {
    let exit = get(outcome, "exit_code")?;
    Ok((!strict || exit.is_exact_instance_of::<PyInt>())
        && exit.eq(0)?
        && flag(&get(outcome, "timed_out")?, false)
        && flag(&get(outcome, "stdout_truncated")?, false)
        && flag(&get(outcome, "stderr_truncated")?, false))
}

mod assessment;
mod housemate;
mod runtime;
mod source;
pub(crate) use source::component_bind_release;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    assessment::register(m)?;
    housemate::register(m)?;
    runtime::register(m)?;
    source::register(m)
}

//! Home Assistant message boundaries. The host owns the sockets, deadlines,
//! permissions and durable commits. No native function retries a provider call.
use super::Obj;
use pyo3::exceptions::{PyRuntimeError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PyList, PyString, PyTuple};
use std::collections::{HashMap, HashSet};
type Map<'p> = Bound<'p, PyDict>;
type List<'p> = Bound<'p, PyList>;
type Tup<'p> = Bound<'p, PyTuple>;
macro_rules! row {
    ($py:expr, $($k:literal=>$v:expr),+ $(,)?)=>{{
        let d=PyDict::new($py); $(d.set_item($k,$v)?;)+ d
    }};
}
macro_rules! exports {
    ($m:expr,$($name:ident),+ $(,)?)=>{{ $($m.add_function(wrap_pyfunction!($name,$m)?)?;)+ Ok(()) }};
}
fn none(py: Python<'_>) -> Obj<'_> {
    py.None().into_bound(py)
}
fn err(s: &str) -> PyErr {
    PyValueError::new_err(s.to_owned())
}
fn fail(s: &str) -> PyErr {
    PyRuntimeError::new_err(s.to_owned())
}
fn conflict(py: Python<'_>, s: &str) -> PyErr {
    match py.import("eva.application.conversation").and_then(|m| m.call_method1("ConversationConflict", (s,)))
    {
        Ok(exc) => PyErr::from_value(exc),
        Err(e) => e,
    }
}
fn digest<'p>(d: &Obj<'p>) -> PyResult<Obj<'p>> {
    d.py().import("eva.contracts.canonical_json")?.call_method1("canonical_sha256", (d,))
}
fn get<'p>(d: &Obj<'p>, k: &str) -> PyResult<Obj<'p>> {
    if let Ok(map) = d.cast::<PyDict>() {
        Ok(map.get_item(k)?.unwrap_or_else(|| none(d.py())))
    } else {
        d.call_method1("get", (k,))
    }
}
fn field<'p>(d: &Obj<'p>, k: &str) -> PyResult<Obj<'p>> {
    if d.is_instance_of::<PyDict>() {
        get(d, k)
    } else {
        Ok(none(d.py()))
    }
}
fn text<'p>(d: &Obj<'p>, k: &str) -> PyResult<Obj<'p>> {
    let value = field(d, k)?;
    if value.is_instance_of::<PyString>() {
        Ok(value)
    } else {
        Ok(none(d.py()))
    }
}
fn val(d: &Obj<'_>, k: &str) -> PyResult<String> {
    Ok(field(d, k)?.extract().unwrap_or_default())
}
fn yes(v: &Obj<'_>) -> PyResult<bool> {
    Ok(v.is_instance_of::<PyBool>() && v.is_truthy()?)
}
fn flag(d: &Obj<'_>, key: &str) -> PyResult<bool> {
    yes(&field(d, key)?)
}
fn keys(d: &Obj<'_>, ks: &[&str]) -> PyResult<bool> {
    if !d.is_instance_of::<PyDict>() || d.len()? != ks.len() {
        return Ok(false);
    }
    for k in ks {
        if !d.contains(*k)? {
            return Ok(false);
        }
    }
    Ok(true)
}
fn copy<'p>(d: &Obj<'p>) -> PyResult<Map<'p>> {
    d.cast::<PyDict>()?.copy()
}
fn bounded(v: &Obj<'_>, limit: usize) -> PyResult<bool> {
    Ok(v.is_instance_of::<PyString>() && v.len()? <= limit && v.call_method0("strip")?.is_truthy()?)
}
fn integer(v: &Obj<'_>, low: i64, high: i64) -> PyResult<bool> {
    Ok(v.is_instance_of::<PyInt>() && !v.is_instance_of::<PyBool>() && v.ge(low)? && v.le(high)?)
}
fn token(s: &str) -> bool {
    !s.is_empty() && s.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_')
}
fn domain(s: &str) -> bool {
    token(s) && s.as_bytes()[0].is_ascii_lowercase()
}
fn entity(s: &str) -> bool {
    s.split_once('.').is_some_and(|(d, n)| domain(d) && token(n))
}
fn sha_text<'p>(v: &Obj<'p>) -> PyResult<Obj<'p>> {
    v.py().import("hashlib")?.call_method1("sha256", (v.call_method0("encode")?,))?.call_method0("hexdigest")
}
mod admission;
mod agenda;
mod api;
mod authority;
mod automation;
mod calendar;
mod changes;
mod context;
mod controls;
mod discovery;
mod history;
mod inbox;
mod mcp;
mod occasion;
mod proofs;
mod replies;
mod speech;
mod stream;
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    stream::register(m)?;
    context::register(m)?;
    discovery::register(m)?;
    calendar::register(m)?;
    controls::register(m)?;
    proofs::register(m)?;
    api::register(m)?;
    speech::register(m)?;
    occasion::register(m)?;
    mcp::register(m)?;
    replies::register(m)?;
    agenda::register(m)?;
    changes::register(m)?;
    history::register(m)?;
    admission::register(m)?;
    inbox::register(m)?;
    authority::register(m)?;
    automation::register(m)
}

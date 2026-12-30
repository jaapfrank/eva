//! Messaging policy accepts bounded snapshots. Only the host owns sockets,
//! transactions and live authorization checks, including after a row lock.
use super::Obj;
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyDict, PyInt, PyList, PyString, PyTuple};
use std::collections::HashSet;

macro_rules! expose {
    ($m:ident, $($f:ident),* $(,)?) => { $( $m.add_function(wrap_pyfunction!($f, $m)?)?; )* };
}
macro_rules! record {
    ($py:expr, $($key:expr => $val:expr),* $(,)?) => {{
        let row=PyDict::new($py);
        $(row.set_item($key,$val)?;)*
        row
    }};
}

mod contacts;
mod controls;
mod drafts;
mod durable;
mod inbox;
mod initiative;
mod outbound;
mod routes;
mod speaker;
mod telegram;
mod worker;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("MESSAGING_VERSION", 1)?;
    inbox::register(m)?;
    outbound::register(m)?;
    drafts::register(m)?;
    routes::register(m)?;
    contacts::register(m)?;
    controls::register(m)?;
    initiative::register(m)?;
    speaker::register(m)?;
    durable::register(m)?;
    worker::register(m)?;
    telegram::register(m)
}

fn bad(msg: &'static str) -> PyErr {
    PyValueError::new_err(msg)
}
fn fail(msg: &'static str) -> PyErr {
    PyRuntimeError::new_err(msg)
}
fn nonempty(v: &Obj<'_>) -> PyResult<bool> {
    Ok(v.is_instance_of::<PyString>() && v.call_method0("strip")?.is_truthy()?)
}
fn get<'p>(d: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    d.call_method1("get", (key,))
}
fn string(v: &Obj<'_>) -> bool {
    v.is_instance_of::<PyString>()
}
fn attr(v: &Obj<'_>, k: &str) -> PyResult<String> {
    v.getattr(k)?.extract()
}
fn dictionary(v: &Obj<'_>) -> bool {
    v.is_instance_of::<PyDict>()
}
fn matches_key(d: &Obj<'_>, key: &str) -> PyResult<bool> {
    Ok(d.len()? == 1 && d.contains(key)?)
}
fn sha(v: &Obj<'_>) -> PyResult<String> {
    v.py()
        .import("hashlib")?
        .call_method1("sha256", (v.call_method0("encode")?,))?
        .call_method0("hexdigest")?
        .extract()
}
fn digest(v: &Obj<'_>) -> PyResult<String> {
    v.py().import("eva.contracts.canonical_json")?.call_method1("canonical_sha256", (v,))?.extract()
}
fn conflict(py: Python<'_>, msg: &str) -> PyResult<PyErr> {
    Ok(PyErr::from_value(
        py.import("eva.application.conversation")?.call_method1("ConversationConflict", (msg,))?,
    ))
}
fn ascii_token(v: &Obj<'_>, max: usize) -> bool {
    matches!(v.extract::<&str>(), Ok(s) if !s.is_empty() && s.len()<=max && s.is_ascii())
}
fn tagged<'p>(obj: &Obj<'p>, keys: &[&str]) -> PyResult<Bound<'p, PyDict>> {
    let result = PyDict::new(obj.py());
    for &k in keys {
        result.set_item(k, obj.getattr(k)?)?;
    }
    Ok(result)
}

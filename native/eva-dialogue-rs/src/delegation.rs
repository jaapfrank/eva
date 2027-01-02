//! Host-bound worker contracts. Python retains ContextVars, transaction lifetimes,
//! model adapters, and the typed wire constructors called by these decisions.
use crate::{context_plan::flag, Obj};
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PySet, PyString, PyTuple};
use std::collections::HashSet;
type Dict<'p> = Bound<'p, PyDict>;
const CONTRACT: &str = "eva.contracts.delegated_digital_work";
const CONVERSATION: &str = "eva.application.conversation";
const RUNNER: &str = "eva.bootstrap.delegated_digital_runner";
const PROFILE: &str = "eva.bootstrap.delegated_digital_profile";
const IDS: [&str; 5] = ["tenant_id", "installation_id", "principal_id", "conversation_id", "message_id"];
macro_rules! dict{
    ($py:expr, $($k:expr => $v:expr),+ $(,)?)=>{{
        let d=PyDict::new($py);
        $(d.set_item($k,$v)?;)+
        d
    }}
}
macro_rules! register{
    ($($name:ident),+ $(,)?)=>{
        pub(super) fn register(m:&Bound<'_,PyModule>)->PyResult<()>{
            $(m.add_function(wrap_pyfunction!($name,m)?)?;)+
            Ok(())
        }
    }
}
fn invalid<T>(msg: &'static str) -> PyResult<T> {
    Err(PyValueError::new_err(msg))
}
fn failure<T>(py: Python<'_>, module: &str, kind: &str, msg: &str) -> PyResult<T> {
    Err(PyErr::from_value(py.import(module)?.call_method1(kind, (msg,))?))
}
fn conflict<T>(py: Python<'_>, msg: &str) -> PyResult<T> {
    failure(py, CONVERSATION, "ConversationConflict", msg)
}
fn get<'p>(d: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    if let Ok(o) = d.cast_exact::<PyDict>() {
        return Ok(o.get_item(key)?.unwrap_or_else(|| d.py().None().into_bound(d.py())));
    }
    d.call_method1("get", (key,))
}
fn attrs<'p>(value: &Obj<'p>, keys: &[&str]) -> PyResult<Dict<'p>> {
    let result = PyDict::new(value.py());
    for k in keys {
        result.set_item(*k, value.getattr(*k)?)?
    }
    Ok(result)
}
fn wire<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
    value.call_method("model_dump", (), Some(&dict!(value.py(),"mode"=>"json")))
}
fn canonical(value: &Obj<'_>) -> PyResult<String> {
    value.py().import("eva.contracts.canonical_json")?.call_method1("canonical_sha256", (value,))?.extract()
}
fn digest(value: &Obj<'_>) -> PyResult<String> {
    value
        .py()
        .import("hashlib")?
        .call_method1("sha256", (value.call_method0("encode")?,))?
        .call_method0("hexdigest")?
        .extract()
}
fn sha(value: &Obj<'_>) -> bool {
    value
        .extract::<String>()
        .is_ok_and(|s| s.len() == 64 && s.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)))
}
fn nonempty(v: &Obj<'_>) -> PyResult<bool> {
    Ok(v.is_instance_of::<PyString>() && v.call_method0("strip")?.is_truthy()?)
}
fn stamp<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
    value
        .call_method1("astimezone", (value.py().import("datetime")?.getattr("UTC")?,))?
        .call_method1("strftime", ("%Y-%m-%dT%H:%M:%SZ",))
}
fn aware(value: &Obj<'_>) -> PyResult<bool> {
    Ok(!value.getattr("tzinfo")?.is_none() && !value.call_method0("utcoffset")?.is_none())
}
pub(crate) const WORK_TITLE_LIMIT: usize = 160;
pub(crate) fn clipped(value: &Obj<'_>, length: usize) -> PyResult<String> {
    Ok(value.cast::<PyString>()?.to_str()?.chars().take(length).collect())
}
mod access;
mod actions;
mod board;
mod commands;
mod correction;
mod delivery;
mod owner;
mod planning;
mod profile;
mod projections;
mod replay;
mod route;
mod runner;
mod scope;
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("DELEGATION_VERSION", 1)?;
    planning::register(m)?;
    board::register(m)?;
    correction::register(m)?;
    replay::register(m)?;
    route::register(m)?;
    commands::register(m)?;
    access::register(m)?;
    owner::register(m)?;
    actions::register(m)?;
    runner::register(m)?;
    profile::register(m)?;
    projections::register(m)?;
    delivery::register(m)?;
    scope::register(m)
}
fn integrity(row: &Obj<'_>) -> PyResult<bool> {
    let d = row
        .py()
        .import("builtins")?
        .call_method1("bytes", (row.get_item("payload_sha256")?,))?
        .call_method0("hex")?;
    d.eq(canonical(&row.get_item("payload")?)?)
}

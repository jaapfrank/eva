//! Request-local continuity. The host resolves current authority and storage.
//! Only typed observations and the matching retained replies enter these rules.
use super::{authority::guest_turn, Obj};
use pyo3::exceptions::{PyIndexError, PyKeyError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt, PyList, PySet, PyString, PyTuple};
use std::collections::{BTreeMap, BTreeSet};

macro_rules! expose {
    ($m:ident, $($f:ident),* $(,)?) => { $( $m.add_function(wrap_pyfunction!($f, $m)?)?; )* };
}
mod preference;
mod learning;
pub(crate) use learning::{
    current_learning_chain, learning_context, learning_entry, learning_feedback, learning_id,
    learning_document_id, learning_limit, learning_parse, learning_reference, learning_timestamp,
};
pub(crate) use preference::{preference_hint, without_local_adjustments};
mod exchange;
mod outcome;
mod directory;

pub(super) fn register(m: &Bound<'_,PyModule>) -> PyResult<()> {
    preference::register(m)?;
    learning::register(m)?;
    exchange::register(m)?;
    directory::register(m)?;
    outcome::register(m)
}

fn get<'p>(d:&Obj<'p>, k:&str) -> PyResult<Obj<'p>> { d.call_method1("get",(k,)) }
fn attr(o:&Obj<'_>, k:&str) -> PyResult<String> { o.getattr(k)?.extract() }
fn is_str(o:&Obj<'_>) -> bool { o.is_instance_of::<PyString>() }
fn trim(s:&str, n:usize) -> &str { &s[..s.char_indices().nth(n).map_or(s.len(),|x| x.0)] }
fn dict<'p>(py:Python<'p>) -> Bound<'p,PyDict> { PyDict::new(py) }
fn time(py:Python<'_>, s:&str) -> PyResult<f64> {
    py.import("datetime")?.getattr("datetime")?.call_method1("fromisoformat",(s,))?.call_method0("timestamp")?.extract()
}
fn at(o:&Obj<'_>, k:&str) -> PyResult<f64> { o.getattr(k)?.call_method0("timestamp")?.extract() }
fn digest(value:&Obj<'_>) -> PyResult<String> {
    value.py().import("eva.contracts.canonical_json")?.call_method1("canonical_sha256",(value,))?.extract()
}
fn private(turn:&Obj<'_>) -> PyResult<bool> {
    let a = turn.getattr("audience")?;
    Ok(a.getattr("kind")?.eq("private_person")? && turn.getattr("project_id")?.is_none()
       && a.getattr("principal_id")?.eq(turn.getattr("principal_id")?)? && !guest_turn(turn)?)
}

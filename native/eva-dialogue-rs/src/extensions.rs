//! Native policy boundaries for connector admission, measured improvements and repair.
//! Keep transport, durable writes and Python contract constructors at the edges.
use crate::Obj;
use pyo3::{
    exceptions::{PyRuntimeError, PyValueError},
    prelude::*,
    types::{PyBool, PyDict, PyInt, PyList, PyString, PyTuple},
};
use std::collections::HashSet;
type Map<'p> = Bound<'p, PyDict>;

macro_rules! expose {
    ($m:ident,$($name:ident),+ $(,)?)=>{ $( $m.add_function(wrap_pyfunction!($name,$m)?)?; )+ };
}
macro_rules! record {
    ($py:expr, $($k:expr=>$v:expr),* $(,)?)=>{{
        let record=PyDict::new($py);
        $(record.set_item($k,$v)?;)*
        record
    }};
}
fn get<'p>(d: &Obj<'p>, name: &str) -> PyResult<Obj<'p>> {
    d.call_method1("get", (name,))
}
fn literal(v: &Obj<'_>, value: bool) -> bool {
    v.is(PyBool::new(v.py(), value))
}
fn valid(ok: bool, msg: &str) -> PyResult<()> {
    if ok {
        Ok(())
    } else {
        Err(PyValueError::new_err(msg.to_owned()))
    }
}
fn ensure(ok: bool, msg: &str) -> PyResult<()> {
    if ok {
        Ok(())
    } else {
        Err(PyRuntimeError::new_err(msg.to_owned()))
    }
}
fn is_hash(v: &Obj<'_>) -> bool {
    v.extract::<&str>()
        .is_ok_and(|s| s.len() == 64 && s.bytes().all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f')))
}
fn digest<'p>(obj: &Obj<'p>) -> PyResult<Obj<'p>> {
    obj.py().import("eva.contracts.canonical_json")?.call_method1("canonical_sha256", (obj,))
}
fn attrs<'p>(obj: &Obj<'p>, names: &[&str]) -> PyResult<Map<'p>> {
    let fields = PyDict::new(obj.py());
    for name in names {
        fields.set_item(*name, obj.getattr(*name)?)?;
    }
    Ok(fields)
}

fn exact(d: &Obj<'_>, keys: &[&str]) -> PyResult<bool> {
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
fn bounded_text(v: &Obj<'_>, limit: usize) -> PyResult<bool> {
    Ok(v.is_instance_of::<PyString>() && (1..=limit).contains(&v.len()?))
}
fn copy<'p>(obj: &Obj<'p>) -> PyResult<Obj<'p>> {
    obj.py().import("copy")?.call_method1("deepcopy", (obj,))
}
fn hash_bytes<'p>(obj: &Obj<'p>) -> PyResult<Obj<'p>> {
    obj.py().import("hashlib")?.call_method1("sha256", (obj,))?.call_method0("hexdigest")
}

mod accounting;
mod decisions;
mod dependency;
mod evidence;
mod evolution;
pub(crate) mod mcp;
mod practice;
mod registration;
mod release;
mod repair;
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    practice::register(m)?;
    dependency::register(m)?;
    release::register(m)?;
    repair::register(m)?;
    accounting::register(m)?;
    evidence::register(m)?;
    decisions::register(m)?;
    evolution::register(m)?;
    registration::register(m)?;
    mcp::register(m)
}

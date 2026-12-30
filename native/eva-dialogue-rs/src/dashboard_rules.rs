//! Shared dashboard contract checks. The host keeps request authentication,
//! transport, storage and all domain constructors.
use super::Obj;
use pyo3::{exceptions::PyValueError, prelude::*};
use pyo3::types::{PyBool, PyDict, PyInt, PyList, PyString, PyTuple};

type Map<'p> = Bound<'p, PyDict>;
fn invalid(reason: &'static str) -> PyErr { PyValueError::new_err(reason) }
fn get<'p>(d: &Map<'p>, k: &str) -> PyResult<Obj<'p>> {
    Ok(d.get_item(k)?.unwrap_or_else(|| d.py().None().into_bound(d.py())))
}
fn text(d: &Map<'_>, k: &str, fallback: &str) -> PyResult<String> {
    let v = get(d,k)?;
    if v.is_truthy()? { v.str()?.extract() } else { Ok(fallback.to_owned()) }
}
fn valid_text(v: &Obj<'_>, max: usize) -> PyResult<bool> {
    Ok(v.is_instance_of::<PyString>() && v.len()? <= max && v.call_method0("strip")?.is_truthy()?)
}
fn positive(v: &Obj<'_>) -> PyResult<bool> { Ok(v.is_exact_instance_of::<PyInt>() && v.gt(0)?) }
fn shape(d: &Map<'_>, required: &[&str], extra: &[&str]) -> PyResult<bool> {
    if d.len() < required.len() || d.len() > required.len() + extra.len() { return Ok(false); }
    for k in required { if !d.contains(*k)? { return Ok(false); } }
    Ok(extra.is_empty() || d.iter().all(|(k,_)| k.extract::<&str>().is_ok_and(|s| required.contains(&s) || extra.contains(&s))))
}
fn project<'p>(d: &Map<'p>, keys: &[&str]) -> PyResult<Map<'p>> {
    let out = PyDict::new(d.py());
    for k in keys { if let Some(v) = d.get_item(*k)? { out.set_item(*k,v)?; } }
    Ok(out)
}
fn attr<'p>(v: &Obj<'p>, keys: &[&str]) -> PyResult<Map<'p>> {
    let out = PyDict::new(v.py());
    for k in keys { out.set_item(*k,v.getattr(*k)?)?; }
    Ok(out)
}
macro_rules! row {
    ($py:expr, $($k:expr => $v:expr),+ $(,)?) => {{
        let d = PyDict::new($py);
        $(d.set_item($k, $v)?;)+
        d
    }};
}

mod work;
mod memory;
mod wire;
mod owner;
mod cortex;

pub(super) fn register(m: &Bound<'_,PyModule>) -> PyResult<()> {
    work::register(m)?;
    memory::register(m)?;
    wire::register(m)?;
    owner::register(m)?;
    cortex::register(m)
}

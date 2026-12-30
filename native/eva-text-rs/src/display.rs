//! Camera and screen decisions. Files, model sessions and TLS lifetimes remain with their adapters.
use super::stage_rules::{any, as_json, folded, get, text, truth};
use pyo3::{
    exceptions::{PyOSError, PyPermissionError, PyValueError},
    prelude::*,
    types::{PyBool, PyBytes, PyDict, PyInt, PyList, PyString, PyTuple},
};
type Obj<'p> = Bound<'p, PyAny>;
type Map<'p> = Bound<'p, PyDict>;
fn val(s: &str) -> PyErr {
    PyValueError::new_err(s.to_owned())
}
fn deny(s: &str) -> PyErr {
    PyPermissionError::new_err(s.to_owned())
}
fn rows<'p>(d: &Map<'p>, key: &str) -> PyResult<Vec<Map<'p>>> {
    let raw = get(d, key)?;
    let mut list = vec![];
    if raw.is_truthy()? {
        for item in raw.try_iter()? {
            if let Ok(row) = item?.cast_into::<PyDict>() {
                list.push(row)
            }
        }
    }
    Ok(list)
}
fn opt<'p>(v: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    if v.hasattr(key)? {
        v.getattr(key)
    } else {
        Ok(v.py().None().into_bound(v.py()))
    }
}
fn attr(v: &Obj, key: &str) -> PyResult<String> {
    let s = opt(v, key)?;
    if s.is_truthy()? {
        s.str()?.extract()
    } else {
        Ok(String::new())
    }
}
fn clip(s: &str, max: usize) -> String {
    s.chars().take(max).collect()
}
macro_rules! kw {
    ($py:expr, $($field:ident=$v:expr),* $(,)?)=>{{
        let d=PyDict::new($py);
        $(d.set_item(stringify!($field).trim_start_matches("r#"),$v)?;)*
        d
    }}
}
macro_rules! run {
    ($obj:expr,$method:ident $(,$field:ident=$v:expr)* $(,)?)=>{{
        let obj=&$obj;
        let kwargs=kw!(obj.py(),$($field=$v),*);
        obj.call_method(stringify!($method),(),Some(&kwargs))?
    }}
}
mod camera;
mod cast;
mod correction;
mod evidence;
mod frames;
mod inventory;
mod observer;
mod perception;
mod profiles;
mod protect;
mod receipts;
mod tracks;
mod unknown;
mod viewer;
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    camera::register(m)?;
    inventory::register(m)?;
    observer::register(m)?;
    evidence::register(m)?;
    receipts::register(m)?;
    viewer::register(m)?;
    frames::register(m)?;
    unknown::register(m)?;
    profiles::register(m)?;
    protect::register(m)?;
    perception::register(m)?;
    correction::register(m)?;
    tracks::register(m)?;
    cast::register(m)
}

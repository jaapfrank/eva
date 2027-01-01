//! Scheduling and resource decisions. Host transactions own locks and I/O.
use super::Obj;
use pyo3::exceptions::{PyException, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PyList, PyString};

type Dict<'p> = Bound<'p, PyDict>;
macro_rules! fields {
    ($py:expr, $($name:expr => $value:expr),* $(,)?) => {{
        let fields=PyDict::new($py);
        $(fields.set_item($name,$value)?;)*
        fields
    }};
}
macro_rules! expose {
    ($m:ident, $($name:ident),+ $(,)?) => {{
        $($m.add_function(wrap_pyfunction!($name,$m)?)?;)+
        Ok(())
    }}
}
mod admission;
mod budget;
mod cronjob;
mod evidence;
mod history;
pub(crate) mod join;
mod outcome;
mod policy;
mod projection;
mod recovery;
mod retention;
mod review;
mod runner;
mod will;
pub(crate) mod work;
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    admission::register(m)?;
    budget::register(m)?;
    cronjob::register(m)?;
    outcome::register(m)?;
    history::register(m)?;
    retention::register(m)?;
    recovery::register(m)?;
    runner::register(m)?;
    projection::register(m)?;
    evidence::register(m)?;
    policy::register(m)?;
    will::register(m)?;
    review::register(m)?;
    work::register(m)?;
    join::register(m)
}
fn get<'p>(d: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    d.call_method1("get", (key,))
}
fn exact(d: &Dict<'_>, keys: &[&str]) -> PyResult<bool> {
    if d.len() != keys.len() {
        return Ok(false);
    }
    for k in keys {
        if !d.contains(*k)? {
            return Ok(false);
        }
    }
    Ok(true)
}
fn valid_text(value: &Obj<'_>, limit: usize) -> PyResult<bool> {
    Ok(value.is_instance_of::<PyString>()
        && value.len()? <= limit
        && value.call_method0("strip")?.is_truthy()?)
}
fn hash(py: Python<'_>, value: &[u8]) -> PyResult<String> {
    py.import("hashlib")?
        .call_method1("sha256", (pyo3::types::PyBytes::new(py, value),))?
        .call_method0("hexdigest")?
        .extract()
}
fn digest(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f'))
}
fn fail(message: &'static str) -> PyErr {
    PyValueError::new_err(message)
}
fn custom(exception: &Obj<'_>, message: &str) -> PyErr {
    match exception.call1((message,)) {
        Ok(err) => PyErr::from_value(err),
        Err(err) => err,
    }
}

const JSON: &str = "eva.contracts.canonical_json";
const WATCH: &str = "eva.adapters.postgres.scheduled_work_watch";
const LOGIN: &str = "eva.adapters.postgres.scheduled_login";
const JOIN: &str = "eva.adapters.postgres.scheduled_join";
const SITE: &str = "eva.adapters.postgres.scheduled_website";
fn canonical<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
    value.py().import(JSON)?.call_method1("canonical_json_bytes", (value,))
}
fn checksum<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
    value.py().import(JSON)?.call_method1("canonical_sha256", (value,))
}
fn parse<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
    value.py().import("eva.contracts.timestamps")?.call_method1("parse_utc_timestamp", (value,))
}
fn first<'p>(source: &Obj<'p>, keys: &[&str]) -> PyResult<Dict<'p>> {
    let out = PyDict::new(source.py());
    for name in keys {
        out.set_item(*name, source.get_item(*name)?)?;
    }
    Ok(out)
}
const WILL: &str = "eva.application.free_will";
fn attr<'p>(obj: &Obj<'p>, name: &str) -> PyResult<Obj<'p>> {
    match obj.getattr(name) {
        Ok(v) => Ok(v),
        Err(e) if e.is_instance_of::<pyo3::exceptions::PyAttributeError>(obj.py()) => {
            Ok(obj.py().None().into_bound(obj.py()))
        }
        Err(e) => Err(e),
    }
}

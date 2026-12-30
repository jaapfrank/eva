//! Installation decisions. The host retains private storage, signing, network
//! I/O and FastAPI session checks. No running core or database is required.
use super::Obj;
use pyo3::{
    prelude::*,
    types::{PyBool, PyDict, PyInt, PyList, PyString},
};
type Map<'p> = Bound<'p, PyDict>;

macro_rules! row {
    ($py:expr, $($k:expr => $v:expr),+ $(,)?) => {{
        let d = PyDict::new($py);
        $(d.set_item($k, $v)?;)+
        d
    }};
}
fn bad(py: Python<'_>, msg: &str) -> PyErr {
    match py
        .import("eva.operations.appliance_setup")
        .and_then(|m| m.getattr("ApplianceSetupError"))
        .and_then(|ty| ty.call1((msg,)))
    {
        Ok(err) => PyErr::from_value(err),
        Err(err) => err,
    }
}
fn get<'p>(d: &Map<'p>, k: &str) -> PyResult<Obj<'p>> {
    Ok(d.get_item(k)?.unwrap_or_else(|| d.py().None().into_bound(d.py())))
}
fn section<'p>(d: &Map<'p>, k: &str) -> PyResult<Map<'p>> {
    Ok(get(d, k)?.cast_into::<PyDict>()?)
}
fn raw(d: &Map<'_>, k: &str, fallback: &str) -> PyResult<String> {
    match d.get_item(k)? {
        Some(v) => v.str()?.extract(),
        None => Ok(fallback.to_owned()),
    }
}
fn text(d: &Map<'_>, k: &str, fallback: &str) -> PyResult<String> {
    let v = get(d, k)?;
    if v.is_truthy()? {
        v.str()?.extract()
    } else {
        Ok(fallback.to_owned())
    }
}
fn clean(d: &Map<'_>, k: &str, fallback: &str) -> PyResult<String> {
    Ok(raw(d, k, fallback)?.trim().to_owned())
}
fn limit(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}
fn words(s: &str, n: usize) -> String {
    limit(&s.split_whitespace().collect::<Vec<_>>().join(" "), n)
}
fn fields(v: Obj<'_>) -> PyResult<Option<Vec<String>>> {
    if let Ok(s) = v.extract::<&str>() {
        return Ok(Some(s.split(',').map(str::trim).filter(|s| !s.is_empty()).map(str::to_string).collect()));
    }
    let Ok(items) = v.cast::<PyList>() else { return Ok(None) };
    let mut out = Vec::new();
    for x in items.iter() {
        let s = x.str()?.extract::<String>()?;
        if !s.trim().is_empty() {
            out.push(s.trim().to_owned());
        }
    }
    Ok(Some(out))
}

mod activity;
mod admin;
mod cards;
mod character;
mod devices;
mod environment;
mod intent;
mod modules;
mod policy;
mod roster;
mod speech;
mod stage;
mod state;
mod telegram;
mod vision;
mod voice_receipt;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    state::register(m)?;
    character::register(m)?;
    stage::register(m)?;
    policy::register(m)?;
    devices::register(m)?;
    speech::register(m)?;
    environment::register(m)?;
    roster::register(m)?;
    intent::register(m)?;
    cards::register(m)?;
    telegram::register(m)?;
    admin::register(m)?;
    activity::register(m)?;
    vision::register(m)?;
    voice_receipt::register(m)?;
    modules::register(m)
}

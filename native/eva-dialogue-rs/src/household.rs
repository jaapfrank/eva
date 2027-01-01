//! Household settings, private turn context and style. Python owns the file
//! lock and commits the transition only after successful validation.
use super::Obj;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt, PyList, PyString, PyTuple};
use std::collections::BTreeSet;

const API: &str = "eva.application.household_head_settings";
const HEAD: &str = "gezinshoofd";
const TG: &str = "telegram_user_id";
const PROFILE: &str = "eva_profile";
const PREVIOUS: &str = "previous_eva_profile";

macro_rules! expose {
    ($m:ident, $($f:ident),* $(,)?) => { $( $m.add_function(wrap_pyfunction!($f, $m)?)?; )* };
}
macro_rules! map {
    ($py:expr, $($key:expr => $value:expr),* $(,)?) => {{
        let d = PyDict::new($py);
        $( d.set_item($key,$value)?; )*
        d.into_any()
    }};
}
mod authority;
mod brief;
mod commands;
mod context;
mod continuity;
mod facts;
mod family;
pub(crate) use family::household_project_matches;
pub(super) use facts::resident_answer;
mod home;
mod members;
mod provision;
mod speaker;
mod state;
mod style;
mod travel;
mod usage;
mod work;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    state::register(m)?;
    members::register(m)?;
    commands::register(m)?;
    style::register(m)?;
    home::register(m)?;
    continuity::register(m)?;
    authority::register(m)?;
    work::register(m)?;
    travel::register(m)?;
    brief::register(m)?;
    family::register(m)?;
    speaker::register(m)?;
    provision::register(m)?;
    usage::register(m)?;
    context::register(m)
}

fn get<'p>(d: &Obj<'p>, k: &str) -> PyResult<Obj<'p>> {
    d.call_method1("get", (k,))
}
fn required(d: &Obj<'_>, k: &str) -> PyResult<String> {
    d.get_item(k)?.extract()
}
fn text(d: &Obj<'_>, k: &str) -> PyResult<String> {
    let v = get(d, k)?;
    Ok(if v.is_truthy()? { v.str()?.to_string() } else { String::new() })
}
fn lower(d: &Obj<'_>, k: &str) -> PyResult<String> {
    Ok(text(d, k)?.to_lowercase())
}
fn id(v: &Obj<'_>) -> Option<i64> {
    if !v.is_exact_instance_of::<PyInt>() {
        return None;
    }
    v.extract::<i64>().ok().filter(|x| *x > 0)
}
fn clip(s: &str, n: usize) -> &str {
    &s[..s.char_indices().nth(n).map_or(s.len(), |x| x.0)]
}
fn spaces(s: &str) -> String {
    s.split_whitespace().collect::<Vec<_>>().join(" ")
}
fn bounded(s: &str, n: usize) -> String {
    clip(&spaces(s), n).to_owned()
}
fn error(msg: impl Into<String>) -> PyErr {
    PyValueError::new_err(msg.into())
}
fn rows<'p>(d: &Obj<'p>, k: &str) -> PyResult<Vec<Obj<'p>>> {
    let value = get(d, k)?;
    if !value.is_truthy()? {
        return Ok(Vec::new());
    }
    value.try_iter()?.collect()
}
fn revision(d: &Obj<'_>) -> PyResult<i64> {
    d.py().import("builtins")?.getattr("int")?.call1((d.call_method1("get", ("revision", 1))?,))?.extract()
}
fn touch(s: &Obj<'_>, now: &str) -> PyResult<()> {
    s.set_item("revision", revision(s)? + 1)?;
    s.set_item("updated_at", now)
}
fn pick<'p>(d: &Obj<'p>, keys: &[&str]) -> PyResult<Obj<'p>> {
    let out = PyDict::new(d.py());
    for k in keys {
        out.set_item(*k, d.get_item(*k)?)?;
    }
    Ok(out.into_any())
}
fn role(s: &str) -> PyResult<&'static str> {
    match s.trim().to_lowercase().as_str() {
        "gezin" | "household" | "huisgenoot" | "kerngezin" => Ok("gezin"),
        "familie_extern" | "familie" | "ouder" | "moeder" | "vader" | "extern" | "remote_family" => {
            Ok("familie_extern")
        }
        "bekende" | "vriend" | "buur" | "contact" | "known_contact" => Ok("bekende"),
        "gast" | "guest" | "bezoeker" => Ok("gast"),
        _ => Err(error("Rol moet 'gezin', 'familie_extern', 'bekende' of 'gast' zijn")),
    }
}
fn checked(s: &Obj<'_>, label: &str, maximum: usize) -> PyResult<String> {
    if !s.is_instance_of::<PyString>() {
        return Err(error(format!("{label} moet tekst zijn")));
    }
    let cleaned = spaces(&s.extract::<String>()?);
    if cleaned.is_empty() {
        return Err(error(format!("{label} mag niet leeg zijn")));
    }
    if cleaned.chars().nth(maximum).is_some() {
        return Err(error(format!("{label} is te lang (max {maximum} tekens)")));
    }
    Ok(cleaned)
}

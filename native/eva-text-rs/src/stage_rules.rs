//! HoloStage decisions. The manager still owns storage, locks and authenticated device I/O.
use super::relevance::separator;
use pyo3::{
    exceptions::{PyOSError, PyPermissionError, PyRuntimeError, PyValueError},
    prelude::*,
    types::{PyBool, PyDict, PyInt, PyList},
};
use regex::Regex;
use std::sync::LazyLock;
type Obj<'p> = Bound<'p, PyAny>;
type Map<'p> = Bound<'p, PyDict>;
const PRIVATE: &str = "private_household";
const SHARED: &str = "shared";
const SHOW: &str = "aurora_reveal";
const CINEMA: &str = "cinema_spotlight";
const CUSTOM: &str = "custom_spotlight";

macro_rules! dict {
    ($py:expr, $($field:ident=$v:expr),* $(,)?)=>{{
        let d=PyDict::new($py);
        $(d.set_item(stringify!($field),$v)?;)*
        d
    }}
}
macro_rules! invoke {
    ($obj:expr,$method:ident $(,$field:ident=$v:expr)* $(,)?)=>{{
        let obj=&$obj;
        let kwargs=dict!(obj.py(),$($field=$v),*);
        obj.call_method(stringify!($method),(),Some(&kwargs))?
    }}
}
pub(super) fn get<'p>(d: &Map<'p>, key: &str) -> PyResult<Obj<'p>> {
    Ok(d.get_item(key)?.unwrap_or_else(|| d.py().None().into_bound(d.py())))
}
pub(super) fn truth(d: &Map, key: &str) -> PyResult<bool> {
    get(d, key)?.is_truthy()
}
pub(super) fn text(d: &Map, key: &str, default: &str) -> PyResult<String> {
    let x = get(d, key)?;
    if x.is_truthy()? {
        x.str()?.extract()
    } else {
        Ok(default.to_owned())
    }
}
pub(super) fn folded(s: &Obj) -> PyResult<String> {
    s.str()?.call_method0("casefold")?.extract()
}
fn labels(d: &Map) -> PyResult<Vec<String>> {
    let raw = get(d, "items")?;
    let Ok(items) = raw.cast::<PyList>() else { return Ok(vec![]) };
    items.iter().take(16).map(|v| v.str()?.extract()).collect()
}
pub(super) fn any(text: &str, words: &[&str]) -> bool {
    words.iter().any(|w| text.contains(w))
}
fn privacy(private: bool) -> &'static str {
    if private {
        PRIVATE
    } else {
        SHARED
    }
}
pub(super) fn as_json<'p>(item: &Obj<'p>) -> PyResult<Obj<'p>> {
    Ok(invoke!(item, model_dump, mode = "json"))
}
fn shield(mgr: &Obj, now: &Obj) -> PyResult<bool> {
    invoke!(mgr.getattr("biometrics")?, is_privacy_shield_active, now = now).get_item(0)?.is_truthy()
}

mod actions;
mod dashboard;
mod state;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    actions::register(m)?;
    dashboard::register(m)?;
    state::register(m)
}

fn tv_grant<'p>(mgr: &Obj<'p>, label: &str, room: &str, now: Option<&Obj<'p>>) -> PyResult<Obj<'p>> {
    let kwargs = dict!(
        mgr.py(),
        label = format!("Cast {label}").chars().take(78).collect::<String>(),
        form_factor = "tv_cast",
        room_id = room,
        allow_private_cards_when_alone = false,
        ttl_hours = 720
    );
    if let Some(ts) = now {
        kwargs.set_item("now", ts)?
    }
    mgr.call_method("issue_device_token", (), Some(&kwargs))
}
fn revoke(mgr: &Obj, grant: &Obj, now: Option<&Obj>) -> PyResult<()> {
    let kwargs = PyDict::new(mgr.py());
    if let Some(ts) = now {
        kwargs.set_item("now", ts)?
    }
    mgr.call_method("revoke_device_grant", (grant.get_item("grant")?.get_item("grant_id")?.str()?,), Some(&kwargs))?;
    Ok(())
}

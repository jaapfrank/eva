//! Decisions around a local voice turn. The host owns devices, processes and leases.
use pyo3::prelude::*;
use pyo3::types::PyDict;
use regex::Regex;
use std::sync::LazyLock;

macro_rules! re {
    ($pattern:literal) => {{
        static RE: LazyLock<Regex> = LazyLock::new(|| Regex::new($pattern).unwrap());
        &*RE
    }};
}
type Dict<'p> = Bound<'p, PyDict>;
fn field<'p>(d: &Dict<'p>, key: &str) -> Option<Bound<'p, PyAny>> {
    d.get_item(key).ok().flatten().filter(|v| !v.is_none())
}
fn flag(d: &Dict<'_>, key: &str) -> bool {
    field(d, key).is_some_and(|v| v.is_truthy().unwrap_or(false))
}
fn text(d: &Dict<'_>, key: &str) -> String {
    field(d, key).and_then(|v| v.extract().ok()).unwrap_or_default()
}
mod media;
mod decoder;
mod realtime;
mod replay;
mod routes;
mod wake;

mod alerts;
mod assets;
mod home;
mod light_targets;
mod skills;
mod status;
mod wire;
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    alerts::register(m)?;
    skills::register(m)?;
    home::register(m)?;
    light_targets::register(m)?;
    status::register(m)?;
    assets::register(m)?;
    wire::register(m)?;
    media::register(m)?;
    decoder::register(m)?;
    replay::register(m)?;
    routes::register(m)?;
    realtime::register(m)?;
    wake::register(m)
}

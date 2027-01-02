//! Bind an admitted read to the exact HA ID and release only the configured
//! home coordinates for local lookup. Never repair an ID into another target.
use super::*;
use pyo3::types::PyBool;

#[pyfunction]
pub(super) fn ha_source_domain(entity_id: &str) -> Option<&str> {
    let (domain, name) = entity_id.split_once('.')?;
    let valid = |s: &str| !s.is_empty() && s.bytes().all(identifier_byte);
    (valid(domain) && valid(name)).then_some(domain)
}

#[pyfunction(signature = (row, entity_id, *, live=false))]
pub(super) fn ha_source_row<'p>(
    row: &Obj<'p>,
    entity_id: &str,
    live: bool,
) -> PyResult<Option<Map<'p>>> {
    let Ok(data) = row.cast::<PyDict>() else {
        return Ok(None);
    };
    if ha_source_domain(entity_id).is_none()
        || !field(data, "entity_id")?.eq(entity_id)?
        || (live
            && (!field(data, "state")?.is_instance_of::<PyString>()
                || !field(data, "attributes")?.is_instance_of::<PyDict>()))
    {
        return Ok(None);
    }
    Ok(Some(data.clone()))
}

fn mapping(value: &Obj<'_>) -> PyResult<bool> {
    Ok(value.is_instance_of::<PyDict>()
        || value.is_instance(&value.py().import("collections.abc")?.getattr("Mapping")?)?)
}

#[pyfunction]
fn ha_home_point(row: &Obj<'_>) -> PyResult<Option<(f64, f64)>> {
    if !mapping(row)? || !row.call_method1("get", ("entity_id",))?.eq("zone.home")? {
        return Ok(None);
    }
    let status = row.call_method1("get", ("state",))?;
    let attrs = row.call_method1("get", ("attributes",))?;
    if !status.is_instance_of::<PyString>()
        || !mapping(&attrs)?
        || matches!(
            status
                .call_method0("strip")?
                .call_method0("casefold")?
                .extract::<&str>()?,
            "" | "unknown" | "unavailable"
        )
    {
        return Ok(None);
    }
    let number = |key: &str| -> PyResult<Option<f64>> {
        let v = attrs.call_method1("get", (key,))?;
        Ok(
            if !v.is_instance_of::<PyBool>()
                && (v.is_instance_of::<PyFloat>() || v.is_instance_of::<PyInt>())
            {
                v.extract().ok()
            } else {
                None
            },
        )
    };
    Ok(number("latitude")?
        .zip(number("longitude")?)
        .filter(|&(lat, lon)| crate::home_zone::valid([lon, lat])))
}

// The provider has already checked the private audience and live read authority.
// Never replace a resident's own configured town with the shared home zone.
#[pyfunction]
fn ha_home_resident(ctx: &Map<'_>, principal: &str) -> PyResult<bool> {
    Ok(field(ctx, "allowed")?.extract::<bool>().unwrap_or(false)
        && field(ctx, "member_id")?
            .extract::<&str>()
            .is_ok_and(|id| !id.is_empty())
        && matches!(
            field(ctx, "speaker_role")?.extract::<&str>(),
            Ok("gezinshoofd" | "gezin")
        )
        && field(ctx, "home_location")?.eq("")?
        && field(ctx, "person_principal_id")?.eq(principal)?)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(ha_source_domain, m)?)?;
    m.add_function(wrap_pyfunction!(ha_source_row, m)?)?;
    m.add_function(wrap_pyfunction!(ha_home_point, m)?)?;
    m.add_function(wrap_pyfunction!(ha_home_resident, m)?)
}

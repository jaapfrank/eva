//! Only inventory reads use the reduced projection. Command replies stay intact.
use super::audio::wyoming::Object;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList};

#[path = "../../eva-native-rs/src/inventory.rs"]
mod inventory;

#[pyfunction]
fn inventory_projection<'py>(
    py: Python<'py>,
    data: &[u8],
    wall: bool,
) -> Option<Bound<'py, PyBytes>> {
    if !(1..=8_388_608).contains(&data.len()) {
        return None;
    }
    let reduced = py.detach(|| inventory::project(data, wall))?;
    Some(PyBytes::new(py, &reduced))
}

// Only files created by the ring may be evicted. A malformed index must
// never turn an arbitrary filename into an unlink request.
#[pyfunction]
fn snapshot_window<'py>(
    items: &Bound<'py, PyList>,
    directory: std::path::PathBuf,
    limit: usize,
    fresh: &Bound<'py, PyAny>,
) -> PyResult<(Bound<'py, PyList>, Vec<String>)> {
    let kept = PyList::empty(items.py());
    let mut expired = Vec::new();
    let mut active = std::collections::HashSet::new();
    for row in items.iter() {
        let Ok(item) = row.cast::<PyDict>() else {
            continue;
        };
        let field = |key| item.get_item(key).ok().flatten()?.extract::<String>().ok();
        let (Some(id), Some(name), Some(time)) = (
            field("snapshot_id"),
            field("filename"),
            field("captured_at"),
        ) else {
            continue;
        };
        let Some(hash) = id.strip_prefix("snap_") else {
            continue;
        };
        if hash.len() != 24
            || !hash.bytes().all(|c| matches!(c,b'0'..=b'9'|b'a'..=b'f'))
            || !matches!(name.strip_prefix(&id), Some(".jpg" | ".png" | ".webp"))
            || active.contains(&name)
        {
            continue;
        }
        let Some(valid) = fresh.call1((time,))?.extract::<Option<bool>>()? else {
            continue;
        };
        if valid
            && kept.len() < limit
            && directory
                .join(&name)
                .symlink_metadata()
                .is_ok_and(|m| m.is_file())
        {
            kept.append(row)?;
            active.insert(name);
        } else {
            expired.push(name);
        }
    }
    expired.retain(|name| !active.contains(name));
    Ok((kept, expired))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(snapshot_window, m)?)?;
    m.add_function(wrap_pyfunction!(inventory_projection, m)?)
}

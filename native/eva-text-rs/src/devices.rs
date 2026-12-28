//! Only inventory reads use the reduced projection. Command replies stay intact.
use super::audio::wyoming::Object;
use pyo3::prelude::*;
use pyo3::types::PyBytes;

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

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(inventory_projection, m)?)
}

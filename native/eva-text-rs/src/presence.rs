//! Caller holds the adapter lock and checks generation and source permissions.
//! Keep snapshots in the existing Python dictionary so invalidation is atomic.
use pyo3::prelude::*;
use pyo3::types::PyDict;

const TTL: f64 = 30.0;
const CAPACITY: usize = 128;

fn expire(cache: &Bound<'_, PyDict>, now: f64) -> PyResult<()> {
    let mut stale = Vec::new();
    for (key, entry) in cache.iter() {
        let age = now - entry.get_item(0)?.extract::<f64>()?;
        if !(0.0..=TTL).contains(&age) {
            stale.push(key);
        }
    }
    for key in stale {
        cache.del_item(key)?;
    }
    Ok(())
}

#[pyfunction]
pub(super) fn presence_lookup<'py>(
    cache: &Bound<'py, PyDict>,
    key: &str,
    now: f64,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    expire(cache, now)?;
    let Some(entry) = cache.get_item(key)? else {
        return Ok(None);
    };
    // Promote without extending validity.
    cache.del_item(key)?;
    cache.set_item(key, &entry)?;
    Ok(Some(entry.get_item(1)?))
}

#[pyfunction]
pub(super) fn presence_store(
    cache: &Bound<'_, PyDict>,
    key: &str,
    now: f64,
    memory: &Bound<'_, PyAny>,
) -> PyResult<()> {
    expire(cache, now)?;
    if cache.contains(key)? {
        cache.del_item(key)?;
    }
    cache.set_item(key, (now, memory))?;
    while cache.len() > CAPACITY {
        let Some((oldest, _)) = cache.iter().next() else {
            break;
        };
        cache.del_item(oldest)?;
    }
    Ok(())
}

#[pyfunction]
pub(super) fn presence_forget(cache: &Bound<'_, PyDict>, prefix: &str) -> PyResult<()> {
    for key in cache.keys().iter() {
        if key.extract::<String>()?.starts_with(prefix) {
            cache.del_item(key)?;
        }
    }
    Ok(())
}

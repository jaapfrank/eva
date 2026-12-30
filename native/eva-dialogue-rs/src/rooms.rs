//! Sensor fusion within the caller's existing state-file lock. No retained
//! history outside the bounded room and source dictionaries.
use super::Obj;
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyFloat, PyList};
use std::collections::BTreeSet;

const API: &str = "eva.application.home_proprioception";
const MAX_VARIANCE: f64 = 1_000_000.0;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(room_decay, m)?)?;
    m.add_function(wrap_pyfunction!(room_ingest, m)?)?;
    Ok(())
}

pub(super) fn finite(raw: &Obj<'_>, default: f64, lo: f64, hi: f64) -> PyResult<f64> {
    let py = raw.py();
    if raw.is_none() {
        return Ok(default);
    }
    let number = if raw.is_instance_of::<PyFloat>() {
        raw.extract::<f64>()?
    } else {
        match py.import("builtins")?.call_method1("float", (raw,)) {
            Ok(v) => v.extract()?,
            Err(e)
                if e.is_instance_of::<PyTypeError>(py) || e.is_instance_of::<PyValueError>(py) =>
            {
                return Ok(default)
            }
            Err(e) => return Err(e),
        }
    };
    Ok(if !number.is_finite() {
        default
    } else if number <= lo {
        lo
    } else {
        number.min(hi)
    })
}

// Python's decimal rounding of a binary float is not equivalent to scaling
// by 10000 and rounding the intermediate value, especially near a half tie.
pub(super) fn rounded(py: Python<'_>, value: f64, digits: u8) -> PyResult<f64> {
    PyFloat::new(py, value)
        .call_method1("__round__", (digits,))?
        .extract()
}

pub(super) fn decay(room: &Bound<'_, PyDict>, now: &Obj<'_>, stamp: &Obj<'_>) -> PyResult<(f64, f64)> {
    let py = room.py();
    let updated = match room.get_item("updated_at")? {
        Some(t) if t.is_truthy()? => t.str()?,
        _ => stamp.str()?,
    };
    let elapsed = match py.import(API)?.call_method1("_parse_iso", (updated,)) {
        Ok(start) => now
            .sub(start)?
            .call_method0("total_seconds")?
            .extract::<f64>()?
            .clamp(0.0, 86_400.0),
        Err(e) if e.is_instance_of::<PyValueError>(py) => 0.0,
        Err(e) => return Err(e),
    };
    let fade = |key: &str, tau: f64| -> PyResult<f64> {
        let Some(raw) = room.get_item(key)? else {
            return Ok(0.0);
        };
        let value = finite(&raw, 0.0, 0.0, 1.0)? * (-elapsed / tau).exp();
        let result = rounded(py, value, 4)?;
        Ok(if result < 0.01 { 0.0 } else { result.min(1.0) })
    };
    Ok((
        fade("motion_energy", 90.0)?,
        fade("occupancy_probability", 240.0)?,
    ))
}

#[pyfunction]
fn room_decay<'py>(room: &Bound<'py, PyDict>, now: &Obj<'py>) -> PyResult<Bound<'py, PyDict>> {
    let stamp = room.py().import(API)?.call_method1("_iso", (now,))?;
    let (motion, occupancy) = decay(room, now, &stamp)?;
    let snapshot = room.copy()?;
    snapshot.set_item("motion_energy", motion)?;
    snapshot.set_item("occupancy_probability", occupancy)?;
    Ok(snapshot)
}

struct Radio {
    alpha: f64,
    threshold: f64,
    floor: f64,
    slope: f64,
    peak: f64,
}

impl Radio {
    fn response(&self, value: f64, mean: f64, variance: f64) -> (f64, f64, f64) {
        let delta = (value - mean).abs().min(1000.0);
        let impulse = if delta < self.threshold {
            0.0
        } else {
            (self.floor + (delta - self.threshold) * self.slope).min(self.peak)
        };
        let ema = mean + self.alpha * (value - mean);
        (impulse, ema, 0.75 * variance + 0.25 * (delta * delta))
    }
}

fn update_source(
    sources: &Bound<'_, PyDict>,
    kind: &str,
    source: &str,
    value: f64,
    stamp: &Obj<'_>,
    variance: &mut f64,
) -> PyResult<f64> {
    let py = sources.py();
    let key = format!("{kind}:{source}");
    let previous = sources.get_item(&key)?.filter(|r| !r.is_none());
    let mut impulse = 0.0;
    let mut ema = value;
    let source_variance = match kind {
        "motion_binary" | "light_state" => {
            if kind == "motion_binary" && value >= 0.5 {
                impulse = 0.92;
            } else if kind == "light_state" {
                if let Some(prev) = previous {
                    let last = finite(
                        &prev.call_method1("get", ("last_value",))?,
                        value,
                        -1e6,
                        1e6,
                    )?;
                    if (value - last).abs() >= 0.5 {
                        impulse = 0.78;
                    }
                }
            }
            rounded(py, *variance, 4)?
        }
        "zigbee_lqi" | "wifi_rtt_ms" => {
            if let Some(prev) = previous {
                let radio = if kind == "zigbee_lqi" {
                    Radio {
                        alpha: 0.25,
                        threshold: 4.5,
                        floor: 0.25,
                        slope: 0.055,
                        peak: 0.88,
                    }
                } else {
                    Radio {
                        alpha: 0.3,
                        threshold: 3.5,
                        floor: 0.18,
                        slope: 0.04,
                        peak: 0.65,
                    }
                };
                let mean = finite(&prev.call_method1("get", ("ema",))?, value, -1e6, 1e6)?;
                let var = finite(&prev.call_method1("get", ("var",))?, 0.0, 0.0, MAX_VARIANCE)?;
                let (power, average, next) = radio.response(value, mean, var);
                impulse = power;
                ema = average;
                *variance = rounded(py, next, 4)?.min(MAX_VARIANCE);
            }
            ema = rounded(py, ema, 3)?;
            // First samples inherit the unrounded attenuated variance.
            *variance
        }
        _ => return Ok(0.0),
    };
    let sample = PyDict::new(py);
    sample.set_item("last_value", value)?;
    sample.set_item("ema", ema)?;
    sample.set_item("var", source_variance)?;
    sample.set_item("seen_at", stamp)?;
    sources.set_item(key, sample)?;
    Ok(impulse)
}

// Stable descending timestamps preserve insertion order when samples tied.
fn recent<'py>(items: Bound<'py, PyDict>, key: &str, limit: usize) -> PyResult<Bound<'py, PyDict>> {
    if items.len() <= limit {
        return Ok(items);
    }
    let mut rows = Vec::with_capacity(items.len());
    for (id, item) in items.iter() {
        let mut stamp = item.call_method1("get", (key, ""))?;
        if key == "updated_at" {
            stamp = if stamp.is_truthy()? {
                stamp.str()?.into_any()
            } else {
                "".into_pyobject(items.py())?.into_any()
            };
        }
        rows.push((stamp, id, item));
    }
    let mut failure = None;
    rows.sort_by(|a, b| {
        b.0.compare(&a.0).unwrap_or_else(|e| {
            failure = Some(e);
            std::cmp::Ordering::Equal
        })
    });
    if let Some(error) = failure {
        return Err(error);
    }
    let result = PyDict::new(items.py());
    for (_, id, item) in rows.into_iter().take(limit) {
        result.set_item(id, item)?;
    }
    Ok(result)
}

#[pyfunction]
pub(super) fn room_ingest<'py>(
    state: &Bound<'py, PyDict>,
    room_id: &str,
    source_id: &str,
    metric_kind: &str,
    value: &Obj<'py>,
    now: &Obj<'py>,
) -> PyResult<Bound<'py, PyDict>> {
    let py = state.py();
    let value = finite(value, 0.0, -500.0, 100_000.0)?;
    let rooms = state.as_any().get_item("rooms")?.cast_into::<PyDict>()?;
    let stamp = py.import(API)?.call_method1("_iso", (now,))?;
    let room = match rooms.get_item(room_id)? {
        Some(old) => old.cast_into::<PyDict>()?,
        None => PyDict::new(py),
    };
    let (motion, occupancy) = decay(&room, now, &stamp)?;
    let sources = match room.get_item("sources")? {
        Some(raw) if raw.is_truthy()? => {
            if let Ok(map) = raw.cast::<PyDict>() {
                map.copy()?
            } else {
                py.import("builtins")?
                    .call_method1("dict", (raw,))?
                    .cast_into::<PyDict>()?
            }
        }
        _ => PyDict::new(py),
    };
    let mut variance = finite(
        &room.call_method1("get", ("signal_variance",))?,
        0.0,
        0.0,
        MAX_VARIANCE,
    )? * 0.85;
    let impulse = update_source(
        &sources,
        metric_kind,
        source_id,
        value,
        &stamp,
        &mut variance,
    )?;
    let sources = recent(sources, "seen_at", 24)?;
    let mut modalities = BTreeSet::new();
    for (key, _) in sources.iter() {
        let name = key.extract::<&str>()?;
        modalities.insert(name.split_once(':').map_or(name, |p| p.0).to_owned());
    }
    let last = if impulse >= 0.20 {
        stamp.clone()
    } else {
        room.call_method1("get", ("last_motion_at",))?
    };
    let record = PyDict::new(py);
    record.set_item("room_id", room_id)?;
    record.set_item(
        "occupancy_probability",
        rounded(py, occupancy.max((impulse * 1.05).min(0.98)), 4)?.min(1.0),
    )?;
    record.set_item(
        "motion_energy",
        rounded(py, motion.max(impulse), 4)?.min(1.0),
    )?;
    record.set_item(
        "signal_variance",
        rounded(py, variance.min(MAX_VARIANCE), 4)?,
    )?;
    record.set_item("sources", sources)?;
    record.set_item("active_modalities", PyList::new(py, modalities)?)?;
    record.set_item("last_motion_at", last)?;
    record.set_item("updated_at", stamp)?;
    rooms.set_item(room_id, &record)?;
    if rooms.len() > 32 {
        state.set_item("rooms", recent(rooms, "updated_at", 32)?)?;
    }
    Ok(record)
}

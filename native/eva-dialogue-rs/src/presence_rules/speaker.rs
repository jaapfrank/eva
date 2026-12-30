//! Prepare an entire enrollment in private, then publish to the caller's
//! in-memory document. Consent is checked again by the adapter before I/O.
//! The existing native audio backend remains the sole vector scorer.
use super::*;
use pyo3::types::{PyFloat, PyInt};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(presence_members, m)?)?;
    m.add_function(wrap_pyfunction!(presence_enroll, m)?)?;
    m.add_function(wrap_pyfunction!(presence_summary, m)?)
}
#[pyfunction]
fn presence_members<'p>(state: &Obj<'p>) -> PyResult<Obj<'p>> {
    let result = PyDict::new(state.py());
    let rows = get(state, "members")?;
    if rows.is_truthy()? {
        for m in rows.try_iter()? {
            let m = m?;
            if resident(&m)? && get(&m, "status")?.eq("active")? {
                let id = m.get_item("member_id")?.str()?.to_string();
                result.set_item(id, m)?;
            }
        }
    }
    Ok(result.into_any())
}
#[pyfunction]
fn presence_summary<'p>(allowed: &Obj<'p>, stats: &Obj<'p>, evidence: &str) -> PyResult<Obj<'p>> {
    let py = allowed.py();
    let mut members = Vec::new();
    for (key, m) in allowed.cast::<PyDict>()?.iter() {
        let summary = stats.cast::<PyDict>()?.get_item(&key)?;
        let (spaces, n, stamp) = if let Some(row) = summary {
            (row.get_item(0)?, row.get_item(1)?.extract::<u64>()?, row.get_item(2)?)
        } else {
            (PyList::empty(py).into_any(), 0, py.None().into_bound(py))
        };
        members.push(record!(py,"member_id"=>key,"display_name"=>m.get_item("display_name")?,"role"=>m.get_item("role")?,
            "enrolled"=>spaces.is_truthy()?,"spaces"=>spaces,"sample_count"=>n,"updated_at"=>stamp));
    }
    Ok(
        record!(py,"contract"=>"EvaSpeakerBiometricsSummary/v1","evidence_kind"=>evidence,"cloud_storage"=>false,"members"=>members),
    )
}

fn pitch(meta: &Obj<'_>) -> PyResult<Option<f64>> {
    if meta.is_none() {
        return Ok(None);
    }
    let hz = get(meta, "f0_median_hz")?;
    Ok(hz.extract::<f64>().ok().filter(|v| (65.0..=380.0).contains(v)))
}
fn numeric(vector: &Obj<'_>) -> PyResult<()> {
    for value in vector.try_iter()? {
        let v = value?;
        if !(v.is_exact_instance_of::<PyFloat>() || v.is_exact_instance_of::<PyInt>()) {
            return Err(invalid("Ongeldig stemprofiel"));
        }
    }
    Ok(())
}
// Use exact decimal rounding for compatibility with the persisted vectors.
// An already rounded exemplar requires no string or Python float conversion.
fn rounded(vector: &Obj<'_>, dim: usize) -> PyResult<Vec<f64>> {
    let mut values = vector.extract::<Vec<f64>>()?;
    if values.len() != dim {
        return Err(invalid("Ongeldig bestaand stemvoorbeeld"));
    }
    for v in &mut values {
        if !v.is_finite() {
            return Err(invalid("Ongeldig stemprofiel"));
        }
        if (*v * 1e6).round_ties_even() / 1e6 != *v {
            *v = format!("{:.6}", *v).parse().map_err(|_| invalid("Ongeldig stemprofiel"))?;
        }
    }
    Ok(values)
}

struct Previous<'p> {
    vector: Option<Obj<'p>>,
    examples: Vec<Vec<f64>>,
    count: usize,
}
fn prepare<'p>(model: &Obj<'p>, old: &Obj<'p>, dim: usize) -> PyResult<Previous<'p>> {
    if old.is_none() {
        return Ok(Previous { vector: None, examples: Vec::new(), count: 1 });
    }
    let vector = old.get_item("vector")?;
    if !vector.is_instance_of::<PyList>() || vector.len()? != dim {
        return Err(invalid("Ongeldig bestaand stemprofiel"));
    }
    numeric(&vector)?;
    let count = old.call_method1("get", ("samples", 1))?;
    if !count.is_exact_instance_of::<PyInt>() || count.lt(1)? {
        return Err(invalid("Ongeldig aantal stemvoorbeelden"));
    }
    let count = if count.ge(31)? { 32 } else { count.extract::<usize>()? + 1 };
    let mut examples = Vec::new();
    let stored = get(old, "exemplars")?;
    if stored.is_truthy()? {
        for row in stored.try_iter()? {
            let row = row?;
            if examples.len() >= 10 || !row.is_instance_of::<PyList>() || row.len()? != dim {
                return Err(invalid("Ongeldig bestaand stemvoorbeeld"));
            }
            examples.push(rounded(&row, dim)?);
        }
    }
    if examples.is_empty() {
        let normalized = model.call_method1("speaker_embedding", (&vector,))?.get_item(1)?;
        examples.push(rounded(&normalized, dim)?);
    }
    Ok(Previous { vector: Some(vector), examples, count })
}
fn copy_map<'p>(parent: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    let raw = get(parent, key)?;
    if raw.is_none() {
        return Ok(PyDict::new(parent.py()).into_any());
    }
    Ok(raw.cast::<PyDict>()?.copy()?.into_any())
}
#[pyfunction]
fn presence_enroll<'p>(
    model: &Obj<'p>,
    state: &Obj<'p>,
    id: &str,
    display: &str,
    updates: &Obj<'p>,
    stamp: &str,
) -> PyResult<Obj<'p>> {
    let py = state.py();
    let profiles = state.get_item("profiles")?;
    let entry = copy_map(&profiles, id)?;
    let spaces = copy_map(&entry, "spaces")?;
    let mut result = PyDict::new(py).into_any();
    for update in updates.try_iter()? {
        let update = update?;
        let space = update.get_item(0)?.extract::<String>()?;
        let vector = update.get_item(1)?;
        let meta = update.get_item(2)?;
        let dim = match space.as_str() {
            "dsp64" => 64,
            "ecapa192" | "sherpa192" => 192,
            "sherpa256" => 256,
            "sherpa512" => 512,
            _ => return Err(invalid("Ongeldige dimensie van stemprofiel")),
        };
        if vector.len()? != dim {
            return Err(invalid("Ongeldige dimensie van stemprofiel"));
        }
        numeric(&vector)?;
        let old = get(&spaces, &space)?;
        let Previous { vector: prior, mut examples, count } = prepare(model, &old, dim)?;
        let output = model.call_method1("enroll_vectors", (vector, prior, &examples, count))?;
        let centroid = rounded(&output.get_item(0)?, dim)?;
        let replacement = rounded(&output.get_item(1)?, dim)?;
        let slot = output.get_item(2)?.extract::<usize>()?;
        if slot < examples.len() {
            examples[slot] = replacement;
        } else {
            examples.push(replacement);
        }
        if examples.len() > 10 {
            examples.remove(0);
        }
        let doc = record!(py,"vector"=>centroid,"exemplars"=>examples,"samples"=>count,"updated_at"=>stamp);
        let estimate = match (pitch(&old)?, pitch(&meta)?) {
            (Some(a), Some(b)) => Some(0.65 * a + 0.35 * b),
            (a, b) => a.or(b),
        };
        if let Some(hz) = estimate {
            let value = py.import("builtins")?.call_method1("round", (hz, 1))?;
            doc.set_item("f0_median_hz", &value)?;
            entry.set_item("f0_median_hz", value)?;
        }
        spaces.set_item(&space, doc)?;
        result = record!(py,"member_id"=>id,"display_name"=>display,"space"=>space,"samples"=>count,"updated_at"=>stamp,"meta"=>meta);
    }
    entry.set_item("member_id", id)?;
    entry.set_item("display_name", display)?;
    entry.set_item("updated_at", stamp)?;
    entry.set_item("spaces", spaces)?;
    profiles.set_item(id, entry)?;
    Ok(result)
}

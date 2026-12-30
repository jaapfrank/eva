//! Face profile identity keys, enrollment decisions and local observation projection.
use super::super::biometrics::{face_candidate, face_correction_quality, normalize_array, packed_face};
use super::*;
use pyo3::types::PyFloat;
use std::collections::HashSet;
pub(super) fn valid_label(value: &Obj) -> PyResult<String> {
    let s = value.extract::<&str>().unwrap_or_default();
    if s.trim().is_empty() || s.chars().count() > 120 || s.chars().any(|c| c < ' ' || c == '\u{7f}') {
        return Err(val("invalid enrolled face label"));
    }
    Ok(s.into())
}

#[pyfunction]
fn face_blob<'p>(value: &Obj<'p>) -> PyResult<Bound<'p, PyBytes>> {
    let bad = || val("enrolled profile encoding differs from ArcFace float32");
    let bytes = value.cast::<PyBytes>().map_err(|_| bad())?.as_bytes();
    if bytes.len() != 2048 {
        return Err(bad());
    }
    let mut values = [0.; 512];
    for (v, part) in values.iter_mut().zip(bytes.as_chunks::<4>().0) {
        *v = f32::from_le_bytes(*part) as f64;
        if !v.is_finite() {
            return Err(val("face vector must contain 512 finite values"));
        }
    }
    packed_face(value.py(), normalize_array(values, false)?)
}
#[pyfunction]
fn face_metadata(label: &Obj, quality: &Obj) -> PyResult<String> {
    let name = valid_label(label)?;
    if !quality.is_none()
        && (!(quality.is_exact_instance_of::<PyInt>() || quality.is_exact_instance_of::<PyFloat>())
            || !quality.extract::<f64>()?.is_finite())
    {
        return Err(val("invalid enrolled face quality"));
    }
    Ok(name)
}
#[pyfunction]
fn face_name(value: &Obj) -> PyResult<String> {
    let Ok(s) = value.extract::<&str>() else { return Ok(String::new()) };
    folded(&PyString::new(value.py(), &s.split_whitespace().collect::<Vec<_>>().join(" ")))
}
#[pyfunction]
fn face_eligible(member: &Map) -> PyResult<bool> {
    Ok(get(member, "status")?.eq("active")?
        && !face_name(&get(member, "member_id")?)?.is_empty()
        && !face_name(&get(member, "display_name")?)?.is_empty()
        && matches!(
            text(member, "role", "")?.as_str(),
            "gezinshoofd" | "gezin" | "familie_extern" | "bekende"
        ))
}
#[pyfunction]
fn face_index<'p>(state: &Map<'p>) -> PyResult<(Map<'p>, Map<'p>)> {
    let ids = PyDict::new(state.py());
    let names = PyDict::new(state.py());
    for row in rows(state, "members")? {
        for (index, k) in [(&ids, "member_id"), (&names, "display_name")] {
            let key = face_name(&get(&row, k)?)?;
            let entries = if let Some(v) = index.get_item(&key)? {
                v.cast_into::<PyList>()?
            } else {
                let list = PyList::empty(state.py());
                index.set_item(key, &list)?;
                list
            };
            entries.append(&row)?;
        }
    }
    Ok((ids, names))
}
#[pyfunction]
fn face_lookup<'p>(ids: &Map<'p>, names: &Map<'p>, value: &Obj, id_only: bool) -> PyResult<Option<Map<'p>>> {
    let key = face_name(value)?;
    if key.is_empty() {
        return Ok(None);
    }
    let mut items = get(ids, &key)?;
    if items.is_none() && !id_only {
        items = get(names, &key)?
    }
    if !items.is_truthy()? {
        return Ok(None);
    }
    let row = items.get_item(0)?.cast_into::<PyDict>()?;
    let id = face_name(&get(&row, "member_id")?)?;
    if items.len()? != 1 || get(ids, &id)?.len()? != 1 {
        return Err(val("Deze naam is niet eenduidig. Kies één persoon uit de personenlijst."));
    }
    Ok(Some(row))
}
#[pyfunction]
fn face_binding<'p>(ids: &Map<'p>, names: &Map<'p>, id: &Obj, name: &Obj) -> PyResult<Option<Map<'p>>> {
    let by_id = id.is_truthy()?;
    if !by_id {
        let key = face_name(name)?;
        if ids.contains(&key)? && names.contains(&key)? && !get(ids, &key)?.eq(get(names, &key)?)? {
            return Ok(None);
        }
    }
    match face_lookup(ids, names, if by_id { id } else { name }, by_id) {
        Ok(Some(person)) if face_eligible(&person)? => Ok(Some(person)),
        Err(e) if !e.is_instance_of::<PyValueError>(ids.py()) => Err(e),
        _ => Ok(None),
    }
}
#[pyfunction]
pub(super) fn face_match_row<'p>(
    vector: &Obj<'p>,
    profiles: &Obj,
    area: &Obj,
    unique: bool,
) -> PyResult<Map<'p>> {
    let py = vector.py();
    match face_candidate(vector, profiles, area, unique)? {
        Some((label, score, margin)) => Ok(kw!(
            py,
            status = "known_candidate",
            person_label = label,
            similarity_ppm = score,
            margin_ppm = margin
        )),
        None => Ok(kw!(py, status = "unknown")),
    }
}
#[pyfunction]
fn face_bound_match<'p>(directory: &Obj<'p>, d: &Map<'p>, profiles: &Obj<'p>) -> PyResult<Map<'p>> {
    let py = d.py();
    if profiles.is_truthy()? {
        let area = py.import("builtins")?.call_method1(
            "int",
            (if truth(d, "oppervlak")? { get(d, "oppervlak")? } else { 0i64.into_pyobject(py)?.into_any() },),
        )?;
        let matched = face_match_row(&d.as_any().get_item("embedding")?, profiles, &area, true)?;
        if get(&matched, "status")?.eq("known_candidate")? {
            let id = get(&matched, "person_label")?;
            let person = directory.call_method("lookup", (&id,), Some(&kw!(py, id_only = true)))?;
            if !person.is_none() && face_eligible(person.cast::<PyDict>()?)? {
                matched.set_item("member_id", id)?;
                matched.set_item("role", person.get_item("role")?)?;
                matched.set_item("person_label", person.get_item("display_name")?)?;
                return Ok(matched);
            }
        }
    }
    Ok(kw!(py, status = "unknown"))
}
fn sequence(v: &Obj) -> bool {
    v.is_instance_of::<PyList>() || v.is_instance_of::<PyTuple>()
}
#[pyfunction]
fn face_project<'p>(directory: &Obj<'p>, d: &Map<'p>, profiles: &Obj<'p>, exact: bool) -> PyResult<Map<'p>> {
    let py = d.py();
    let raw = get(d, "bbox")?;
    let box_ = if sequence(&raw) {
        py.import("builtins")?.call_method1("list", (raw,))?
    } else {
        PyList::empty(py).into_any()
    };
    let result = kw!(py, bbox = &box_, status = "unknown");
    let mut valid = box_.len()? == 4 && sequence(&get(d, "embedding")?);
    let mut incomplete = false;
    for key in ["det_score", "sharpness", "frontal_pose"] {
        if exact && key != "det_score" && !d.contains(key)? {
            incomplete = true;
            continue;
        }
        let v = get(d, key)?;
        let metric = if !v.is_instance_of::<PyBool>()
            && (v.is_instance_of::<PyFloat>() || v.is_instance_of::<PyInt>())
            && v.gt(0)?
            && v.le(1)?
        {
            v.extract::<f64>()?
        } else {
            valid = false;
            0.
        };
        result.set_item(key, metric)?;
    }
    if valid {
        let candidate = face_bound_match(directory, d, profiles)?;
        if !incomplete || get(&candidate, "similarity_ppm")?.eq(1000000)? {
            result.call_method1("update", (candidate,))?;
        }
    }
    Ok(result)
}
#[pyfunction]
fn face_correction<'p>(faces: &Obj<'p>) -> PyResult<(Map<'p>, f64)> {
    if faces.len()? > 1 {
        return Err(val("Meerdere gezichten zichtbaar. Kies een foto met één persoon."));
    }
    let bad = || val("Kies een scherpe foto waarop één gezicht duidelijk van voren te zien is.");
    if faces.len()? == 0 {
        return Err(bad());
    }
    let face = faces.get_item(0)?.cast_into::<PyDict>()?;
    let q = face_correction_quality(&face).ok_or_else(bad)?;
    Ok((face, PyFloat::new(faces.py(), q).call_method1("__round__", (4,))?.extract()?))
}
fn area(d: &Map) -> PyResult<i64> {
    get(d, "oppervlak")?.extract()
}
fn metric(d: &Map, k: &str) -> PyResult<f64> {
    get(d, k)?.extract()
}
fn details<'p>(py: Python<'p>, count: usize, chosen: Option<&Map>) -> PyResult<Map<'p>> {
    let (a, q) = if let Some(face) = chosen {
        (
            area(face).unwrap_or_default().max(0),
            (metric(face, "det_score").unwrap_or_default() * 100.).round_ties_even().clamp(0., 100.) as i64,
        )
    } else {
        (0, 0)
    };
    Ok(kw!(py, faces_detected = count, largest_face_area_px = a, largest_det_score_pct = q))
}
#[pyfunction]
fn face_diagnostics<'p>(faces: &Obj<'p>) -> PyResult<Map<'p>> {
    let mut largest = None;
    let mut highest = i64::MIN;
    for d in faces.try_iter()? {
        let d = d?.cast_into::<PyDict>()?;
        let n = area(&d).unwrap_or_default();
        if n > highest {
            highest = n;
            largest = Some(d)
        }
    }
    details(faces.py(), faces.len()?, largest.as_ref())
}
#[pyfunction]
fn face_enrollment_target<'p>(
    faces: &Obj<'p>,
    name: &Obj<'p>,
    matcher: &Obj<'p>,
) -> PyResult<(Map<'p>, f64, Map<'p>)> {
    let py = faces.py();
    let mut valid = vec![];
    for d in faces.try_iter()? {
        let d = d?.cast_into::<PyDict>()?;
        if area(&d)? >= 1100 && metric(&d, "det_score")? >= 0.55 {
            valid.push(d)
        }
    }
    if valid.is_empty() {
        return Err(val(
            "Geen scherp gezicht herkend op deze foto – kijk recht in de camera met voldoende licht",
        ));
    }
    if valid.len() > 1 {
        let matches = matcher.call1((&valid,))?;
        let mut named = HashSet::new();
        let mut unknown = vec![];
        let largest = valid.iter().map(|d| area(d).unwrap_or_default()).max().unwrap_or_default();
        for (d, m) in valid.iter().zip(matches.try_iter()?) {
            let m = m?.cast_into::<PyDict>()?;
            if get(&m, "status")?.eq("known_candidate")? {
                for k in ["member_id", "person_label"] {
                    let value = get(&m, k)?;
                    if value.is_truthy()? {
                        named.insert(folded(&value)?);
                    }
                }
            } else if area(d)? as f64 >= largest as f64 * 0.35 {
                unknown.push(d.clone())
            }
        }
        if unknown.len() == 1 && !named.contains(&face_name(name)?) {
            valid = unknown
        }
    }
    if valid.len() > 1 && area(&valid[1])? as f64 > area(&valid[0])? as f64 * 0.45 {
        return Err(val(
            "Meerdere gezichten zichtbaar op de foto – gebruik een foto met één persoon in beeld",
        ));
    }
    let chosen = valid.remove(0);
    let q = (0.45 * metric(&chosen, "det_score")?
        + 0.30 * metric(&chosen, "sharpness")?
        + 0.25 * metric(&chosen, "frontal_pose")?)
    .min(1.);
    let stats = details(py, faces.len()?, Some(&chosen))?;
    Ok((chosen, PyFloat::new(py, q).call_method1("__round__", (4,))?.extract()?, stats))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(face_blob, m)?)?;
    m.add_function(wrap_pyfunction!(face_metadata, m)?)?;
    m.add_function(wrap_pyfunction!(face_name, m)?)?;
    m.add_function(wrap_pyfunction!(face_eligible, m)?)?;
    m.add_function(wrap_pyfunction!(face_index, m)?)?;
    m.add_function(wrap_pyfunction!(face_lookup, m)?)?;
    m.add_function(wrap_pyfunction!(face_binding, m)?)?;
    m.add_function(wrap_pyfunction!(face_match_row, m)?)?;
    m.add_function(wrap_pyfunction!(face_bound_match, m)?)?;
    m.add_function(wrap_pyfunction!(face_project, m)?)?;
    m.add_function(wrap_pyfunction!(face_correction, m)?)?;
    m.add_function(wrap_pyfunction!(face_diagnostics, m)?)?;
    m.add_function(wrap_pyfunction!(face_enrollment_target, m)?)
}

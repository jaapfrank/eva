//! Rank shutter bursts without assigning one person's confirmation to another image.
use super::super::biometrics::{
    face_clear_match, face_confirmed, face_cosine, face_plausible, face_quality, face_unit,
};
use super::*;
use pyo3::types::PySet;

#[pyfunction]
fn camera_local_observation<'p>(
    analysis: &Map<'p>,
    split: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>, Option<Obj<'p>>)> {
    let py = analysis.py();
    let raw = get(analysis, "faces")?;
    let faces = if raw.is_truthy()? {
        py.import("builtins")?.call_method1("list", (raw,))?
    } else {
        PyList::empty(py).into_any()
    };
    let embedding = if faces.len()? == 1 {
        faces.get_item(0)?.call_method1("get", ("_embedding",))?
    } else {
        py.None().into_bound(py)
    };
    let unknown = split.call1((&faces,))?;
    for k in ["models_ready", "profiles_ready"] {
        if !analysis.call_method1("get", (k, true))?.is(PyBool::new(py, true)) {
            let safe = PyList::empty(py);
            for _ in 0..faces.len()? {
                safe.append(kw!(py, status = "unknown"))?
            }
            return Ok((safe.into_any(), PyList::empty(py).into_any(), None));
        }
    }
    let vector = if embedding.is_instance_of::<PyTuple>() || embedding.is_instance_of::<PyList>() {
        if unknown.is_truthy()? {
            Some(unknown.get_item(0)?.get_item(0)?)
        } else {
            face_unit(&embedding)?.map(Bound::into_any)
        }
    } else {
        None
    };
    let faces = if !embedding.is_none() && vector.is_none() { PyList::empty(py).into_any() } else { faces };
    Ok((faces, unknown, vector))
}

struct Candidate<'p> {
    frame: Obj<'p>,
    faces: Obj<'p>,
    weight: f64,
    vector: Option<Box<[f64; 512]>>,
}

type Selected<'p> = (Option<Obj<'p>>, Option<Obj<'p>>);
#[pyfunction]
fn camera_choose<'p>(frames: &Obj<'p>, vectors: &Map<'p>, burst: bool, same: f64) -> PyResult<Selected<'p>> {
    let py = frames.py();
    let mut ranked = vec![];
    let mut multiple = false;
    for frame in frames.try_iter()? {
        let frame = frame?;
        let faces = frame.getattr("faces")?;
        multiple |= faces.len()? > 1;
        let weight = if faces.len()? == 1 { face_quality(&faces.get_item(0)?) } else { 0. };
        ranked.push(Candidate { frame, faces, weight, vector: None });
    }
    ranked.sort_by(|a, b| b.weight.total_cmp(&a.weight));
    let Some(best) = ranked.first() else { return Ok((None, None)) };
    let fallback = best.frame.clone();
    let ambiguous = || -> PyResult<Selected<'p>> {
        let scrubbed = py.import("dataclasses")?.call_method(
            "replace",
            (&fallback,),
            Some(&kw!(py, unknown = PyList::empty(py))),
        )?;
        Ok((Some(scrubbed), None))
    };
    if multiple {
        return ambiguous();
    }
    if ranked.len() == 1 && !burst {
        return Ok((Some(best.frame.clone()), face_confirmed(&best.faces, &PyTuple::empty(py))?));
    }
    ranked.retain(|f| f.weight != 0.);
    if ranked.is_empty() {
        return ambiguous();
    }
    let mut plausible = vec![];
    for (i, candidate) in ranked.iter_mut().enumerate() {
        if let Some(vector) = vectors.get_item(candidate.frame.getattr("data")?)? {
            candidate.vector = Some(Box::new(vector.extract::<[f64; 512]>()?))
        }
        if face_plausible(&candidate.faces.get_item(0)?) {
            plausible.push(i)
        }
    }
    // A crossing bystander invalidates the burst even if both candidates have the same display name.
    let mut pairs = vec![];
    for (i, frame) in ranked.iter().enumerate() {
        let Some(a) = &frame.vector else { continue };
        for (j, other) in ranked.iter().enumerate().skip(i + 1) {
            let Some(b) = &other.vector else { continue };
            let cosine = face_cosine(**a, **b);
            if cosine < same {
                return ambiguous();
            }
            if cosine < 0.995 && plausible.contains(&i) && plausible.contains(&j) {
                pairs.push((i, j))
            }
        }
    }
    let Some(&first) = plausible.first() else { return Ok((Some(fallback), None)) };
    let label = ranked[first].faces.get_item(0)?;
    for &i in &plausible[1..] {
        let face = ranked[i].faces.get_item(0)?;
        for k in ["member_id", "person_label", "role"] {
            if !face.call_method1("get", (k,))?.eq(label.call_method1("get", (k,))?)? {
                return ambiguous();
            }
        }
    }
    for (i, j) in pairs {
        let a = &ranked[i];
        let b = &ranked[j];
        if a.frame.getattr("data")?.eq(b.frame.getattr("data")?)? {
            continue;
        }
        if face_confirmed(&a.faces, &b.faces)?.is_some() {
            let chosen = if face_clear_match(&a.faces.get_item(0)?) { a } else { b };
            return Ok((Some(chosen.frame.clone()), Some(chosen.faces.get_item(0)?)));
        }
    }
    ambiguous()
}

#[pyfunction]
fn camera_shutter<'p>(
    raw: &Obj<'p>,
    snap: &Obj<'p>,
    label: &Obj<'p>,
    seen: &Bound<'p, PySet>,
    camera: &Obj<'p>,
) -> PyResult<Option<(Obj<'p>, Obj<'p>)>> {
    if !raw.is_instance_of::<PyBytes>()
        || !(1..=2097152).contains(&raw.len()?)
        || seen.contains(raw)?
        || (snap.hasattr("data")? && !snap.getattr("data")?.eq(raw)?)
        || !label.is_instance_of::<PyString>()
    {
        return Ok(None);
    }
    let source = opt(snap, "entity_id")?;
    if !camera.is_none() && (!camera.get_item(0)?.eq(&source)? || !camera.get_item(1)?.eq(label)?) {
        return Ok(None);
    }
    seen.add(raw)?;
    Ok(Some((source, label.clone())))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(camera_local_observation, m)?)?;
    m.add_function(wrap_pyfunction!(camera_choose, m)?)?;
    m.add_function(wrap_pyfunction!(camera_shutter, m)?)
}

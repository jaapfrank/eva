//! Stateless speaker features and candidate scoring. The host retains the
//! active household boundary, locks, consent checks and atomic publication.
use super::audio::wyoming::Object;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

#[path = "../../eva-native-rs/src/enroll.rs"]
mod enroll;
#[path = "../../eva-native-rs/src/neural.rs"]
mod neural;
#[path = "../../eva-native-rs/src/speaker.rs"]
mod speaker;
#[path = "../../eva-native-rs/src/voiceprint.rs"]
mod voiceprint;

fn valid_clip(pcm: &[u8]) -> bool {
    (6400..=320000).contains(&pcm.len()) && pcm.len() % 2 == 0
}

#[pyfunction(name = "voiceprint")]
fn features(py: Python<'_>, pcm: &[u8]) -> PyResult<Vec<f64>> {
    if !valid_clip(pcm) {
        return Err(PyValueError::new_err("invalid PCM frame size"));
    }
    py.detach(|| voiceprint::extract(pcm))
        .map(Vec::from)
        .ok_or_else(|| {
            PyValueError::new_err("Onvoldoende stemgeluid gedetecteerd in audiofragment")
        })
}

fn household<'a>(snapshot: &'a [u8], ids: &'a [u8]) -> Option<neural::Household<'a>> {
    if !(1..=8 * 1024 * 1024).contains(&snapshot.len()) || !(2..=16384).contains(&ids.len()) {
        return None;
    }
    neural::Household::read(snapshot, ids)
}

#[pyfunction]
fn speaker_spaces(py: Python<'_>, snapshot: &[u8], ids: &[u8]) -> Option<Vec<&'static str>> {
    py.detach(|| {
        let mask = household(snapshot, ids)?.spaces()?;
        Some(
            neural::SPACES
                .iter()
                .enumerate()
                .filter_map(|(i, (name, _))| (mask & (1 << i) != 0).then_some(*name))
                .collect(),
        )
    })
}

#[pyfunction(signature=(snapshot,ids,space,features,pitch,mode,dsp=None,audio=None))]
fn speaker_score(
    py: Python<'_>,
    snapshot: &[u8],
    ids: &[u8],
    space: &str,
    features: Vec<f64>,
    pitch: f64,
    mode: u8,
    dsp: Option<Vec<f64>>,
    audio: Option<&[u8]>,
) -> Option<(i32, f64, f64)> {
    if !neural::SPACES.contains(&(space, features.len()))
        || !matches!(mode, 0 | 1 | 3)
        || (mode == 3 && (dsp.is_none() || space == "dsp64"))
        || dsp.as_ref().is_some_and(|v| v.len() != 64)
        || (pitch != 0. && !(65.0..=380.0).contains(&pitch))
        || audio.is_some_and(|pcm| space != "dsp64" || mode != 1 || !valid_clip(pcm))
        || !features
            .iter()
            .chain(dsp.iter().flatten())
            .all(|x| x.is_finite() && x.abs() <= 1.00000001)
    {
        return None;
    }
    py.detach(|| {
        let state = household(snapshot, ids)?;
        let [index, score, gap] =
            state.compare(space, &features, pitch, mode, dsp.as_deref(), audio)?;
        Some((index as i32, score, gap))
    })
}

#[pyfunction(signature=(vector,previous,examples,count))]
fn enroll_vectors(
    py: Python<'_>,
    vector: Vec<f64>,
    previous: Option<Vec<f64>>,
    examples: Vec<Vec<f64>>,
    count: usize,
) -> PyResult<(Vec<f64>, Vec<f64>, i32)> {
    let dim = vector.len();
    let invalid = || PyValueError::new_err("invalid speaker enrollment");
    if !matches!(dim, 64 | 192 | 256 | 512)
        || !(1..=32).contains(&count)
        || previous.is_none() != examples.is_empty()
        || examples.len() > 10
        || previous.iter().chain(&examples).any(|row| row.len() != dim)
    {
        return Err(invalid());
    }
    py.detach(move || {
        let mut data = vector;
        for row in previous.into_iter().chain(examples) {
            data.extend(row);
        }
        let mut output = vec![0.; dim * 2];
        let index = enroll::update(&data, dim, count, &mut output).ok_or_else(invalid)?;
        let exemplar = output.split_off(dim);
        Ok((output, exemplar, index))
    })
}

use pyo3::types::{PyBool, PyBytes, PyDict, PyFloat, PyInt, PyList, PyTuple};

// Direct embeddings use ECAPA for 192 values. Sherpa labels its own audio
// features explicitly. Both enrollment and matching use the same dimension map.
#[pyfunction(signature=(values, enrolling=false))]
fn speaker_embedding<'p>(
    values: &Bound<'p, PyAny>,
    enrolling: bool,
) -> PyResult<(&'static str, Bound<'p, PyTuple>)> {
    let dim = if values.is_instance_of::<PyList>() || values.is_instance_of::<PyTuple>() {
        values.len()?
    } else {
        0
    };
    let Some(&(space, _)) = neural::SPACES.iter().find(|(_, n)| *n == dim) else {
        return Err(PyValueError::new_err(if enrolling {
            "Stem-embedding moet 64-D (DSP) of 192/256/512-D (Neuraal) zijn"
        } else {
            "Stem-embedding moet 64-D of 192/256/512-D zijn"
        }));
    };
    let mut row = [0.0_f64; 512];
    let row = &mut row[..dim];
    let invalid = || PyValueError::new_err("voiceprint vector contains non-finite value");
    let mut parts = values.try_iter()?;
    for x in row.iter_mut() {
        let v = parts.next().ok_or_else(invalid)??;
        if !(v.is_instance_of::<PyFloat>() || v.is_instance_of::<PyInt>())
            || v.is_instance_of::<PyBool>()
        {
            return Err(invalid());
        }
        *x = v.extract()?;
        if !x.is_finite() {
            return Err(invalid());
        }
    }
    if parts.next().is_some() {
        return Err(invalid());
    }
    enroll::normalize(row)
        .ok_or_else(|| PyValueError::new_err("voiceprint vector norm must be positive"))?;
    Ok((space, PyTuple::new(values.py(), row.iter().copied())?))
}

// Mirror the compensated float summation in Python 3.12. Single ulps at
// the similarity and separation boundaries must not change a decision.
fn dot(left: &[f64], right: &[f64]) -> f64 {
    let (mut sum, mut error) = (0.0_f64, 0.0);
    for (a, b) in left.iter().zip(right) {
        let term = a * b;
        let next = sum + term;
        error += if sum.abs() >= term.abs() {
            (sum - next) + term
        } else {
            (term - next) + sum
        };
        sum = next;
    }
    sum + error
}

fn normalize(value: &Bound<'_, PyAny>, ledger: bool) -> PyResult<[f64; 512]> {
    let bad = || PyValueError::new_err("face vector must contain 512 finite values");
    if !ledger && !(value.is_instance_of::<PyList>() || value.is_instance_of::<PyTuple>())
        || value.len()? != 512
    {
        return Err(bad());
    }
    let mut out = [0.0_f64; 512];
    let mut iter = value.try_iter()?;
    for x in &mut out {
        let part = iter.next().ok_or_else(bad)??;
        *x = if part.is_exact_instance_of::<PyFloat>() || part.is_exact_instance_of::<PyInt>() {
            part.extract()?
        } else if ledger {
            // Old private cluster records also accept float-convertible components.
            value.py().get_type::<PyFloat>().call1((part,))?.extract()?
        } else {
            return Err(bad());
        };
        if !x.is_finite() {
            return Err(bad());
        }
    }
    if iter.next().is_some() {
        return Err(bad());
    }
    normalize_array(out, ledger)
}

pub(super) fn normalize_array(mut out: [f64;512], ledger:bool)->PyResult<[f64;512]>{
    let norm = dot(&out, &out).sqrt();
    if !norm.is_finite() || norm <= if ledger { 1e-9 } else { 0.0 } {
        return Err(PyValueError::new_err("invalid face vector norm"));
    }
    for x in &mut out {
        *x /= norm;
    }
    Ok(out)
}

#[pyfunction]
fn face_vector<'p>(value: &Bound<'p, PyAny>) -> PyResult<Bound<'p, PyTuple>> {
    PyTuple::new(value.py(), normalize(value, false)?)
}

// Keep the full normalized precision without keeping 512 Python floats per profile.
#[pyfunction]
fn face_packed<'p>(value: &Bound<'p, PyAny>) -> PyResult<Bound<'p, PyBytes>> {
    packed_face(value.py(), normalize(value,false)?)
}

pub(super) fn packed_face(py:Python<'_>, v:[f64;512])->PyResult<Bound<'_,PyBytes>>{
    PyBytes::new_with(py,512*8,|out|{
        for (chunk, n) in out.as_chunks_mut::<8>().0.iter_mut().zip(v) {
            *chunk = n.to_le_bytes();
        }
        Ok(())
    })
}

#[pyfunction]
pub(super) fn face_unit<'p>(value: &Bound<'p, PyAny>) -> PyResult<Option<Bound<'p, PyTuple>>> {
    normalize(value, true)
        .ok()
        .map(|v| PyTuple::new(value.py(), v))
        .transpose()
}

#[pyfunction]
pub(super) fn face_cosine(a: [f64; 512], b: [f64; 512]) -> f64 {
    dot(&a, &b)
}

#[pyfunction]
pub(super) fn face_cluster<'p>(
    query: [f64; 512],
    clusters: &Bound<'p, PyList>,
    threshold: f64,
) -> PyResult<Option<Bound<'p, PyDict>>> {
    let (mut best, mut score) = (None, 0.);
    for item in clusters.iter() {
        let cluster = item.cast_into::<PyDict>()?;
        let Some(value) = cluster.get_item("embedding")? else {
            continue;
        };
        let Ok(reference) = normalize(&value, true) else {
            continue;
        };
        let cosine = dot(&query, &reference);
        if cosine >= threshold && cosine > score {
            (best, score) = (Some(cluster), cosine);
        }
    }
    Ok(best)
}

struct Candidate {
    label: String,
    score: f64,
    cosine: f64,
    quality: Option<f64>,
}

// Retain the best two distinct people in arrival order for ties. Never
// return the name of an unknown or rejected person to the caller.
#[pyfunction(signature=(vector,profiles,*,area,require_unique=false))]
pub(super) fn face_candidate(
    vector: &Bound<'_, PyAny>,
    profiles: &Bound<'_, PyAny>,
    area: &Bound<'_, PyAny>,
    require_unique: bool,
) -> PyResult<Option<(String, i64, i64)>> {
    let query = normalize(vector, false)?;
    if !area.is_exact_instance_of::<PyInt>() || area.lt(0)? {
        return Err(PyValueError::new_err("invalid detected face area"));
    }
    if area.lt(700)? {
        return Ok(None);
    }
    let mut best: Option<Candidate> = None;
    let mut second: Option<Candidate> = None;
    // A lower quality sample can be closer than the weighted runner-up.
    // Keep the strongest two distinct unweighted identities for the household gate.
    let mut closest = (String::new(), -2.0_f64);
    let mut alternate = -2.0_f64;
    for profile in profiles.try_iter()? {
        let p = profile?;
        let packed = p.getattr("_packed")?.cast_into::<PyBytes>()?;
        let (parts, tail) = packed.as_bytes().as_chunks::<8>();
        if parts.len() != 512 || !tail.is_empty() {
            return Err(PyValueError::new_err("invalid enrolled face profile"));
        }
        let values: [f64; 512] = std::array::from_fn(|i| f64::from_le_bytes(parts[i]));
        let quality = p.getattr("quality")?.extract::<Option<f64>>()?;
        if quality.is_some_and(|q| !q.is_finite()) {
            return Err(PyValueError::new_err("invalid enrolled face profile"));
        }
        let cosine = dot(&query, &values);
        if !cosine.is_finite() {
            return Err(PyValueError::new_err("invalid enrolled face vector"));
        }
        let cosine = cosine.clamp(-1., 1.);
        let score = cosine * (0.85 + 0.3 * quality.unwrap_or(0.45).clamp(0.25, 1.));
        let next = Candidate {
            label: p.getattr("person_label")?.extract()?,
            score,
            cosine,
            quality,
        };
        if require_unique {
            if closest.0 == next.label {
                closest.1 = closest.1.max(cosine);
            } else if cosine > closest.1 {
                alternate = closest.1;
                closest = (next.label.clone(), cosine);
            } else {
                alternate = alternate.max(cosine);
            }
        }
        let same = best.as_ref().is_some_and(|b| b.label == next.label);
        if best.as_ref().is_none_or(|b| score > b.score) {
            if !same {
                second = best.take();
            }
            best = Some(next);
        } else if !same && second.as_ref().is_none_or(|s| score > s.score) {
            second = Some(next);
        }
    }
    let Some(b) = best else { return Ok(None) };
    let margin = second.map_or(1.0, |s| b.cosine - s.cosine);
    let threshold = match b.quality {
        None => 0.38,
        Some(q) if q >= 0.5 => 0.30,
        _ => 0.33,
    };
    if b.cosine < threshold || (b.cosine < 0.45 && margin < 0.065) {
        return Ok(None);
    }
    let ppm = |x: f64| (x * 1_000_000.).round_ties_even() as i64;
    let mut separation = ppm(margin);
    if require_unique {
        let other = if closest.0 == b.label {
            alternate
        } else {
            closest.1
        };
        separation = separation.min(ppm(b.cosine) - ppm(other));
        if separation < 65_000 {
            return Ok(None);
        }
    }
    Ok(Some((b.label, ppm(b.cosine), separation)))
}

fn integer(v: &Bound<'_, PyAny>, lo: i64, hi: i64) -> Option<i64> {
    let n = v.cast_exact::<PyInt>().ok()?.extract::<i64>().ok()?;
    (lo..=hi).contains(&n).then_some(n)
}

fn measured(face: &Bound<'_, PyDict>, correction: bool) -> Option<f64> {
    let bbox = face.get_item("bbox").ok()??;
    if !(bbox.is_instance_of::<PyList>() || bbox.is_instance_of::<PyTuple>())
        || bbox.len().ok()? != 4
    {
        return None;
    }
    let coord = |i: usize| integer(&bbox.get_item(i).ok()?, 0, 100_000);
    let (w, h) = (coord(2)? - coord(0)?, coord(3)? - coord(1)?);
    if w.min(h) <= 0 || w * h < 1400 || (!correction && w.max(h) > 2 * w.min(h)) {
        return None;
    }
    let score = |key: &str, min: f64| {
        let value = face.get_item(key).ok()??;
        if !(value.is_exact_instance_of::<PyFloat>() || value.is_exact_instance_of::<PyInt>()) {
            return None;
        }
        let n = value.extract::<f64>().ok()?;
        (min..=1.0).contains(&n).then_some(n)
    };
    let (det, sharp, front) = (
        score("det_score", 0.60)?,
        score("sharpness", 0.42)?,
        score("frontal_pose", 0.45)?,
    );
    if correction {
        let area = face.get_item("oppervlak").ok()??;
        if !area.is_exact_instance_of::<PyInt>() || area.lt(1400).ok()? {
            return None;
        }
        let v = face.get_item("embedding").ok()??;
        return (v.is_instance_of::<PyTuple>() || v.is_instance_of::<PyList>())
            .then_some(0.45 * det + 0.30 * sharp + 0.25 * front);
    }
    let detail = (((w * h) as f64).sqrt() / 112.).min(1.).sqrt();
    Some((0.35 * det + 0.35 * sharp + 0.30 * front) * detail)
}

#[pyfunction]
pub(super) fn face_correction_quality(face: &Bound<'_, PyDict>) -> Option<f64> {
    measured(face, true)
}

#[pyfunction]
pub(super) fn face_quality(face: &Bound<'_, PyAny>) -> f64 {
    face.cast::<PyDict>()
        .ok()
        .and_then(|d| measured(d, false))
        .unwrap_or_default()
}

fn text(face: &Bound<'_, PyDict>, key: &str) -> Option<String> {
    let value = face.get_item(key).ok()??.extract::<String>().ok()?;
    (!value.trim_matches(super::space).is_empty()).then_some(value)
}

// 0 = insufficient, 1 = plausible, 2 = clear, 3 = clear even for a
// visitor seen only once. This is observation evidence, not authentication.
fn evidence(face: &Bound<'_, PyAny>) -> Option<u8> {
    let d = face.cast::<PyDict>().ok()?;
    if text(d, "status")? != "known_candidate" {
        return None;
    }
    text(d, "person_label")?;
    let score = integer(&d.get_item("similarity_ppm").ok()??, 340_000, 1_000_000)?;
    let margin = integer(&d.get_item("margin_ppm").ok()??, 65_000, 2_000_000)?;
    measured(d, false)?;
    Some(if score < 460_000 || margin < 90_000 {
        1
    } else if score < 600_000 {
        2
    } else {
        3
    })
}
#[pyfunction]
pub(super) fn face_plausible(face: &Bound<'_, PyAny>) -> bool {
    evidence(face).is_some()
}
#[pyfunction]
pub(super) fn face_clear_match(face: &Bound<'_, PyAny>) -> bool {
    evidence(face).unwrap_or_default() >= 2
}

#[pyfunction]
pub(super) fn face_confirmed<'p>(
    faces: &Bound<'p, PyAny>,
    previous: &Bound<'p, PyAny>,
) -> PyResult<Option<Bound<'p, PyAny>>> {
    if faces.len()? != 1 {
        return Ok(None);
    }
    let current = faces.get_item(0)?;
    let Some(level) = evidence(&current) else {
        return Ok(None);
    };
    let d = current.cast::<PyDict>()?;
    if text(d, "member_id").is_none() {
        return Ok(None);
    }
    let visitor = match text(d, "role").as_deref() {
        Some("gezin" | "gezinshoofd") => false,
        Some("familie_extern" | "bekende") => true,
        _ => return Ok(None),
    };
    let allow = if previous.is_truthy()? {
        if previous.len()? != 1 {
            return Ok(None);
        }
        let prior = previous.get_item(0)?;
        let Some(other) = evidence(&prior) else {
            return Ok(None);
        };
        for key in ["member_id", "person_label", "role"] {
            let Some(value) = prior.cast::<PyDict>()?.get_item(key)? else {
                return Ok(None);
            };
            if !current.get_item(key)?.eq(value)? {
                return Ok(None);
            }
        }
        if visitor {
            level.min(other) >= 2
        } else {
            level.max(other) >= 2
        }
    } else {
        level >= if visitor { 3 } else { 2 }
    };
    Ok(allow.then_some(current))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("FACE_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(face_vector, m)?)?;
    m.add_function(wrap_pyfunction!(face_unit, m)?)?;
    m.add_function(wrap_pyfunction!(face_packed, m)?)?;
    m.add_function(wrap_pyfunction!(face_cosine, m)?)?;
    m.add_function(wrap_pyfunction!(face_cluster, m)?)?;
    m.add_function(wrap_pyfunction!(face_correction_quality, m)?)?;
    m.add_function(wrap_pyfunction!(face_candidate, m)?)?;
    m.add_function(wrap_pyfunction!(face_quality, m)?)?;
    m.add_function(wrap_pyfunction!(face_plausible, m)?)?;
    m.add_function(wrap_pyfunction!(face_clear_match, m)?)?;
    m.add_function(wrap_pyfunction!(face_confirmed, m)?)?;
    m.add("BIOMETRICS_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(features, m)?)?;
    m.add_function(wrap_pyfunction!(speaker_embedding, m)?)?;
    m.add_function(wrap_pyfunction!(speaker_spaces, m)?)?;
    m.add_function(wrap_pyfunction!(speaker_score, m)?)?;
    m.add_function(wrap_pyfunction!(enroll_vectors, m)?)
}

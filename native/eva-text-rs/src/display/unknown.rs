//! Open unknown-face clusters, cooldowns and short camera place names.
use super::super::biometrics::{face_cluster, face_unit};
use super::*;
use pyo3::types::PyFloat;
use regex::Regex;
use std::sync::LazyLock;
fn number(row: &Map, k: &str) -> PyResult<f64> {
    let x = get(row, k)?;
    if !x.is_truthy()? {
        return Ok(0.);
    }
    if let Ok(n) = x.extract::<f64>() {
        return Ok(n);
    }
    x.py().import("builtins")?.call_method1("float", (x,))?.extract()
}
fn rounded(py: Python, x: f64, n: i32) -> PyResult<f64> {
    PyFloat::new(py, x).call_method1("__round__", (n,))?.extract()
}
fn area(face: &Map) -> PyResult<i64> {
    let bounds = get(face, "bbox")?;
    if !(bounds.is_instance_of::<PyList>() || bounds.is_instance_of::<PyTuple>()) || bounds.len()? != 4 {
        return Ok(0);
    }
    let int = face.py().import("builtins")?.getattr("int")?;
    let x = |i: usize| int.call1((bounds.get_item(i)?,))?.extract::<i64>();
    Ok(x(2)?.saturating_sub(x(0)?).max(0).saturating_mul(x(3)?.saturating_sub(x(1)?).max(0)))
}
#[pyfunction]
fn display_unknown<'p>(
    faces: &Obj<'p>,
    min_area: i64,
    minimum: f64,
    sharp: f64,
    pose: f64,
) -> PyResult<Bound<'p, PyList>> {
    let py = faces.py();
    let result = PyList::empty(py);
    let mut candidates = vec![];
    // Remove every private vector before quality checks, including on malformed measurements.
    for face in faces.try_iter()? {
        let d = face?.cast_into::<PyDict>()?;
        let raw = d.call_method1("pop", ("_embedding", py.None()))?;
        if !raw.is_none() && get(&d, "status")?.eq("unknown")? {
            candidates.push((d, raw))
        }
    }
    for (d, v) in candidates {
        if area(&d).unwrap_or_default() < min_area
            || number(&d, "det_score")? < minimum
            || number(&d, "sharpness")? < sharp
            || number(&d, "frontal_pose")? < pose
        {
            continue;
        }
        if let Some(unit) = face_unit(&v)? {
            result.append((unit, d))?
        }
    }
    Ok(result)
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn display_clusters<'p>(
    doc: &Map<'p>,
    candidates: &Obj<'p>,
    snapshot: &str,
    label: &str,
    now: f64,
    limits: (usize, f64, f64, f64, usize, f64, usize),
    token: &Obj<'p>,
) -> PyResult<(Map<'p>, Vec<Map<'p>>)> {
    let py = doc.py();
    let (cap, ttl, threshold, cooldown, daily, interval, per_cluster) = limits;
    let clusters = PyList::empty(py);
    for c in rows(doc, "clusters")? {
        if number(&c, "last_seen_s").is_ok_and(|s| now - s <= ttl) {
            clusters.append(c)?
        }
    }
    let mut history = vec![];
    let log = get(doc, "ask_log")?;
    if log.is_truthy()? {
        for v in log.try_iter()? {
            if let Ok(t) = v?.extract::<f64>() {
                if now - t <= 86400. {
                    history.push(t)
                }
            }
        }
    }
    let mut pending = vec![];
    for candidate in candidates.try_iter()? {
        let candidate = candidate?;
        let vector = candidate.get_item(0)?.extract::<[f64; 512]>()?;
        let face = candidate.get_item(1)?.cast_into::<PyDict>()?;
        let q = rounded(
            py,
            0.45 * number(&face, "det_score")?
                + 0.30 * number(&face, "sharpness")?
                + 0.25 * number(&face, "frontal_pose")?,
            3,
        )?;
        let cluster = if let Some(row) = face_cluster(vector, &clusters, threshold)? {
            row
        } else {
            let fresh = kw!(
                py,
                cluster_id = format!("unk_{}", token.call1((5,))?),
                first_seen_s = now,
                asked_at_s = PyList::empty(py)
            );
            clusters.append(&fresh)?;
            fresh
        };
        let sightings = (number(&cluster, "sightings")? as i64).saturating_add(1);
        cluster.set_item("sightings", sightings)?;
        cluster.set_item("last_seen_s", now)?;
        if !cluster.contains("embedding")? || q > number(&cluster, "quality")? {
            let embedding =
                vector.iter().map(|n| (n * 10000.).round_ties_even() / 10000.).collect::<Vec<_>>();
            cluster.set_item("embedding", embedding)?;
            cluster.set_item("quality", q)?;
            cluster.set_item("snapshot_id", snapshot)?;
            cluster.set_item("camera_label", label)?;
        }
        let mut asked = get(&cluster, "asked_at_s")?.extract::<Vec<f64>>().unwrap_or_default();
        if asked.len() < per_cluster
            && asked.last().is_none_or(|t| now - t >= interval)
            && history.len() < daily
            && history.iter().all(|t| now - t >= cooldown)
        {
            asked.push(now);
            history.push(now);
            cluster.set_item("asked_at_s", asked)?;
            pending.push(kw!(
                py,
                cluster_id = cluster.as_any().get_item("cluster_id")?,
                snapshot_id = snapshot,
                camera_label = label,
                sightings = sightings
            ));
        }
    }
    let mut ordered = vec![];
    for row in clusters.iter() {
        ordered.push((number(row.cast::<PyDict>()?, "last_seen_s")?, row))
    }
    ordered.sort_by(|a, b| a.0.total_cmp(&b.0));
    let skip = ordered.len().saturating_sub(cap);
    let kept = ordered.into_iter().skip(skip).map(|(_, v)| v).collect::<Vec<_>>();
    Ok((kw!(py, contract = "EvaUnknownFaces/v1", clusters = kept, ask_log = history), pending))
}

macro_rules! pattern {
    ($s:literal) => {{
        static R: LazyLock<Regex> = LazyLock::new(|| Regex::new($s).expect("camera place"));
        &*R
    }};
}
#[pyfunction]
fn camera_clean_label(raw: &str) -> String {
    let label = raw.trim();
    let simple =
        pattern!(r"(?i)\s+(?:high|medium|low)\s+resolution\s+channel(?:\s+\d+)?$").replace(label, "");
    if label.is_empty() {
        "de camera".into()
    } else if simple.trim().is_empty() {
        label.into()
    } else {
        simple.trim().to_owned()
    }
}
#[pyfunction]
fn camera_place(raw: &str) -> String {
    let label = raw.trim();
    let prefix = pattern!(r"(?i)^(?:binary_sensor|camera)\.");
    let x = prefix.replace(label, "").replace('_', " ");
    let x =
        pattern!(r"(?i)\b(?:person detected|persoon gedetecteerd|person|persoon)(?: \d+)?$").replace(&x, "");
    let x = camera_clean_label(&x);
    let x = pattern!(r"(?i)\s+(?:high|medium|low)(?: \d+)?$").replace(&x, "");
    let x = pattern!(
        r"(?i)\b(?:unifi|protect|g\d+|pro|poe|bullet|turret|dome|flex|instant|ultra|camera|cam|ai)\b"
    )
    .replace_all(&x, "");
    let compact = x.split_whitespace().collect::<Vec<_>>().join(" ");
    let place = compact.trim_matches([' ', '-']);
    let lower = place.to_lowercase();
    let zone = lower.strip_prefix("de ").or_else(|| lower.strip_prefix("het ")).unwrap_or(&lower);
    let zone = zone.strip_suffix("camera").unwrap_or(zone).trim();
    match zone {
        "tuin" | "yard" | "garden" => " in de tuin".into(),
        "achtertuin" | "voortuin" => format!(" in de {zone}"),
        "oprit" | "driveway" => " op de oprit".into(),
        "schuur" | "garage" | "achterdeur" | "voordeur" | "carport" => format!(" bij de {zone}"),
        "terras" => " op het terras".into(),
        "poort" => " bij de poort".into(),
        "deurbel" | "doorbell" => " bij de deur".into(),
        "" | "de" | "unknown" | "onbekend" => String::new(),
        _ if prefix.is_match(label) || !pattern!(r"^\p{L}[\w ’'-]{1,39}$").is_match(place) => String::new(),
        _ if pattern!(r"(?i)^(?:bij|in|op|aan|naast|onder) ").is_match(place) => {
            let mut chars = place.chars();
            format!(" {}{}", chars.next().unwrap_or_default().to_lowercase(), chars.as_str())
        }
        _ => format!(" bij {place}"),
    }
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(display_unknown, m)?)?;
    m.add_function(wrap_pyfunction!(display_clusters, m)?)?;
    m.add_function(wrap_pyfunction!(camera_clean_label, m)?)?;
    m.add_function(wrap_pyfunction!(camera_place, m)?)
}

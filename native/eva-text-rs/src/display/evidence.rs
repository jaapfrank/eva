//! Validate the shared evidence envelope before copying it into the event stream.
use super::*;

fn fields(row: &Map, keys: &[&str], exact: bool) -> PyResult<bool> {
    if exact && row.len() != keys.len() {
        return Ok(false);
    }
    for (key, _) in row.iter() {
        if !key.extract::<&str>().is_ok_and(|s| keys.contains(&s)) {
            return Ok(false);
        }
    }
    Ok(true)
}
fn timestamp(v: &Obj) -> PyResult<()> {
    let msg = "camera observation timestamp is invalid";
    if !v.is_instance_of::<PyString>()
        || v.len()? > 60
        || v.py()
            .import("datetime")?
            .getattr("datetime")?
            .call_method1("fromisoformat", (v,))?
            .getattr("tzinfo")?
            .is_none()
    {
        return Err(val(msg));
    }
    Ok(())
}
pub(super) fn digest(v: &str) -> bool {
    v.len() == 64 && v.bytes().all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f'))
}
fn valid_string(row: &Map, k: &str, n: usize, trim: bool) -> PyResult<bool> {
    let x = get(row, k)?;
    Ok(x.is_instance_of::<PyString>()
        && (1..=n).contains(&x.len()?)
        && (!trim || !x.extract::<&str>()?.trim().is_empty()))
}
fn score(v: &Obj, low: i64, high: i64) -> bool {
    v.is_exact_instance_of::<PyInt>() && v.extract::<i64>().is_ok_and(|n| (low..=high).contains(&n))
}
const CONTRACT: &str = "EvaLocalFaceObservation/v1";
const SIMILARITY: &str = "face_similarity_candidate_not_authentication";

fn valid_region(region: &Obj, strict: bool) -> PyResult<bool> {
    let Ok(r) = region.cast::<PyList>() else { return Ok(false) };
    Ok(r.len() == 4
        && r.iter().all(|v| score(&v, 0, 100000))
        && (!strict || (r.get_item(2)?.gt(r.get_item(0)?)? && r.get_item(3)?.gt(r.get_item(1)?)?)))
}

fn recognition(raw: &Obj, image: &Obj, revision: Option<&Obj>) -> PyResult<()> {
    let strict = revision.is_some();
    let invalid = || {
        val(if strict {
            "face observation provenance differs from the configured source"
        } else {
            "camera recognition is invalid"
        })
    };
    let r = raw.cast::<PyDict>().map_err(|_| invalid())?;
    let faces = get(r, "faces")?.cast_into::<PyList>().map_err(|_| invalid())?;
    if !fields(
        r,
        &[
            "contract",
            "image_sha256",
            "analyzed_at",
            "backend",
            "backend_revision",
            "profile_revision",
            "evidence_kind",
            "faces",
        ],
        true,
    )? || !get(r, "contract")?.eq(CONTRACT)?
        || !get(r, "image_sha256")?.eq(image)?
        || !get(r, "backend")?.eq("arcface")?
        || !get(r, "evidence_kind")?.eq(SIMILARITY)?
        || match revision {
            Some(rev) => !get(r, "backend_revision")?.eq(rev)?,
            None => !valid_string(r, "backend_revision", 200, false)?,
        }
        || !get(r, "profile_revision")?.is_instance_of::<PyString>()
        || !digest(&text(r, "profile_revision", "")?)
        || faces.len() > 8
    {
        return Err(invalid());
    }
    timestamp(&get(r, "analyzed_at")?).map_err(|e| {
        if strict {
            val("invalid face observation time")
        } else {
            e
        }
    })?;
    let bad = || val("camera face evidence is invalid");
    for face in faces.iter() {
        let d = face.cast::<PyDict>().map_err(|_| bad())?;
        let region = get(d, "region")?.cast_into::<PyList>().map_err(|_| bad())?;
        let status = text(d, "status", "")?;
        if !fields(d, &["region", "status", "person_label", "similarity_ppm", "margin_ppm"], false)?
            || !matches!(status.as_str(), "known_candidate" | "unknown")
            || !valid_region(&region, strict)?
        {
            return Err(bad());
        }
        if status == "known_candidate" {
            if strict {
                if d.len() != 5 {
                    return Err(val("invalid face candidate fields"));
                }
                super::profiles::valid_label(&get(d, "person_label")?)?;
            }
            if !valid_string(d, "person_label", 120, true)? {
                return Err(val("camera identity label is invalid"));
            }
        } else if strict && d.len() != 2 {
            return Err(val("unknown face must not disclose a rejected candidate"));
        } else if d.contains("person_label")? {
            return Err(val("unrecognized face cannot carry a candidate label"));
        }
        for k in ["similarity_ppm", "margin_ppm"] {
            if let Some(n) = d.get_item(k)? {
                let limit = if strict && k == "similarity_ppm" { 1000000 } else { 2000000 };
                if !score(&n, -limit, limit) {
                    return Err(val("camera identity score is invalid"));
                }
            }
        }
    }
    Ok(())
}

#[pyfunction]
fn camera_evidence<'p>(value: &Obj<'p>, canonical: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = value.py();
    let invalid = || val("camera observation envelope is invalid");
    let d = value.cast::<PyDict>().map_err(|_| invalid())?;
    let id = text(d, "camera_entity_id", "")?;
    let yes = PyBool::new(py, true);
    if !fields(
        d,
        &[
            "contract",
            "status",
            "camera_entity_id",
            "device_id",
            "discovery_revision",
            "alternate_camera_count",
            "captured_at",
            "retrieved_at",
            "image_sha256",
            "interpretation_not_verified_fact",
            "identity_is_not_authentication",
            "scene",
            "recognition",
            "snapshot_error",
            "vision_error",
            "recognition_error",
            "integration",
            "area_id",
        ],
        false,
    )? || !get(d, "contract")?.eq("EvaCameraObservation/v1")?
        || !matches!(
            text(d, "status", "")?.as_str(),
            "unavailable" | "stale_trigger" | "observed" | "analysis_unavailable"
        )
        || !get(d, "interpretation_not_verified_fact")?.is(yes)
        || !get(d, "identity_is_not_authentication")?.is(yes)
        || !get(d, "captured_at")?.is_none()
        || !id.strip_prefix("camera.").is_some_and(|s| {
            (1..=200).contains(&s.len())
                && s.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_')
        })
        || !valid_string(d, "device_id", 200, false)?
        || !score(&get(d, "alternate_camera_count")?, 0, 1000)
    {
        return Err(invalid());
    }
    for key in ["discovery_revision", "image_sha256"] {
        if (key == "discovery_revision" || d.contains(key)?) && !digest(&text(d, key, "")?) {
            return Err(val("camera observation provenance is invalid"));
        }
    }
    if let Some(t) = d.get_item("retrieved_at")? {
        timestamp(&t)?
    }
    for k in ["integration", "area_id"] {
        if d.contains(k)? && (!valid_string(d, k, 200, false)? || text(d, k, "")?.chars().any(|c| c < ' ')) {
            return Err(val("camera source registry metadata is invalid"));
        }
    }
    for k in ["snapshot_error", "vision_error", "recognition_error"] {
        if d.contains(k)?
            && (!valid_string(d, k, 80, false)?
                || !text(d, k, "")?.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'_'))
        {
            return Err(val("camera observation failure metadata is invalid"));
        }
    }
    if let Some(scene) = d.get_item("scene")? {
        let bad = || val("camera scene is invalid");
        let s = scene.cast::<PyDict>().map_err(|_| bad())?;
        if !fields(s, &["description", "model", "model_revision", "analyzed_at"], true)? {
            return Err(bad());
        }
        for (k, n) in [("description", 1500), ("model", 200), ("model_revision", 200)] {
            if !valid_string(s, k, n, true)? {
                return Err(val("camera scene text is invalid"));
            }
        }
        timestamp(&get(s, "analyzed_at")?)?;
    }
    if let Some(data) = d.get_item("recognition")? {
        recognition(&data, &get(d, "image_sha256")?, None)?
    }
    if canonical.call1((d,))?.len()? > 4500 {
        return Err(val("camera observation exceeds shared evidence bound"));
    }
    py.import("copy")?.call_method1("deepcopy", (d,))
}
#[pyfunction]
fn local_face_validate(payload: &Obj, image: &Obj, revision: &Obj) -> PyResult<()> {
    recognition(payload, image, Some(revision))
}

#[pyfunction]
fn local_face_observe<'p>(
    image: &Obj<'p>,
    result: &Obj<'p>,
    profiles: &Obj,
    revision: &Obj,
    backend: &Obj,
    now: &str,
) -> PyResult<Map<'p>> {
    let py = image.py();
    let invalid = || val("local face detections exceed the supported bound");
    let detections = get(result.cast::<PyDict>().map_err(|_| invalid())?, "gezichten")?
        .cast_into::<PyList>()
        .map_err(|_| invalid())?;
    if detections.len() > 8 {
        return Err(invalid());
    }
    let faces = PyList::empty(py);
    for detection in detections.iter() {
        let d = detection.cast::<PyDict>().map_err(|_| val("invalid local face detection"))?;
        let bbox = get(d, "bbox")?;
        if !valid_region(&bbox, true)? {
            return Err(val("invalid detected face region"));
        }
        let row =
            super::profiles::face_match_row(&get(d, "embedding")?, profiles, &get(d, "oppervlak")?, false)?;
        row.set_item("region", bbox)?;
        faces.append(row)?
    }
    let payload = kw!(
        py,
        contract = CONTRACT,
        image_sha256 = image,
        analyzed_at = now,
        backend = "arcface",
        backend_revision = backend,
        profile_revision = revision,
        evidence_kind = SIMILARITY,
        faces = faces
    );
    local_face_validate(&payload, image, backend)?;
    Ok(payload)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(local_face_validate, m)?)?;
    m.add_function(wrap_pyfunction!(local_face_observe, m)?)?;
    m.add_function(wrap_pyfunction!(camera_evidence, m)?)
}

//! Use the original local frame for face analysis and a bounded copy for scene descriptions.
use super::*;
use regex::Regex;
use std::{collections::HashSet, sync::LazyLock};
mod request;

fn images(py: Python<'_>) -> PyResult<Obj<'_>> {
    Ok(py.import("eva.operations.protect_highres_capture")?.into_any())
}
fn store(py: Python<'_>) -> PyResult<Obj<'_>> {
    py.import("eva.operations.local_face_enrollment")?.call_method0("LocalFaceEnrollmentStore")
}
fn dimensions(bytes: &Obj) -> PyResult<(i64, i64)> {
    images(bytes.py())?.call_method1("image_dimensions", (bytes,))?.extract()
}
fn jpeg(bytes: &Obj, fallback: &str) -> PyResult<String> {
    Ok(if bytes.extract::<&[u8]>()?.starts_with(&[255, 216, 255]) || fallback.is_empty() {
        "image/jpeg"
    } else {
        fallback
    }
    .into())
}
fn inspect<'p>(
    vision: &Obj<'p>,
    data: &Obj<'p>,
    original: &Obj<'p>,
    mime: &str,
    focus: &str,
) -> PyResult<Obj<'p>> {
    let mut image = if data.len()? > 1100000 {
        images(data.py())?.call_method(
            "fit_jpeg_within_limit",
            (data,),
            Some(&kw!(data.py(), max_bytes = 1100000)),
        )?
    } else {
        data.clone()
    };
    if image.len()? > 1250000 && (64..=1250000).contains(&original.len()?) {
        image = original.clone()
    }
    let kwargs = kw!(data.py(), media_type = jpeg(&image, mime)?, focus_hint = focus);
    vision.call_method("analyze_frame", (image,), Some(&kwargs))
}
#[pyfunction]
fn camera_upgrade<'p>(
    snap: &Obj<'p>,
    area: &str,
    hint: &str,
    now: &Obj<'p>,
) -> PyResult<(Obj<'p>, String, bool)> {
    let fallback = || Ok((snap.clone(), area.into(), false));
    let py = snap.py();
    let id = attr(snap, "entity_id")?;
    let label = format!("{id} {area}");
    let target = if label.trim().is_empty() { hint } else { label.trim() };
    if any(&target.to_lowercase(), &["package", "pakket"]) {
        return fallback();
    }
    let (w, h) = dimensions(&snap.getattr("data")?)?;
    if w >= 1280 && h >= 720 {
        return fallback();
    }
    let args = kw!(py, camera_hint = if area.is_empty() { hint } else { area }, camera_entity_id = &id);
    let Ok(result) = images(py)?.call_method("capture_protect_highres_frame", (), Some(&args)) else {
        return fallback();
    };
    if result.is_none() {
        return fallback();
    }
    let bytes = result.get_item(0)?;
    let (width, height) = dimensions(&bytes)?;
    if width <= w && height <= h {
        return fallback();
    }
    let mime = jpeg(&bytes, result.get_item(1)?.extract::<&str>().unwrap_or_default())?;
    let name = result.get_item(2)?;
    let id = if id.is_empty() { "camera.protect_highres" } else { &id };
    let snap_type = py.import("eva.adapters.connectors.home_assistant_camera")?.getattr("CameraSnapshot")?;
    match snap_type.call1((id, mime, bytes, now)) {
        Ok(upgraded) => Ok((upgraded, if name.is_truthy()? { name.extract()? } else { area.into() }, true)),
        Err(_) => fallback(),
    }
}
fn local_faces<'p>(bytes: &Obj<'p>) -> PyResult<(usize, Option<Map<'p>>)> {
    let py = bytes.py();
    let result = store(py)?.call_method1("analyze_image_bytes", (bytes,))?.cast_into::<PyDict>()?;
    let faces = get(&result, "faces")?;
    if !faces.is_truthy()? {
        return Ok((0, None));
    }
    let n = faces.len()?;
    for k in ["models_ready", "profiles_ready"] {
        if let Some(v) = result.get_item(k)? {
            if !v.is(PyBool::new(py, true)) {
                return Ok((n, None));
            }
        }
    }
    let matched = py.import("eva.operations.camera_identity")?.call_method1("confirmed", (faces,))?;
    if matched.is_none() {
        return Ok((n, None));
    }
    let ppm = matched.get_item("similarity_ppm")?.extract::<i64>()?;
    Ok((
        n,
        Some(kw!(
            py,
            person = matched.get_item("person_label")?,
            similarity_pct = (ppm as f64 / 10000.).round_ties_even() as i64,
            similarity_ppm = ppm
        )),
    ))
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn camera_observe<'p>(
    snap: &Obj<'p>,
    original: &Obj<'p>,
    label: &str,
    upgraded: bool,
    vision: &Obj<'p>,
    buf: &Obj<'p>,
    now: &Obj<'p>,
    prompt: Option<&str>,
) -> PyResult<Map<'p>> {
    let py = snap.py();
    let data = snap.getattr("data")?;
    let (w, h) = dimensions(&data)?;
    let (faces, matched) = local_faces(&data).unwrap_or_default();
    let mut focus="Beschrijf alleen omgeving, houding, kleding en activiteit; doe geen uitspraak over profielmatches of identiteit (lokale gezichtsherkenning doet dat).".to_owned();
    if let Some(q) = prompt.filter(|q| !q.is_empty()) {
        focus.push_str(" Focus: ");
        focus.push_str(&clip(q, 110))
    }
    let scene = inspect(vision, &data, &original.getattr("data")?, &attr(snap, "content_type")?, &focus)?;
    let summary = attr(&scene, "summary_nl")?;
    let out = kw!(
        py,
        camera_entity_id = snap.getattr("entity_id")?,
        camera_label = label,
        summary_nl = &summary,
        used_highres_source = upgraded,
        image_width_px = w,
        image_height_px = h,
        faces_detected = faces,
        unknown_faces = if matched.is_some() { 0 } else { faces }
    );
    let description = if let Some(row) = matched {
        let name = text(&row, "person", "")?;
        let pct = get(&row, "similarity_pct")?;
        out.set_item("recognized_people", vec![&name])?;
        out.set_item("face_matches", vec![row])?;
        format!("[Lokaal herkend via gezichtsherkenning: {name} ({pct}%)] {summary}")
    } else {
        summary
    };
    let meta = buf.call_method(
        "record_snapshot",
        (snap,),
        Some(&kw!(
            py,
            area_id = label,
            camera_label = label,
            scene_description = description,
            source_kind = "live_owner_inspect",
            now = now
        )),
    )?;
    out.set_item("captured_at", meta.get_item("captured_at")?)?;
    Ok(out)
}

#[pyfunction]
fn camera_merge(cameras: &Bound<'_, PyList>, hub: &Obj) -> PyResult<()> {
    static SUFFIX: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"(?i)\s+(?:high|low|medium)\s+resolution\s+channel$").expect("resolution suffix")
    });
    let py = cameras.py();
    let mut labels = HashSet::new();
    for cam in cameras.iter() {
        let c = cam.cast::<PyDict>()?;
        for key in ["label", "area_id"] {
            let value = text(c, key, "")?;
            let label = SUFFIX.replace(value.trim(), "").trim().to_lowercase();
            if !label.is_empty() {
                labels.insert(label);
            }
        }
    }
    for service in hub.call_method0("list_services")?.try_iter()? {
        let d = service?.cast_into::<PyDict>()?;
        if !get(&d, "service_kind")?.eq("unifi_protect")? || !truth(&d, "has_credential")? {
            continue;
        }
        let sid = text(&d, "service_id", "")?;
        let summary = hub.call_method1("execute_service", (&sid, "summary", PyDict::new(py)))?;
        for cam in rows(summary.cast::<PyDict>()?, "cameras")? {
            if !truth(&cam, "id")? {
                continue;
            }
            let id = text(&cam, "id", "")?;
            let name = text(&cam, "name", &id)?;
            if labels.contains(&name.trim().to_lowercase()) {
                continue;
            }
            cameras.append(kw!(
                py,
                camera_entity_id = format!("protect:{sid}:{id}"),
                label = &name,
                area_id = &name,
                integration = "unifi_protect"
            ))?;
        }
    }
    Ok(())
}
#[pyfunction]
fn camera_context_note(data: &Map, board: bool) -> PyResult<Option<String>> {
    let mut parts = vec![];
    if !board {
        let entries = get(data, "creations")?;
        if entries.is_truthy()? {
            for raw in entries.try_iter()?.take(6) {
                let Ok(c) = raw?.cast_into::<PyDict>() else { continue };
                if truth(&c, "slug")? {
                    parts.push(format!(
                        "{} (/creaties/{}, {})",
                        get(&c, "titel")?,
                        get(&c, "slug")?,
                        get(&c, "soort")?
                    ))
                }
            }
        }
        return Ok((!parts.is_empty()).then(|| {
            format!(
                "Jouw gepubliceerde creaties in het Atelier (\u{60}maak_en_publiceer_creatie\u{60}): {}",
                parts.join(" ; ")
            )
        }));
    }
    for (key, n, prefix, sep) in
        [("groceries", 10, "Open boodschappen: ", ", "), ("focus_items", 8, "Open focuspunten: ", "; ")]
    {
        let mut lines = vec![];
        for item in rows(data, key)? {
            if truth(&item, "done")? || !truth(&item, "label")? {
                continue;
            }
            let label = text(&item, "label", "")?;
            let detail = text(&item, "detail", "")?;
            let mut line = if key == "focus_items" {
                format!("[{}] {label}", item.call_method1("get", ("for_whom", "Gezin"))?)
            } else {
                label
            };
            if !detail.is_empty() {
                line.push_str(&if key == "focus_items" {
                    format!(" — {detail}")
                } else {
                    format!(" ({detail})")
                })
            }
            lines.push(line);
            if lines.len() == n {
                break;
            }
        }
        if !lines.is_empty() {
            parts.push(format!("{prefix}{}", lines.join(sep)))
        }
    }
    if let Ok(note) = get(data, "pinned_note")?.cast::<PyDict>() {
        let s = text(note, "text", "")?;
        if !s.trim().is_empty() {
            parts.push(format!("Gezinsnotitie: {}", clip(s.trim(), 140)))
        }
    }
    Ok((!parts.is_empty())
        .then(|| format!("Actueel Gezinsbord (\u{60}beheer_gezinsbord\u{60}): {}", parts.join(" | "))))
}

#[pyfunction]
fn camera_recipient(bindings: &Obj, pid: &str, owner: &str, fallback: &str) -> PyResult<Option<String>> {
    if pid.is_empty() {
        return Ok(None);
    }
    let id = if bindings.is_none() {
        if pid != owner {
            return Ok(None);
        }
        fallback.trim().to_owned()
    } else {
        let mut exact = vec![];
        let mut legacy = vec![];
        let alias = if let Some(s) = pid.strip_prefix("household-member:") {
            let name = s.strip_prefix("family-").unwrap_or(s).trim();
            if name.is_empty() {
                None
            } else {
                Some(format!("household:{}:", folded(&PyString::new(bindings.py(), name))?))
            }
        } else {
            None
        };
        for row in bindings.try_iter()? {
            let row = row?;
            let key = row.getattr("principal_id")?;
            if key.eq(pid)? {
                exact.push(row)
            } else if let Some(prefix) = &alias {
                if folded(&key)?.starts_with(prefix) {
                    legacy.push(row)
                }
            }
        }
        let candidates = if exact.is_empty() { legacy } else { exact };
        let [one] = candidates.as_slice() else { return Ok(None) };
        let id = one.getattr("telegram_user_id")?.str()?.extract::<String>()?;
        if !one.getattr("allowed_chat_ids")?.contains(&id)? {
            return Ok(None);
        }
        id
    };
    Ok((!id.is_empty() && id.bytes().all(|b| b.is_ascii_digit())).then_some(id))
}

// A household member may qualify for a photo, never for stage management.
// Keep the role lookup lazy and defer to the configured owner service first
// for every other eligible principal, including on an explicit denial.
#[pyfunction]
fn display_available(runtime: &Obj, turn: &Obj, member: &Obj) -> PyResult<bool> {
    if runtime.is_none() || turn.getattr_opt("project_id")?.is_some_and(|p| !p.is_none()) {
        return Ok(false);
    }
    let audience = turn.getattr("audience")?;
    if !audience.getattr_opt("kind")?.is_some_and(|v| v.eq("private_person").unwrap_or(false)) {
        return Ok(false);
    }
    let id = turn.getattr_opt("conversation_id")?.map(|v| v.str().map(|s| s.to_string()))
        .transpose()?.unwrap_or_default();
    let forbidden = if member.is_none() { "household:" } else { "household:guest:" };
    if id.starts_with(forbidden) || id.contains(":-") {
        return Ok(false);
    }
    if !member.is_none() && member.call1((turn,))?.is_truthy()? {
        return Ok(true);
    }
    if let Some(service) = runtime.getattr_opt("_delegated_work_owner_service")?.filter(|v| !v.is_none()) {
        return service.call_method1("available_for", (turn,))?.is_truthy();
    }
    let Some(owner) = runtime.getattr_opt("_dashboard_owner_principal_id")? else { return Ok(false) };
    let Some(principal) = turn.getattr_opt("principal_id")? else { return Ok(false) };
    Ok(owner.is_truthy()? && principal.eq(owner)?)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(display_available, m)?)?;
    m.add_function(wrap_pyfunction!(camera_upgrade, m)?)?;
    m.add_function(wrap_pyfunction!(camera_observe, m)?)?;
    m.add_function(wrap_pyfunction!(camera_merge, m)?)?;
    m.add_function(wrap_pyfunction!(camera_context_note, m)?)?;
    m.add_function(wrap_pyfunction!(camera_recipient, m)?)?;
    request::register(m)
}

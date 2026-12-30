//! Match camera devices by registry ID and semantic trigger, then select the smallest live stream.
use super::*;
use std::collections::{BTreeMap, HashMap, HashSet};
#[derive(Default)]
struct Group {
    views: Vec<(u128, String, String, String)>,
    triggers: Vec<String>,
}
fn pixels(attrs: &Map) -> PyResult<u128> {
    let side = |key: &str| -> PyResult<Option<u64>> {
        let x = get(attrs, key)?;
        if !x.is_exact_instance_of::<PyInt>() {
            return Ok(None);
        }
        Ok(x.extract::<u64>().ok().filter(|n| *n > 0))
    };
    Ok(match (side("width")?, side("height")?) {
        (Some(w), Some(h)) => (w as u128) * (h as u128),
        _ => u128::MAX,
    })
}

#[pyfunction]
#[pyo3(signature = (registry, states, device, inventory, digest, now, labels=None))]
fn camera_inventory<'p>(
    registry: &Obj<'p>,
    states: &Obj<'p>,
    device: &Obj<'p>,
    inventory: &Obj<'p>,
    digest: &Obj<'p>,
    now: &str,
    labels: Option<&Map<'p>>,
) -> PyResult<Obj<'p>> {
    let py = registry.py();
    let mut live = HashMap::new();
    for row in states.try_iter()? {
        let Ok(d) = row?.cast_into::<PyDict>() else { continue };
        let entity = get(&d, "entity_id")?;
        let Ok(id) = entity.extract::<&str>() else { continue };
        if id.starts_with("camera.") {
            if let Some(out) = labels {
                add_label(out, &d, id)?;
            }
        } else if !id.starts_with("binary_sensor.") {
            continue;
        }
        live.insert(id.to_owned(), d);
    }
    let mut groups: BTreeMap<String, Group> = BTreeMap::new();
    let mut cameras = 0usize;
    for item in registry.try_iter()? {
        let item = item?;
        let row = item.cast::<PyDict>()?;
        if !get(row, "disabled_by")?.is_none() {
            continue;
        }
        let id = text(row, "entity_id", "")?;
        let Some(state) = live.get(&id) else { continue };
        let view = id.starts_with("camera.");
        cameras += usize::from(view);
        if !view && !id.starts_with("binary_sensor.") {
            continue;
        }
        let Ok(dev) = get(row, "device_id")?.extract::<String>() else { continue };
        if dev.is_empty() {
            continue;
        }
        let attrs = get(state, "attributes")?.cast_into::<PyDict>().unwrap_or_else(|_| PyDict::new(py));
        let group = groups.entry(dev).or_default();
        if view {
            if !matches!(text(state, "state", "")?.as_str(), "unknown" | "unavailable") {
                group.views.push((pixels(&attrs)?, id, text(row, "platform", "")?, text(row, "area_id", "")?))
            }
        } else {
            let class = text(
                &attrs,
                "device_class",
                &text(row, "device_class", &text(row, "original_device_class", "")?)?,
            )?;
            let semantic = text(row, "translation_key", "")?;
            if matches!(class.as_str(), "motion" | "occupancy" | "presence")
                || matches!(semantic.as_str(), "person_detected" | "motion" | "occupancy" | "doorbell")
            {
                group.triggers.push(id)
            }
        }
    }
    let mut devices = vec![];
    let mut stable = vec![];
    let mut covered = 0;
    for (dev, mut group) in groups {
        if group.triggers.is_empty() {
            continue;
        }
        let Some((_, camera, platform, area)) =
            group.views.iter().min_by(|a, b| (a.0, &a.1).cmp(&(b.0, &b.1)))
        else {
            continue;
        };
        group.triggers.sort();
        covered += group.views.len();
        let alternates = group.views.len() - 1;
        stable.push(kw!(
            py,
            device = &dev,
            camera = camera,
            triggers = &group.triggers,
            alternates = alternates,
            integration = platform,
            area_id = area
        ));
        devices.push(device.call1((
            dev,
            camera,
            PyTuple::new(py, &group.triggers)?,
            alternates,
            platform,
            area,
        ))?);
    }
    inventory.call1((PyTuple::new(py, devices)?, cameras, cameras - covered, digest.call1((stable,))?, now))
}

fn allowed(eid: &str) -> bool {
    !any(eid, &["valetudo", "low_resolution"])
}
fn add_label(out: &Map, d: &Map, id: &str) -> PyResult<()> {
    if !allowed(id) || get(d, "state")?.eq("unavailable")? {
        return Ok(());
    }
    let value = get(d, "attributes")?;
    if let Ok(a) = value.cast::<PyDict>() {
        out.set_item(id, text(a, "friendly_name", id)?)?;
    } else {
        out.set_item(id, id)?;
    }
    Ok(())
}

#[pyfunction]
fn camera_labels<'p>(states: &Obj<'p>) -> PyResult<Map<'p>> {
    let out = PyDict::new(states.py());
    let Ok(items) = states.cast::<PyList>() else { return Ok(out) };
    for item in items.iter() {
        let Ok(d) = item.cast::<PyDict>() else { continue };
        let entity = get(d, "entity_id")?;
        if let Ok(id) = entity.extract::<&str>() {
            if id.starts_with("camera.") {
                add_label(&out, d, id)?;
            }
        }
    }
    Ok(out)
}

#[pyfunction]
fn camera_devices<'p>(devices: &Obj<'p>, labels: &Map<'p>) -> PyResult<Vec<Map<'p>>> {
    let py = devices.py();
    let mut seen = HashSet::new();
    let mut out = vec![];
    for d in devices.try_iter()? {
        let d = d?;
        let id = attr(&d, "camera_entity_id")?;
        if !allowed(&id.to_lowercase()) {
            continue;
        }
        let area = attr(&d, "area_id")?;
        let label = text(labels, &id, if area.is_empty() { &id } else { &area })?;
        out.push(kw!(
            py,
            camera_entity_id = &id,
            label = label,
            area_id = area,
            integration = d.getattr("integration")?
        ));
        seen.insert(id);
    }
    for (key, value) in labels.iter() {
        if !seen.contains(key.extract::<&str>()?) {
            out.push(kw!(
                py,
                camera_entity_id = key,
                label = &value,
                area_id = &value,
                integration = "home_assistant"
            ));
        }
    }
    Ok(out)
}

const TERMS: &[(&str, &str)] = &[
    ("voordeur", "voordeur deurbel doorbell entree voor"),
    ("deurbel", "voordeur deurbel doorbell entree"),
    ("tuin", "tuin achtertuin garden achter overkapping terras"),
    ("achtertuin", "tuin achtertuin garden achter overkapping"),
    ("oprit", "oprit driveway garage voorzijde straat"),
    ("garage", "garage oprit schuur berging"),
    ("schuur", "schuur berging garage"),
    ("keuken", "keuken kitchen eettafel"),
    ("woonkamer", "woonkamer huiskamer living beneden"),
];
#[pyfunction]
fn camera_match<'p>(cams: &Bound<'p, PyList>, id: &str, area: &str) -> PyResult<Option<Map<'p>>> {
    let needle = folded(&PyString::new(cams.py(), if id.is_empty() { area.trim() } else { id.trim() }))?;
    if needle.is_empty() {
        return cams.iter().next().map(|x| Ok(x.cast_into::<PyDict>()?)).transpose();
    }
    let mut terms = HashSet::from([needle.as_str()]);
    for (key, alternatives) in TERMS {
        if needle.contains(*key) {
            terms.extend(alternatives.split_whitespace())
        }
    }
    terms.extend(needle.split(|c| c != '_' && super::super::relevance::separator(c)).filter(|s| {
        s.chars().count() >= 3
            && !matches!(*s, "camera" | "cameras" | "beeld" | "kijk" | "naar" | "bij" | "van")
    }));
    let mut best = None;
    let mut high = 0;
    for item in cams.iter() {
        let d = item.cast_into::<PyDict>()?;
        let eid = text(&d, "camera_entity_id", "")?;
        if (id.starts_with("camera.") || id.starts_with("protect:")) && eid.to_lowercase() == needle {
            return Ok(Some(d));
        }
        let hay = folded(&PyString::new(
            cams.py(),
            &format!("{} {} {}", eid, text(&d, "label", "")?, text(&d, "area_id", "")?),
        ))?;
        let score: usize = terms
            .iter()
            .map(|&s| {
                if s == hay.trim() {
                    20
                } else if hay.contains(s) {
                    10
                } else {
                    0
                }
            })
            .sum();
        if score > high {
            best = Some(d);
            high = score
        }
    }
    Ok(best)
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn camera_record<'p>(
    snapshot: &Obj<'p>,
    area: &str,
    label: &str,
    event: &str,
    description: &str,
    source: &str,
    stamp: &str,
) -> PyResult<Map<'p>> {
    let digest = attr(snapshot, "sha256")?;
    if !super::evidence::digest(&digest) {
        return Err(val("invalid camera image digest"));
    }
    let id = format!("snap_{}", clip(&digest, 24));
    let entity = attr(snapshot, "entity_id")?;
    let content = attr(snapshot, "content_type")?;
    let ext = match content.as_str() {
        "image/png" => "png",
        "image/webp" => "webp",
        _ => "jpg",
    };
    let label = if !label.is_empty() {
        label
    } else if !area.is_empty() {
        area
    } else {
        &entity
    };
    Ok(kw!(
        snapshot.py(),
        snapshot_id = &id,
        image_sha256 = digest,
        camera_entity_id = &entity,
        camera_label = clip(label.trim(), 100),
        area_id = clip(area.trim(), 80),
        content_type = content,
        filename = format!("{id}.{ext}"),
        byte_length = snapshot.getattr("data")?.len()?,
        captured_at = stamp,
        event_occurred_at = if event.is_empty() { stamp.to_owned() } else { event.replace("+00:00", "Z") },
        source_kind = source,
        scene_description = (!description.is_empty()).then(|| clip(description.trim(), 900))
    ))
}

#[pyfunction]
fn camera_select<'p>(
    items: &Obj<'p>,
    identifier: &str,
    camera: &str,
    area: &str,
    limit: i64,
    files: bool,
) -> PyResult<Vec<Map<'p>>> {
    let fold = |s: &str| folded(&PyString::new(items.py(), s));
    let zone = fold(area.trim())?;
    let cam = fold(camera.trim())?;
    let mut out = vec![];
    for value in items.try_iter()? {
        let row = value?.cast_into::<PyDict>()?;
        let selected = if !identifier.is_empty() {
            row.as_any().get_item("snapshot_id")?.eq(identifier)?
                || get(&row, "image_sha256")?.eq(identifier)?
        } else {
            let entity = fold(&text(&row, "camera_entity_id", "")?)?;
            entity.contains(&cam)
                && (entity.contains(&zone) || fold(&text(&row, "area_id", "")?)?.contains(&zone))
        };
        if !selected {
            continue;
        }
        if files {
            out.push(row)
        } else {
            let clean = row.copy()?;
            if clean.contains("filename")? {
                clean.del_item("filename")?
            }
            out.push(clean);
        }
        if out.len() >= limit.clamp(1, 48) as usize {
            break;
        }
    }
    Ok(out)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(camera_inventory, m)?)?;
    m.add_function(wrap_pyfunction!(camera_labels, m)?)?;
    m.add_function(wrap_pyfunction!(camera_devices, m)?)?;
    m.add_function(wrap_pyfunction!(camera_match, m)?)?;
    m.add_function(wrap_pyfunction!(camera_record, m)?)?;
    m.add_function(wrap_pyfunction!(camera_select, m)?)
}

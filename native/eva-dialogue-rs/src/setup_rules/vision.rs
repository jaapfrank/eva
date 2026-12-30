//! Camera targeting before any frame is fetched. Keep original inventory order
//! and cap one overview at five frames regardless of inventory size.
use super::*;

fn matches_word(sentence: &str, terms: &[&str]) -> bool {
    terms.iter().any(|&term| {
        sentence.match_indices(term).any(|(i, _)| {
            let boundary = |c: char| !c.is_alphanumeric() && c != '_';
            sentence[..i].chars().next_back().is_none_or(boundary)
                && sentence[i + term.len()..].chars().next().is_none_or(boundary)
        })
    })
}

#[pyfunction]
fn setup_camera_mode(hint: &str, question: &str) -> &'static str {
    let hint = words(hint, usize::MAX);
    let joined = words(&format!("{hint} {}", question.to_lowercase()), usize::MAX);
    if matches_word(&hint, &["andere", "overige", "rest", "nog meer"])
        || matches_word(&joined, &["andere camera", "overige camera", "rest van de camera"])
    {
        "other"
    } else if matches_word(&hint, &["alle", "allemaal", "overzicht", "elke", "rondje"])
        || matches_word(
            &joined,
            &["alle camera", "overzicht van camera", "overzicht van de camera", "overzicht van alle camera"],
        )
    {
        "all"
    } else {
        "single"
    }
}

fn matches_camera(hint: &str, caption: &str) -> bool {
    const ALIASES: &[(&str, &[&str])] = &[
        ("voordeur", &["doorbell", "deurbel", "voordeur", "entree"]),
        ("deurbel", &["doorbell", "deurbel", "voordeur", "entree"]),
        ("tuin", &["tuin", "achtertuin", "garden", "achter", "overkapping", "terras"]),
        ("achter", &["achtertuin", "achter", "tuin", "overkapping"]),
        ("oprit", &["oprit", "driveway", "garage", "voorzijde", "straat"]),
        ("garage", &["garage", "oprit", "schuur", "berging"]),
        ("schuur", &["schuur", "berging", "garage"]),
        ("keuken", &["keuken", "kitchen"]),
        ("woonkamer", &["woonkamer", "huiskamer", "living", "beneden"]),
        ("kantoor", &["kantoor", "werkkamer"]),
    ];
    caption.contains(hint)
        || ALIASES
            .iter()
            .any(|(key, names)| hint.contains(*key) && names.iter().any(|&n| caption.contains(n)))
        || hint.split(|c: char| !c.is_alphanumeric() && c != '_').any(|w| {
            w.chars().count() >= 3 && !matches!(w, "camera" | "beeld" | "van" | "bij") && caption.contains(w)
        })
}

#[pyfunction]
fn setup_camera_plan<'p>(
    status: &Map<'p>,
    mode: &str,
    hint: &str,
    selected: &str,
    last: &Map<'p>,
) -> PyResult<Map<'p>> {
    let py = status.py();
    let cameras = get(status, "available_cameras")?.cast_into::<PyList>()?;
    let local = |label: &str, summary: String| -> PyResult<Map<'p>> {
        Ok(row!(py,"response"=>row!(py,"ok"=>true,"camera_label"=>label,"summary_nl"=>summary,
            "latency_ms"=>1,"model"=>"local")))
    };
    if mode != "single" && !cameras.is_empty() {
        let other = mode == "other";
        if other && cameras.len() == 1 {
            let d = cameras.get_item(0)?.cast_into::<PyDict>()?;
            let label = text(&d, "label", &text(&d, "entity_id", "")?)?;
            return local(&label,format!("Ik zie op dit moment alleen camera '{label}' gekoppeld staan; er zijn nog geen andere camera's zichtbaar in Home Assistant of UniFi Protect."));
        }
        let previous = text(last, "camera_entity_id", "")?;
        let label = text(last, "camera_label", "")?.to_lowercase();
        let mut targets = Vec::new();
        for camera in cameras.iter() {
            let d = camera.cast::<PyDict>()?;
            if other
                && !last.is_empty()
                && (text(d, "entity_id", "")? == previous || text(d, "label", "")?.to_lowercase() == label)
            {
                continue;
            }
            targets.push(camera);
            if targets.len() == 5 {
                break;
            }
        }
        if targets.is_empty() {
            targets.extend(cameras.iter().take(5));
        }
        return Ok(row!(py,"targets"=>targets));
    }
    let mut id = selected.to_owned();
    let mut label = "Lokale camera".to_owned();
    if id.is_empty() && !hint.is_empty() && !cameras.is_empty() {
        let mut available = Vec::new();
        for cam in cameras.iter() {
            let cam = cam.cast::<PyDict>()?;
            let key = text(cam, "entity_id", "")?;
            let name = text(cam, "label", &key)?;
            if matches_camera(hint, &format!("{key} {name}").to_lowercase()) {
                id = key;
                label = name;
                break;
            }
            available.push(name);
        }
        if id.is_empty() {
            return local("Beschikbare camera's",format!("Ik zie geen camera met de naam '{hint}'. De gekoppelde camera's waar ik op kan kijken zijn: {}.",available.join(", ")));
        }
    }
    if id.is_empty() {
        id = text(status, "camera_entity_id", "")?;
        for cam in cameras.iter() {
            let cam = cam.cast::<PyDict>()?;
            if id.is_empty() {
                id = text(cam, "entity_id", "")?;
            }
            if get(cam, "entity_id")?.eq(&id)? {
                label = raw(cam, "label", "")?;
                break;
            }
        }
    }
    Ok(row!(py,"entity_id"=>id,"label"=>label))
}

#[pyfunction]
fn setup_overview<'p>(results: &Bound<'p, PyList>, other: bool, latency: i64) -> PyResult<Map<'p>> {
    let py = results.py();
    if results.is_empty() {
        return Err(bad(py, "Kon geen actuele snapshots ophalen van de gekoppelde camera's."));
    }
    let mut labels = Vec::new();
    let mut descriptions = Vec::new();
    for r in results.iter() {
        let label = r.get_item("label")?.str()?.to_string();
        descriptions.push(format!("Op {label}: {}", r.get_item("summary_nl")?.str()?));
        labels.push(label);
    }
    let header =
        if other { "Overige camera's".to_owned() } else { format!("Alle camera's ({})", results.len()) };
    Ok(row!(py,"ok"=>true,"camera_label"=>format!("{header}: {}",labels.join(", ")),
        "summary_nl"=>descriptions.join(" "),"observations"=>results,"latency_ms"=>latency.max(1),
        "model"=>results.get_item(0)?.get_item("model")?))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(setup_camera_mode, m)?)?;
    m.add_function(wrap_pyfunction!(setup_camera_plan, m)?)?;
    m.add_function(wrap_pyfunction!(setup_overview, m)?)
}

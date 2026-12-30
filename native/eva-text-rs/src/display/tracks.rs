//! Bounded tracks for observations, not authentication. No frames or face vectors are retained.
use super::*;
use sha2::{Digest, Sha256};
use std::collections::{HashMap, VecDeque};
type Rect = (i64, i64, i64, i64);
fn short_hash(s: &str) -> String {
    Sha256::digest(s.as_bytes()).iter().take(6).map(|x| format!("{x:02x}")).collect()
}
fn rounded(py: Python, n: f64, digits: i32) -> PyResult<f64> {
    pyo3::types::PyFloat::new(py, n).call_method1("__round__", (digits,))?.extract()
}
fn association(a: Rect, b: Rect) -> Option<f64> {
    let (x, y, r, s) = a;
    let (i, j, u, v) = b;
    let area = (r.min(u) - x.max(i)).max(0) * (s.min(v) - y.max(j)).max(0);
    let iou = area as f64 / ((r - x) * (s - y) + (u - i) * (v - j) - area) as f64;
    let shift = ((x + r - i - u) as f64).hypot((y + s - j - v) as f64)
        / ((r - x + u - i) as f64).hypot((s - y + v - j) as f64);
    (iou >= 0.2 || shift <= 1.35).then_some(iou - 0.35 * shift)
}
#[derive(Default)]
struct Evidence {
    weight: f64,
    similarity: f64,
    margin: f64,
    count: usize,
}
struct Track {
    id: String,
    source: String,
    room: String,
    first: String,
    start: f64,
    last: f64,
    bbox: Rect,
    sharp: usize,
    quality: f64,
    gaze: usize,
    seen: u64,
    weights: HashMap<String, Evidence>,
}
#[derive(Default)]
#[pyclass]
struct DisplayTracks {
    tracks: VecDeque<Track>,
    serial: u64,
}

struct Member {
    id: String,
    name: String,
    fold_id: String,
    fold_name: String,
    resident: bool,
}
fn directory(status: &Map) -> PyResult<Vec<Member>> {
    let mut list = vec![];
    for m in rows(status, "members")? {
        if !get(&m, "status")?.eq("active")? {
            continue;
        }
        let id = text(&m, "member_id", "")?.trim().to_owned();
        let name = text(&m, "display_name", "")?.trim().to_owned();
        let fold_id = folded(&PyString::new(status.py(), &id))?;
        let fold_name = folded(&PyString::new(status.py(), &name))?;
        let resident = matches!(text(&m, "role", "")?.as_str(), "gezinshoofd" | "gezin");
        list.push(Member { id, name, fold_id, fold_name, resident });
    }
    Ok(list)
}
fn resident<'a>(members: &'a [Member], key: &str) -> Option<&'a Member> {
    // Prefer exact IDs and full labels. Legacy first-name labels require a unique match.
    let mut best = 0;
    let mut picked = None;
    for m in members {
        let rank = if key == m.fold_id {
            3
        } else if key == m.fold_name {
            2
        } else if m.fold_name.split_whitespace().next() == key.split_whitespace().next()
            && (!key.contains(char::is_whitespace) || !m.fold_name.contains(char::is_whitespace))
        {
            1
        } else {
            continue;
        };
        if rank > best {
            picked = Some(m);
            best = rank
        } else if rank == best {
            picked = None
        }
    }
    picked.filter(|m| m.resident && !m.id.is_empty() && !m.name.is_empty())
}
type Visitor = (String, String, String, usize, f64, f64);
type Frame<'p> = (String, Option<Map<'p>>, bool, Option<Visitor>);

#[pymethods]
impl DisplayTracks {
    #[new]
    fn new() -> Self {
        Self::default()
    }
    fn prune(&mut self, ts: f64) -> usize {
        self.tracks.retain(|t| ts - t.last <= 30.);
        while self.tracks.len() > 16 {
            self.tracks.pop_front();
        }
        self.tracks.len()
    }
    #[allow(clippy::too_many_arguments)]
    fn observe<'p>(
        &mut self,
        faces: &Bound<'p, PyList>,
        source: &str,
        room: &str,
        ts: f64,
        iso: &str,
        status: &Map<'p>,
        evidence: &str,
    ) -> PyResult<Frame<'p>> {
        let py = faces.py();
        let people = directory(status)?;
        self.prune(ts);
        self.serial = self.serial.wrapping_add(1);
        let mut reason = "";
        let mut best = None;
        let mut score = i64::MIN;
        let mut gaze = false;
        let mut visitor = None;
        for face in faces.iter().take(8) {
            let bounds = face.getattr("bbox")?;
            let Ok(bbox) = bounds.extract::<Rect>() else { continue };
            let (x, y, r, s) = bbox;
            if r <= x || s <= y || x < 0 || y < 0 || r > 100000 || s > 100000 {
                continue;
            }
            let area = (r - x) * (s - y);
            let det = face.getattr("det_score")?.extract::<f64>()?;
            let sharp = face.getattr("sharpness")?.extract::<f64>()?;
            let pose = face.getattr("frontal_pose")?.extract::<f64>()?;
            let quality = rounded(
                py,
                0.35 * (area as f64 / 6400.).min(1.) + 0.25 * det + 0.20 * sharp + 0.20 * pose,
                4,
            )?;
            let clear = area >= 1400 && det >= 0.58 && sharp >= 0.42 && pose >= 0.45;
            let mut found = None;
            let mut top = -1.;
            for (i, t) in self.tracks.iter().enumerate() {
                if t.source != source || t.seen == self.serial || ts - t.last > 8. {
                    continue;
                }
                if let Some(q) = association(t.bbox, bbox) {
                    if q > top {
                        top = q;
                        found = Some(i)
                    }
                }
            }
            let mut t = if let Some(row) = found.and_then(|i| self.tracks.remove(i)) {
                row
            } else {
                let id = format!("trk_{}", short_hash(&format!("{source}:{ts:.3}:{bbox:?}")));
                Track {
                    id,
                    source: source.into(),
                    room: room.into(),
                    first: iso.into(),
                    start: ts,
                    last: ts,
                    bbox,
                    sharp: 0,
                    quality: 0.,
                    gaze: 0,
                    seen: self.serial,
                    weights: HashMap::new(),
                }
            };
            t.last = ts;
            t.bbox = bbox;
            t.seen = self.serial;
            t.quality = t.quality.max(quality);
            if face.getattr("gaze_engaged")?.is_truthy()? && pose >= 0.68 && area >= 1400 {
                t.gaze += 1
            } else {
                t.gaze = t.gaze.saturating_sub(1)
            }
            let label = if face.getattr("status")?.eq("known_candidate")?
                && face.getattr("person_label")?.is_truthy()?
            {
                folded(&face.getattr("person_label")?)?
            } else {
                String::new()
            };
            if label.trim().is_empty() {
                if area >= 900 && det >= 0.52 && reason.is_empty() {
                    reason = "unknown_face_present"
                }
                if clear {
                    t.sharp += 1;
                    let dwell = ts - t.start;
                    if t.sharp >= 3 && dwell >= 4. && t.weights.is_empty() {
                        visitor = Some((
                            t.source.clone(),
                            t.room.clone(),
                            t.first.clone(),
                            t.sharp,
                            t.quality,
                            dwell,
                        ));
                    }
                }
            } else if let Some(person) = resident(&people, label.trim()) {
                if clear {
                    t.sharp += 1;
                    let e = t.weights.entry(person.id.clone()).or_default();
                    let w = quality.max(0.2);
                    e.count += 1;
                    e.weight += w;
                    e.similarity += w * face.getattr("similarity_ppm")?.extract::<f64>()?;
                    e.margin += w * face.getattr("margin_ppm")?.extract::<f64>()?;
                    let sim = (e.similarity / e.weight).round_ties_even() as i64;
                    let margin = (e.margin / e.weight).round_ties_even() as i64;
                    if (e.count >= 2 && sim >= 340000 && margin >= 65000)
                        || (quality >= 0.8 && sim >= 460000 && margin >= 90000)
                    {
                        gaze |= t.gaze >= 2;
                        if sim > score {
                            best = Some(kw!(
                                py,
                                member_id = &person.id,
                                display_name = &person.name,
                                tracklet_id = &t.id,
                                room_id = room,
                                sharp_frames = t.sharp,
                                fused_similarity_ppm = sim,
                                fused_margin_ppm = margin,
                                gaze_to_talk_ready = t.gaze >= 2,
                                evidence_kind = evidence
                            ));
                            score = sim;
                        }
                    }
                }
            } else {
                reason = "non_household_acquaintance_present"
            }
            self.tracks.push_back(t);
        }
        self.prune(ts);
        Ok((reason.into(), best, gaze, visitor))
    }
}
#[pyfunction]
fn display_visitor<'p>(
    list: &Bound<'p, PyList>,
    event: Visitor,
    now: &str,
    ts: f64,
    parse: &Obj<'p>,
    model: &Obj<'p>,
    cooldown: f64,
) -> PyResult<()> {
    let py = list.py();
    let (source, room, first, sharp, quality, dwell) = event;
    let mut old = None;
    for (i, item) in list.iter().enumerate() {
        let row = item.cast::<PyDict>()?;
        if !get(row, "source_id")?.eq(&source)? {
            continue;
        }
        let parsed = parse
            .call1((get(row, "last_seen_at")?,))
            .and_then(|d| d.call_method0("timestamp"))
            .and_then(|x| x.extract::<f64>());
        if parsed.is_ok_and(|t| (0.0..=cooldown).contains(&(ts - t))) {
            old = Some((i, row.copy()?));
            break;
        }
    }
    let (position, data) = if let Some((i, d)) = old {
        (Some(i), d)
    } else {
        let id = format!("vis_{}", short_hash(&format!("{source}:{first}")));
        (
            None,
            kw!(
                py,
                visitor_id = id,
                source_id = source,
                room_id = room,
                first_seen_at = first,
                classification = "unreviewed",
                note_nl = "",
                chat_interrupt_sent = false
            ),
        )
    };
    let max_field = |k: &str, n: f64| -> PyResult<f64> {
        Ok(data.call_method1("get", (k, 0.))?.extract::<f64>()?.max(n))
    };
    data.set_item("last_seen_at", now)?;
    data.set_item("dwell_seconds", rounded(py, max_field("dwell_seconds", dwell)?, 1)?)?;
    data.set_item("frontal_quality", rounded(py, max_field("frontal_quality", quality)?, 3)?)?;
    data.set_item("sharp_frames", max_field("sharp_frames", sharp as f64)? as usize)?;
    let checked = as_json(&model.call_method1("model_validate", (data,))?)?;
    if let Some(i) = position {
        list.set_item(i, checked)
    } else {
        list.insert(0, checked)
    }
}
#[pyfunction]
fn display_visitors<'p>(list: &Bound<'p, PyList>, limit: usize) -> PyResult<Vec<Obj<'p>>> {
    let mut out: Vec<_> = list.iter().collect();
    while out.len() > limit {
        let mut index = out.len() - 1;
        for (i, r) in out.iter().enumerate().rev() {
            if !matches!(
                text(r.cast::<PyDict>()?, "classification", "")?.as_str(),
                "bekende_buur" | "bezorger"
            ) {
                index = i;
                break;
            }
        }
        out.remove(index);
    }
    Ok(out)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<DisplayTracks>()?;
    m.add_function(wrap_pyfunction!(display_visitor, m)?)?;
    m.add_function(wrap_pyfunction!(display_visitors, m)?)
}

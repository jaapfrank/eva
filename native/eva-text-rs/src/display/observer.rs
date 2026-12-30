//! Bound camera work before the Python queue. A dropped or busy trigger remains an ordinary HA event.
use super::*;
use std::collections::{HashMap, HashSet, VecDeque};

#[pyclass]
#[derive(Default)]
struct CameraTriggers {
    order: VecDeque<String>,
    seen: HashSet<String>,
    last: HashMap<String, f64>,
    triggers: HashMap<String, usize>,
}
#[pymethods]
impl CameraTriggers {
    #[new]
    fn new() -> Self {
        Self::default()
    }
    fn refresh(&mut self, devices: &Obj) -> PyResult<()> {
        let mut lookup = HashMap::new();
        let mut active = HashSet::new();
        for (i, d) in devices.try_iter()?.enumerate() {
            let d = d?;
            active.insert(attr(&d, "device_id")?);
            for t in d.getattr("trigger_entity_ids")?.try_iter()? {
                lookup.entry(t?.extract::<String>()?).or_insert(i);
            }
        }
        self.triggers = lookup;
        self.last.retain(|d, _| active.contains(d));
        Ok(())
    }
    fn first(&mut self, id: String) -> bool {
        if !self.seen.insert(id.clone()) {
            return false;
        }
        self.order.push_back(id);
        if self.order.len() > 2048 {
            if let Some(old) = self.order.pop_front() {
                self.seen.remove(&old);
            }
        }
        true
    }
    fn candidate<'p>(
        &self,
        devices: &Obj<'p>,
        payload: &Obj,
        now: f64,
        interval: f64,
    ) -> PyResult<Option<Obj<'p>>> {
        if !payload.call_method1("get", ("new_state",))?.eq("on")? {
            return Ok(None);
        }
        let Ok(entity) = payload.call_method1("get", ("entity_id",))?.extract::<String>() else {
            return Ok(None);
        };
        let Some(index) = self.triggers.get(&entity) else { return Ok(None) };
        let d = devices.get_item(*index)?;
        if self.last.get(&attr(&d, "device_id")?).is_some_and(|t| now - t < interval) {
            return Ok(None);
        }
        Ok(Some(d))
    }
    fn queued(&mut self, id: String, now: f64) {
        self.last.insert(id, now);
    }
}

fn stopped(stop: &Obj) -> PyResult<bool> {
    stop.call_method0("is_set")?.is_truthy()
}

#[pyfunction]
fn camera_enrich<'p>(
    source: &Obj<'p>,
    device: &Obj<'p>,
    when: &Obj<'p>,
    age: f64,
    stop: &Obj<'p>,
    revision: &str,
    log: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = device.py();
    let id = device.getattr("camera_entity_id")?;
    let out = kw!(
        py,
        contract = "EvaCameraObservation/v1",
        status = "unavailable",
        camera_entity_id = &id,
        device_id = device.getattr("device_id")?,
        discovery_revision = revision,
        alternate_camera_count = device.getattr("alternate_camera_count")?,
        captured_at = py.None(),
        interpretation_not_verified_fact = true,
        identity_is_not_authentication = true
    );
    for k in ["integration", "area_id"] {
        let v = device.getattr(k)?;
        if v.is_truthy()? {
            out.set_item(k, v)?
        }
    }
    if stopped(stop)? {
        return Ok(out);
    }
    if age < -5. || age > source.getattr("_max_age")?.extract::<f64>()? {
        out.set_item("status", "stale_trigger")?;
        return Ok(out);
    }
    let snap = source.getattr("_snapshots")?.call_method1("snapshot", (id,));
    let snap = match snap {
        Ok(s) => s,
        Err(e) => {
            out.set_item("snapshot_error", e.get_type(py).name()?)?;
            return Ok(out);
        }
    };
    out.set_item("image_sha256", snap.getattr("sha256")?)?;
    out.set_item("retrieved_at", snap.getattr("retrieved_at")?.call_method0("isoformat")?)?;
    let faces = source.getattr("_faces")?;
    if !faces.is_none() && !stopped(stop)? {
        match faces.call_method1("analyze", (&snap,)) {
            Ok(data) => out.set_item("recognition", data)?,
            Err(e) => out.set_item("recognition_error", e.get_type(py).name()?)?,
        }
    }
    let vision = source.getattr("_vision")?;
    let mut description = None;
    if !vision.is_none() && !stopped(stop)? {
        let scene = (|| -> PyResult<Map<'p>> {
            let payload = vision.call_method1("analyze", (&snap,))?.getattr("payload")?;
            let data = PyDict::new(py);
            for k in ["description", "model", "model_revision", "analyzed_at"] {
                data.set_item(k, payload.get_item(k)?)?
            }
            Ok(data)
        })();
        match scene {
            Ok(data) => {
                description = data.get_item("description")?;
                out.set_item("scene", data)?
            }
            Err(e) => out.set_item("vision_error", e.get_type(py).name()?)?,
        }
    }
    let buffer = source.getattr("_snapshot_buffer")?;
    if !buffer.is_none() && !stopped(stop)? {
        let opts = kw!(
            py,
            area_id = device.getattr("area_id")?,
            event_occurred_at = when.call_method0("isoformat")?,
            scene_description = description
        );
        if let Err(e) = buffer.call_method("record_snapshot", (snap,), Some(&opts)) {
            log.call_method1("warning", ("camera_snapshot_buffer_failed error=%s", e.get_type(py).name()?))?;
        }
    }
    out.set_item(
        "status",
        if out.contains("recognition")? || out.contains("scene")? {
            "observed"
        } else {
            "analysis_unavailable"
        },
    )?;
    Ok(out)
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<CameraTriggers>()?;
    m.add_function(wrap_pyfunction!(camera_enrich, m)?)
}

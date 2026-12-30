//! One interruption map per connection. Only the exact pending object may
//! reply. A newer turn or device event supersedes it synchronously.
use super::*;

struct Device {
    satellite: String,
    latest: Option<Py<PyAny>>,
    pending: Option<Py<PyAny>>,
}
#[pyclass]
struct HaReplyGuard {
    devices: HashMap<String, Device>,
    seen: HashMap<String, Py<PyAny>>,
    connected: Py<PyAny>,
    skew: Py<PyAny>,
    window: Py<PyAny>,
    closed: bool,
}
fn aware(at: &Obj<'_>) -> PyResult<bool> {
    let class = at.py().import("datetime")?.getattr("datetime")?;
    Ok(at.is_instance(&class)?
        && !at.getattr("tzinfo")?.is_none()
        && !at.call_method0("utcoffset")?.is_none())
}
fn timestamp<'p>(d: &Obj<'p>, key: &str) -> PyResult<Option<Obj<'p>>> {
    let raw = field(d, key)?;
    if !raw.is_instance_of::<PyString>() || raw.len()? > 40 {
        return Ok(None);
    }
    let iso = raw.call_method1("replace", ("Z", "+00:00"))?;
    let date = d.py().import("datetime")?.getattr("datetime")?;
    match date.call_method1("fromisoformat", (iso,)) {
        Ok(at) if aware(&at)? => Ok(Some(at)),
        Ok(_) => Ok(None),
        Err(e) if e.is_instance_of::<PyValueError>(d.py()) => Ok(None),
        Err(e) => Err(e),
    }
}
impl HaReplyGuard {
    fn fresh(&self, at: &Obj<'_>, now: &Obj<'_>) -> PyResult<bool> {
        Ok(!self.closed
            && at.ge(self.connected.bind(now.py()))?
            && at.le(now.call_method1("__add__", (self.skew.bind(now.py()),))?)?)
    }
}
#[pymethods]
impl HaReplyGuard {
    #[new]
    fn new(map: &Map<'_>, connected: &Obj<'_>) -> PyResult<Self> {
        let py = map.py();
        let invalid = || err("voice interruption device mapping is invalid");
        let mut devices = HashMap::new();
        if map.is_empty() || map.len() > 64 {
            return Err(invalid());
        }
        for (k, v) in map.iter() {
            let satellite = k.extract::<String>().map_err(|_| invalid())?;
            let event = v.extract::<String>().map_err(|_| invalid())?;
            if !satellite.strip_prefix("assist_satellite.").is_some_and(token)
                || !event.strip_prefix("event.").is_some_and(token)
                || devices.insert(event, Device { satellite, latest: None, pending: None }).is_some()
            {
                return Err(invalid());
            }
        }
        if !aware(connected)? {
            return Err(err("voice subscription time must be timezone aware"));
        }
        let delta = py.import("datetime")?.getattr("timedelta")?;
        Ok(Self {
            devices,
            seen: HashMap::new(),
            connected: connected.clone().unbind(),
            skew: delta.call1((0, 1))?.unbind(),
            window: delta.call1((0, 32))?.unbind(),
            closed: false,
        })
    }
    fn begin<'p>(
        &mut self,
        event: &Obj<'p>,
        start: &Obj<'p>,
        now: &Obj<'p>,
        query_type: &Obj<'p>,
    ) -> PyResult<Obj<'p>> {
        let py = now.py();
        let data = field(event, "data")?;
        if val(event, "event_type")? != "eva_voice_query" || !data.is_instance_of::<PyDict>() {
            return Err(err("voice query event is invalid"));
        }
        let stale = || err("voice query is stale or not bound to a configured device");
        let at = timestamp(event, "time_fired")?.ok_or_else(stale)?;
        let satellite = val(&data, "satellite")?;
        let id = field(&data, "id")?;
        let deadline = at.call_method1("__add__", (self.window.bind(py),))?;
        if !bounded(&id, 128)?
            || !self.fresh(&at, now)?
            || !aware(start)?
            || !self.fresh(start, now)?
            || start.gt(at)?
            || now.ge(&deadline)?
        {
            return Err(stale());
        }
        let device = self.devices.values_mut().find(|d| d.satellite == satellite).ok_or_else(stale)?;
        if let Some(latest) = &device.latest {
            if start.le(latest.bind(py))? {
                return Err(stale());
            }
        } else {
            let date = py.import("datetime")?;
            let min = date.getattr("datetime")?.getattr("min")?.call_method(
                "replace",
                (),
                Some(&row!(py,"tzinfo"=>date.getattr("timezone")?.getattr("utc")?)),
            )?;
            if start.le(min)? {
                return Err(stale());
            }
        }
        let key = id.extract::<String>()?;
        let mut expired = Vec::new();
        for (id, until) in &self.seen {
            if until.bind(py).le(now)? {
                expired.push(id.clone())
            }
        }
        for id in expired {
            self.seen.remove(&id);
        }
        if self.seen.len() >= 4096 || self.seen.contains_key(&key) {
            return Err(err("voice query ID was repeated or the delivery window is full"));
        }
        let query = query_type.call1((id, satellite, start, &deadline))?;
        self.seen.insert(key, deadline.unbind());
        device.latest = Some(start.clone().unbind());
        device.pending = Some(query.clone().unbind());
        Ok(query)
    }
    fn interrupt(&mut self, event: &Obj<'_>, now: &Obj<'_>) -> PyResult<Option<Py<PyAny>>> {
        if val(event, "event_type")? != "state_changed" {
            return Ok(None);
        }
        let Some(at) = timestamp(event, "time_fired")? else { return Ok(None) };
        let data = field(event, "data")?;
        let entity = val(&data, "entity_id")?;
        if !self.fresh(&at, now)? || !self.devices.contains_key(&entity) {
            return Ok(None);
        }
        let old = field(&data, "old_state")?;
        let new = field(&data, "new_state")?;
        let attrs = field(&new, "attributes")?;
        if flag(&attrs, "restored")?
            || !matches!(val(&attrs, "event_type")?.as_str(), "stop_requested" | "resume_requested")
            || val(&old, "entity_id")? != entity
            || val(&new, "entity_id")? != entity
            || get(&old, "state")?.eq(get(&new, "state")?)?
        {
            return Ok(None);
        }
        let Some(happened) = timestamp(&new, "state")? else { return Ok(None) };
        if !self.fresh(&happened, now)? || happened.gt(at)? {
            return Ok(None);
        }
        let Some(device) = self.devices.get_mut(&entity) else { return Ok(None) };
        if happened.le(device.latest.as_ref().unwrap_or(&self.connected).bind(now.py()))? {
            return Ok(None);
        }
        device.latest = Some(happened.unbind());
        Ok(device.pending.take())
    }
    fn may_reply(&self, query: &Obj<'_>, now: &Obj<'_>) -> PyResult<bool> {
        Ok(!self.closed
            && self.devices.values().any(|d| d.pending.as_ref().is_some_and(|p| p.bind(now.py()).is(query)))
            && now.lt(query.getattr("deadline")?)?)
    }
    fn close(&mut self) {
        self.closed = true;
        self.devices.clear();
        self.seen.clear();
    }
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<HaReplyGuard>()
}

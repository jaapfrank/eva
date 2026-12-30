//! Resolve only the requested ambient reading from an admitted HA stream.
//! No target temperatures, device labels or other observations leave this module.
use super::*;

fn reading(attrs: &Map<'_>, state: &str, sensor: bool, humidity: bool) -> PyResult<Option<f64>> {
    let raw = if sensor {
        if state.len() > 32
            || !state
                .bytes()
                .all(|c| c.is_ascii_digit() || matches!(c, b'.' | b'-'))
        {
            return Ok(None);
        }
        state.parse::<f64>().ok()
    } else {
        let v = field(
            attrs,
            if humidity {
                "current_humidity"
            } else {
                "current_temperature"
            },
        )?;
        if !v.is_exact_instance_of::<PyFloat>() && !v.is_exact_instance_of::<PyInt>() {
            return Ok(None);
        }
        v.extract::<f64>().ok()
    };
    let Some(value) = raw else { return Ok(None) };
    let unit = field(attrs, "unit_of_measurement")?;
    let scale = unit.extract::<&str>().unwrap_or_default();
    if humidity {
        // A climate entity's unit may describe its temperature, never its humidity.
        return Ok(((!sensor || scale == "%") && (0.0..=100.0).contains(&value)).then_some(value));
    }
    let declared = attrs.get_item("temperature_unit")?;
    let scale = match declared.as_ref() {
        Some(v) => {
            let Ok(explicit) = v.extract::<&str>() else {
                return Ok(None);
            };
            if attrs.contains("unit_of_measurement")? && explicit != scale {
                return Ok(None);
            }
            explicit
        }
        None if !sensor && !attrs.contains("unit_of_measurement")? => "°C",
        None => scale,
    };
    let degrees = match scale {
        "°F" => (value - 32.0) / 1.8,
        "°C" => value,
        _ => return Ok(None),
    };
    Ok((-50.0..=60.0).contains(&degrees).then_some(degrees))
}

fn ambient_label(name: &str, room: &str, humidity: bool) -> bool {
    let measurement = if humidity {
        ["luchtvochtigheid", "humidity"]
    } else {
        ["temperatuur", "temperature"]
    };
    name == room
        || measurement.iter().any(|kind| {
            name == *kind || name == format!("{room} {kind}") || name == format!("{kind} {room}")
        })
}

#[derive(Default)]
struct Room<'r> {
    label: &'r str,
    area: Option<&'r str>,
    canonical: String,
    ambiguous: bool,
    climate: Option<f64>,
    sensor: Option<f64>,
    multiple_sensors: bool,
}

impl Room<'_> {
    fn accepts(&self, area: &str, name: &str, thermostat: Option<&str>, humidity: bool) -> bool {
        if self.ambiguous {
            return false;
        }
        let assigned = self.area == Some(area);
        if let Some(id) = thermostat {
            // A label cannot override an explicit binding to a different area.
            if !area.is_empty() {
                return assigned;
            }
            return [name, id].iter().any(|label| {
                *label == self.label
                    || label.strip_prefix("thermostaat ") == Some(self.label)
                    || label.strip_suffix(" thermostaat") == Some(self.label)
            });
        }
        assigned
            && (ambient_label(name, self.label, humidity)
                || ambient_label(name, &self.canonical, humidity))
    }

    fn result(self) -> Option<f64> {
        if self.ambiguous {
            None
        } else if self.climate.is_some() || self.multiple_sensors {
            self.climate
        } else {
            self.sensor
        }
    }
}

fn measurements<'p>(
    registry: &Map<'p>,
    states: &Map<'p>,
    requested: &[&str],
    humidity: bool,
    allow_sensor: bool,
) -> PyResult<Vec<Option<f64>>> {
    let py = registry.py();
    let aliases = PyDict::new(py);
    let areas = index(&field(registry, "areas")?, "area_id", Some(&aliases))?;
    let mut rooms: Vec<_> = requested
        .iter()
        .map(|&label| Room {
            label,
            ..Room::default()
        })
        .collect();
    for (id, area) in &areas {
        let name = folded(py, field(area, "name")?.extract::<&str>().unwrap_or(id))?;
        let mut labels = vec![name];
        if let Some(names) = aliases.get_item(id)? {
            for name in names.try_iter()? {
                labels.push(folded(py, name?.extract::<&str>()?)?);
            }
        }
        let mut matches = rooms
            .iter_mut()
            .filter(|room| labels.iter().any(|s| s == room.label));
        if let Some(room) = matches.next() {
            room.ambiguous |= room.area.replace(id.as_str()).is_some();
            room.canonical.clone_from(&labels[0]);
            // Two names for the same area are not independent measurements.
            for other in matches {
                room.ambiguous = true;
                other.ambiguous = true;
            }
        }
    }
    let use_sensors = allow_sensor
        && rooms
            .iter()
            .any(|room| !room.ambiguous && room.area.is_some());
    // Only keep references for potential readings, not a second household inventory.
    let mut candidates = Index::new();
    for (key, state) in states.iter() {
        let id = key.extract::<&str>()?;
        let sensor = id.starts_with("sensor.");
        if sensor && use_sensors {
            let attrs = state.get_item("attributes")?;
            if !field(attrs.cast::<PyDict>()?, "device_class")?.eq(if humidity {
                "humidity"
            } else {
                "temperature"
            })? {
                continue;
            }
        } else if !id.starts_with("climate.") {
            continue;
        }
        if !state.get_item("entity_id")?.eq(id)? {
            return Ok(vec![None; rooms.len()]);
        }
        candidates.insert(id.to_owned(), state.cast_into::<PyDict>()?);
    }
    let mut records = Index::new();
    for row in field(registry, "entities")?.cast::<PyList>()?.iter() {
        let record = row.cast_into::<PyDict>()?;
        let key = field(&record, "entity_id")?;
        let id = key.extract::<&str>()?;
        if candidates.contains_key(id) && records.insert(id.to_owned(), record).is_some() {
            return Ok(vec![None; rooms.len()]);
        }
    }
    let devices = index(&field(registry, "devices")?, "id", None)?;
    let none = PyDict::new(py);
    for (id, row) in &candidates {
        let sensor = id.starts_with("sensor.");
        let reg = records.get(id).unwrap_or(&none);
        let device = field(reg, "device_id")?;
        let dev = device
            .extract::<&str>()
            .ok()
            .and_then(|d| devices.get(d))
            .unwrap_or(&none);
        if !field(reg, "disabled_by")?.is_none()
            || field(reg, "disabled")?.is_truthy()?
            || !field(reg, "hidden_by")?.is_none()
            || !field(reg, "entity_category")?.is_none()
            || !field(dev, "disabled_by")?.is_none()
        {
            continue;
        }
        let area = first(py, &[(reg, "area_id"), (dev, "area_id")], "")?;
        let area = area.extract::<&str>()?;
        let area = if areas.is_empty() { "" } else { area };
        let attrs = field(row, "attributes")?.cast_into::<PyDict>()?;
        let label = first(
            py,
            &[
                (reg, "name"),
                (&attrs, "friendly_name"),
                (reg, "original_name"),
            ],
            "",
        )?;
        let name = folded(py, label.extract::<&str>()?)?;
        let thermostat = (!sensor).then(|| id[8..].replace('_', " "));
        let mut matches = rooms
            .iter_mut()
            .filter(|room| room.accepts(area, &name, thermostat.as_deref(), humidity));
        let Some(room) = matches.next() else { continue };
        let status = field(row, "state")?;
        let state = status.extract::<&str>().unwrap_or_default().trim();
        if matches!(state, "" | "unknown" | "unavailable") {
            continue;
        }
        if let Some(value) = reading(&attrs, state, sensor, humidity)? {
            // An unbound thermostat with inconsistent name and id cannot supply two rooms.
            for other in matches {
                room.ambiguous = true;
                other.ambiguous = true;
            }
            if sensor {
                room.multiple_sensors |= room.sensor.replace(value).is_some();
            } else {
                room.ambiguous |= room.climate.replace(value).is_some();
            }
        }
    }
    Ok(rooms.into_iter().map(Room::result).collect())
}

#[pyfunction]
fn ha_room_measurement<'p>(
    registry: &Map<'p>,
    states: &Map<'p>,
    room: &str,
    humidity: bool,
    allow_sensor: bool,
) -> PyResult<Option<f64>> {
    Ok(measurements(registry, states, &[room], humidity, allow_sensor)?[0])
}

#[pyfunction]
fn ha_room_measurements<'p>(
    registry: &Map<'p>,
    states: &Map<'p>,
    rooms: Vec<String>,
    humidity: bool,
    allow_sensor: bool,
) -> PyResult<Vec<Option<f64>>> {
    if !(2..=4).contains(&rooms.len()) || rooms.iter().any(|r| r.trim().is_empty()) {
        return Err(PyValueError::new_err("Expected two to four room labels"));
    }
    let labels: Vec<_> = rooms.iter().map(String::as_str).collect();
    measurements(registry, states, &labels, humidity, allow_sensor)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(ha_room_measurement, m)?)?;
    m.add_function(wrap_pyfunction!(ha_room_measurements, m)?)
}

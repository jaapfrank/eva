//! Resolve only the requested ambient reading from an admitted HA stream.
//! No target temperatures, device labels or other observations leave this module.
use super::*;

pub(super) fn restored(attrs: &Map<'_>) -> PyResult<bool> {
    // A fresh socket barrier can still return a value restored at startup.
    Ok(attrs
        .get_item("restored")?
        .is_some_and(|v| !matches!(v.extract::<bool>(), Ok(false))))
}

fn reading(attrs: &Map<'_>, state: &str, sensor: bool, humidity: bool) -> PyResult<Option<f64>> {
    if restored(attrs)? {
        return Ok(None);
    }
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

// A generic original_name identifies the quantity, not the environment.
// Neither an entity override nor an area assignment can erase a more
// specific device label (for example a door, appliance or outdoor probe).
fn ambient_sensor<'p>(
    record: &Map<'p>,
    attrs: &Map<'p>,
    device: &Map<'p>,
    room: &str,
    canonical: &str,
    humidity: bool,
) -> PyResult<bool> {
    let mut labelled = false;
    for (row, key) in [
        (record, "name"),
        (attrs, "friendly_name"),
        (device, "name_by_user"),
        (device, "name"),
    ] {
        let label = field(row, key)?;
        if label.is_none() {
            continue;
        }
        let name = folded(row.py(), label.extract::<&str>()?.trim())?;
        if name.is_empty() {
            continue;
        }
        if !ambient_label(&name, room, humidity) && !ambient_label(&name, canonical, humidity) {
            return Ok(false);
        }
        // The current device name may veto a reading but never authorize one.
        // A user-assigned name supersedes the hardware's default name.
        if row.is(device) {
            break;
        }
        labelled = true;
    }
    Ok(labelled)
}

#[derive(PartialEq, Eq, PartialOrd, Ord)]
enum Source {
    Label,
    RoomSensor,
    RoomThermostat,
}

// Inventory and REST have no fenced live registry. Never admit sensors there.
#[pyfunction]
fn ha_thermostat(data: &Map<'_>, room: &str, humidity: bool) -> PyResult<Option<f64>> {
    Ok(measurement(data, None, room, humidity, false, None)?.1)
}

#[pyfunction]
fn ha_room_measurement<'p>(
    registry: &Map<'p>,
    states: &Map<'p>,
    room: &str,
    humidity: bool,
    allow_sensor: bool,
) -> PyResult<Option<f64>> {
    Ok(ha_room_reading(registry, states, room, humidity, allow_sensor)?.1)
}

#[pyfunction]
fn ha_room_reading<'p>(
    registry: &Map<'p>,
    states: &Map<'p>,
    room: &str,
    humidity: bool,
    allow_sensor: bool,
) -> PyResult<(bool, Option<f64>)> {
    measurement(registry, Some(states), room, humidity, allow_sensor, None)
}

// Only an admitted resident can request this projection. An individual
// thermostat is never evidence for a whole-house temperature.
type Bounds = (usize, f64, f64);

#[pyfunction]
fn ha_home_temperature<'p>(
    registry: &Map<'p>,
    states: &Map<'p>,
    room: &str,
) -> PyResult<(Option<f64>, Option<Bounds>)> {
    let mut bounds = Some((0, f64::INFINITY, f64::NEG_INFINITY));
    let (known, exact) = measurement(registry, Some(states), room, false, true, Some(&mut bounds))?;
    Ok((exact, bounds.filter(|b| !known && exact.is_none() && b.0 > 0)))
}

fn measurement<'p>(
    registry: &Map<'p>,
    states: Option<&Map<'p>>,
    room: &str,
    humidity: bool,
    allow_sensor: bool,
    mut bounds: Option<&mut Option<Bounds>>,
) -> PyResult<(bool, Option<f64>)> {
    let py = registry.py();
    let areas = field(registry, "areas")?;
    let (areas, aliases) = if states.is_some() {
        let aliases = PyDict::new(py);
        (index(&areas, "area_id", Some(&aliases))?, aliases)
    } else {
        let mut aliases = PyDict::new(py);
        if let Some(search) = registry.get_item("_search_aliases")? {
            if let Some(names) = search.cast::<PyDict>()?.get_item("areas")? {
                aliases = names.cast_into::<PyDict>()?;
            }
        }
        (index(&areas, "area_id", None)?, aliases)
    };
    let mut selected = None;
    let mut canonical = String::new();
    for (id, area) in &areas {
        let name = folded(py, field(area, "name")?.extract::<&str>().unwrap_or(id))?;
        let mut matched = name == room;
        if let Some(names) = aliases.get_item(id)? {
            for name in names.try_iter()? {
                matched |= folded(py, name?.extract::<&str>()?)? == room;
            }
        }
        if matched {
            if selected.replace(id.as_str()).is_some() {
                return Ok((false, None));
            }
            canonical = name;
        }
    }

    let known = selected.is_some();
    // Join the eligible states to their registry entries in one table. An
    // inventory or REST row already contains both parts of the observation.
    let mut candidates = BTreeMap::new();
    if let Some(live) = states {
        let class = if humidity { "humidity" } else { "temperature" };
        for (key, state) in live.iter() {
            let id = key.extract::<&str>()?;
            if allow_sensor && known && id.starts_with("sensor.") {
                let attrs = state.get_item("attributes")?;
                if !field(attrs.cast::<PyDict>()?, "device_class")?.eq(class)? {
                    continue;
                }
            } else if !id.starts_with("climate.") {
                continue;
            }
            let Some(row) = source::ha_source_row(&state, id, true)? else {
                return Ok((known, None));
            };
            candidates.insert(id.to_owned(), (row, None));
        }
    }
    for row in field(registry, "entities")?.try_iter()? {
        let record = row?.cast_into::<PyDict>()?;
        let key = field(&record, "entity_id")?;
        let id = key.extract::<&str>()?;
        if states.is_none() && id.starts_with("climate.") {
            let Some(state) = source::ha_source_row(record.as_any(), id, false)? else {
                return Ok((known, None));
            };
            if candidates
                .insert(id.to_owned(), (state, Some(record)))
                .is_some()
            {
                return Ok((known, None));
            }
        } else if let Some((_, entry)) = candidates.get_mut(id) {
            if entry.replace(record).is_some() {
                return Ok((known, None));
            }
        }
    }
    let devices = if states.is_some() {
        index(&field(registry, "devices")?, "id", None)?
    } else {
        Index::new()
    };
    let none = PyDict::new(py);
    let labels = [
        room.to_string(),
        format!("thermostaat {room}"),
        format!("{room} thermostaat"),
    ];
    let mut best = None;
    for (id, (row, record)) in &candidates {
        let sensor = id.starts_with("sensor.");
        let reg = record.as_ref().unwrap_or(&none);
        let device = field(reg, "device_id")?;
        let dev = if states.is_some() && !device.is_none() {
            let Some(dev) = devices.get(device.extract::<&str>()?) else {
                if let Some(range) = bounds.as_deref_mut().filter(|_| !sensor) {
                    *range = None;
                }
                continue;
            };
            dev
        } else {
            &none
        };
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
        let assigned = !area.is_empty() && selected == Some(area);
        let attrs = field(row, "attributes")?.cast_into::<PyDict>()?;
        let status = field(row, "state")?;
        let state = status.extract::<&str>().unwrap_or_default().trim();
        let available = !state.is_empty()
            && !state.eq_ignore_ascii_case("unknown")
            && !state.eq_ignore_ascii_case("unavailable");
        if let Some(range) = bounds.as_deref_mut().filter(|r| r.is_some() && !known && !sensor) {
            // Never present a partial range as complete.
            *range = range.zip(reading(&attrs, state, false, false)?).filter(|_| available)
                .map(|((n, lo, hi), value)| (n + 1, lo.min(value), hi.max(value)));
        }
        if !available {
            continue;
        }
        // A label cannot override an explicit binding to a different area.
        if !area.is_empty() && (states.is_some() || !areas.is_empty()) && !assigned {
            continue;
        }
        let source = if sensor {
            if !assigned || !ambient_sensor(reg, &attrs, dev, room, &canonical, humidity)? {
                continue;
            }
            Source::RoomSensor
        } else if assigned {
            Source::RoomThermostat
        } else {
            // A renamed thermostat can retain its original room in the ID.
            // Even a fresh REST read cannot use that ID over a current label.
            let label = first(
                py,
                &[
                    (reg, "name"),
                    (&attrs, "friendly_name"),
                    (reg, "original_name"),
                ],
                "",
            )?;
            let name = folded(py, label.extract::<&str>()?.trim())?;
            let use_id = name.is_empty() || name == id.as_str();
            if !labels.contains(&name) && !(use_id && labels.contains(&id[8..].replace('_', " "))) {
                continue;
            }
            Source::Label
        };
        if let Some(value) = reading(&attrs, state, sensor, humidity)? {
            // Equal evidence is ambiguous. A weaker label can neither
            // displace nor break a tie between explicitly bound sources.
            match &best {
                Some((prior, _)) if prior > &source => {}
                Some((prior, _)) if prior == &source => best = Some((source, None)),
                _ => best = Some((source, Some(value))),
            }
        }
    }
    Ok((known, best.and_then(|(_, value)| value)))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(ha_home_temperature, m)?)?;
    m.add_function(wrap_pyfunction!(ha_thermostat, m)?)?;
    m.add_function(wrap_pyfunction!(ha_room_reading, m)?)?;
    m.add_function(wrap_pyfunction!(ha_room_measurement, m)?)
}

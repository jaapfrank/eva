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

// Inventory and REST have no fenced live registry. Reuse the same selection,
// unit and ambiguity checks, without admitting even a named sensor here.
#[pyfunction]
fn ha_thermostat(data: &Map<'_>, room: &str, humidity: bool) -> PyResult<Option<f64>> {
    let py = data.py();
    let states = PyDict::new(py);
    for row in field(data, "entities")?.try_iter()? {
        let row = row?;
        let key = row.get_item("entity_id")?;
        let id = key.extract::<&str>()?;
        if id.starts_with("climate.") {
            if states.contains(id)? {
                return Ok(None);
            }
            states.set_item(id, row)?;
        }
    }
    let areas = PyList::empty(py);
    let lookup = Search::new(data, "")?.areas;
    for area in field(data, "areas")?.try_iter()? {
        let area = area?.cast_into::<PyDict>()?.copy()?;
        let names = lookup.get_item(field(&area, "area_id")?)?;
        area.set_item("aliases", names)?;
        areas.append(area)?;
    }
    let registry =
        row!(py, "areas" => areas, "entities" => states.values(), "devices" => PyList::empty(py));
    ha_room_measurement(&registry, &states, room, humidity, false)
}

#[pyfunction]
fn ha_room_measurement<'p>(
    registry: &Map<'p>,
    states: &Map<'p>,
    room: &str,
    humidity: bool,
    allow_sensor: bool,
) -> PyResult<Option<f64>> {
    let py = registry.py();
    let aliases = PyDict::new(py);
    let areas = index(&field(registry, "areas")?, "area_id", Some(&aliases))?;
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
                return Ok(None);
            }
            canonical = name;
        }
    }

    // Only keep references for potential readings, not a second household inventory.
    let mut candidates = Index::new();
    for (key, state) in states.iter() {
        let id = key.extract::<&str>()?;
        let sensor = id.starts_with("sensor.");
        if sensor && allow_sensor && selected.is_some() {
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
        let Some(row) = source::ha_source_row(&state, id, false)? else {
            return Ok(None);
        };
        candidates.insert(id.to_owned(), row);
    }
    let mut records = Index::new();
    for row in field(registry, "entities")?.cast::<PyList>()?.iter() {
        let record = row.cast_into::<PyDict>()?;
        let key = field(&record, "entity_id")?;
        let id = key.extract::<&str>()?;
        if candidates.contains_key(id) && records.insert(id.to_owned(), record).is_some() {
            return Ok(None);
        }
    }
    let devices = index(&field(registry, "devices")?, "id", None)?;
    let none = PyDict::new(py);
    let labels = [
        room.to_string(),
        format!("thermostaat {room}"),
        format!("{room} thermostaat"),
    ];
    let mut climate = None;
    let mut sensors = Vec::new();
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
        let assigned = !area.is_empty() && selected == Some(area);
        // A label cannot override an explicit binding to a different area.
        if !area.is_empty() && !areas.is_empty() && !assigned {
            continue;
        }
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
        if sensor {
            if !assigned
                || !(ambient_label(&name, room, humidity)
                    || ambient_label(&name, &canonical, humidity))
            {
                continue;
            }
        } else if !assigned
            && !labels.contains(&name)
            && !labels.contains(&id[8..].replace('_', " "))
        {
            continue;
        }
        let status = field(row, "state")?;
        let state = status.extract::<&str>().unwrap_or_default().trim();
        if state.is_empty()
            || state.eq_ignore_ascii_case("unknown")
            || state.eq_ignore_ascii_case("unavailable")
        {
            continue;
        }
        if let Some(value) = reading(&attrs, state, sensor, humidity)? {
            if sensor {
                sensors.push(value);
            } else if climate.replace(value).is_some() {
                return Ok(None);
            }
        }
    }
    Ok(climate.or_else(|| {
        if sensors.len() == 1 {
            sensors.pop()
        } else {
            None
        }
    }))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(ha_thermostat, m)?)?;
    m.add_function(wrap_pyfunction!(ha_room_measurement, m)?)
}

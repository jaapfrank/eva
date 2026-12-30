//! Read-only projection of devices and room summaries. No discovery, polling
//! or credentials in the projection. Unapproved display labels stay private.
use super::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, household_home_status, household_awareness);
    Ok(())
}

fn entries<'p>(state: &Obj<'p>, key: &str) -> PyResult<Vec<(String, Obj<'p>)>> {
    let source = state.get_item(key)?;
    let mut list = Vec::new();
    for (id, value) in source.cast::<PyDict>()?.iter() {
        if value.is_instance_of::<PyDict>() {
            list.push((id.extract::<String>()?, value));
        }
    }
    list.sort_unstable_by(|a, b| a.0.cmp(&b.0));
    Ok(list)
}

#[pyfunction]
fn household_home_status<'p>(
    store: &Obj<'p>,
    state: &Obj<'p>,
    metadata: &Obj<'p>,
    now: &Obj<'p>,
    subnets: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = state.py();
    let mut devices = Vec::new();
    let organs = state.get_item("organs")?;
    for (id, dev) in entries(state, "devices")? {
        let v = get(metadata, &id)?;
        let organ = get(&organs, &id)?;
        let out = dev.call_method0("copy")?;
        let available = v.is_truthy()?;
        out.set_item("has_credential", available)?;
        out.set_item("credential_kind", if available { Some(v.get_item("credential_kind")?) } else { None })?;
        for (k, key) in [
            ("organ_status", "status"),
            ("organ_type", "organ_type"),
            ("organ_summary", "last_result_summary"),
        ] {
            out.set_item(k, if organ.is_instance_of::<PyDict>() { Some(get(&organ, key)?) } else { None })?;
        }
        devices.push(out);
    }
    let builtins = py.import("builtins")?;
    let mut rooms = Vec::new();
    for (id, room) in entries(state, "rooms")? {
        let d = store.call_method1("_decay_room_unlocked", (room, now))?;
        let out = pick(&d, &["occupancy_probability", "motion_energy"])?;
        out.set_item("room_id", id)?;
        let variance = d.call_method1("get", ("signal_variance", 0.0))?;
        out.set_item(
            "signal_variance",
            builtins.call_method1("round", (builtins.call_method1("float", (variance,))?, 4))?,
        )?;
        out.set_item("active_modalities", rows(&d, "active_modalities")?)?;
        let sources = get(&d, "sources")?;
        out.set_item("sensor_count", if sources.is_truthy()? { sources.len()? } else { 0 })?;
        out.set_item("last_motion_at", get(&d, "last_motion_at")?)?;
        rooms.push(out);
    }
    let mut summaries = Vec::new();
    for (id, o) in entries(state, "organs")? {
        let out = map!(py,"device_id"=>&id,"organ_id"=>o.call_method1("get",("organ_id",format!("organ_{id}")))?,
            "last_checked_at"=>get(&o,"last_checked_at")?,"last_latency_ms"=>get(&o,"last_latency_ms")?);
        for (key, default) in [
            ("organ_type", "native_builtin"),
            ("driver_kind", ""),
            ("status", "ready"),
            ("code_sha256", ""),
            ("last_result_summary", ""),
        ] {
            out.set_item(key, o.call_method1("get", (key, default))?)?;
        }
        summaries.push(out);
    }
    Ok(map!(py,"contract"=>"EvaHomeProprioceptionStatus/v1","revision"=>revision(state)?,
        "last_scan_at"=>get(state,"last_scan_at")?,"scanned_subnets"=>subnets,"devices"=>devices,
        "rooms"=>rooms,"organs"=>summaries,"vault_entries_count"=>metadata.len()?))
}

fn short_label(py: Python<'_>, method: &str, s: &str, limit: usize) -> PyResult<String> {
    let kwargs = PyDict::new(py);
    kwargs.set_item("max_len", limit)?;
    py.import("eva.application.home_proprioception")?.getattr(method)?.call((s,), Some(&kwargs))?.extract()
}

#[pyfunction]
fn household_awareness(s: &Obj<'_>) -> PyResult<String> {
    let py = s.py();
    let (mut approved, mut pending, mut rooms) = (Vec::new(), Vec::new(), Vec::new());
    let (mut active, mut unknown) = (0, 0);
    for d in rows(s, "devices")? {
        match text(&d, "consent_status")?.as_str() {
            "approved" => {
                active += 1;
                if active > 6 {
                    continue;
                }
                let mut name = text(&d, "display_name")?;
                if name.is_empty() {
                    name = text(&d, "device_id")?;
                }
                approved.push(short_label(py, "_sanitize_lan_label", &name, 48)?);
            }
            "pending_consent" => {
                unknown += 1;
                if unknown > 4 {
                    continue;
                }
                let kind = text(&d, "kind")?;
                let tag = short_label(py, "_slugify", if kind.is_empty() { "device" } else { &kind }, 24)?;
                pending.push(format!("{tag}@{}", d.call_method1("get", ("ip", "?"))?));
            }
            _ => {}
        }
    }
    for r in rows(s, "rooms")? {
        let p = r.call_method1("get", ("occupancy_probability", 0.))?.extract::<f64>()?;
        if p >= 0.15 {
            rooms.push(format!("{} ({:.0}%)", r.get_item("room_id")?, (100. * p).round_ties_even()));
        }
        if rooms.len() == 5 {
            break;
        }
    }
    let mut parts = Vec::new();
    if active > 0 {
        parts.push(format!("Gekoppelde huisapparaten ({active}): {}.", approved.join(", ")));
    }
    if unknown > 0 {
        parts.push(format!("Nieuw op het thuisnetwerk ontdekt ({unknown}, wacht op toestemming van gezinshoofd via /koppel of dashboard): {}.",pending.join(", ")));
    }
    if !rooms.is_empty() {
        parts.push(format!("Ruimtelijk aanwezigheidsveld: {}.", rooms.join(", ")));
    }
    Ok(parts.join(" "))
}

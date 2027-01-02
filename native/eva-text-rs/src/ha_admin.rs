//! Snapshot-bound Home Assistant discovery. Only explicitly public fields leave the registry.
use super::relevance::folded;
use pyo3::{exceptions::{PyRuntimeError, PyValueError}, prelude::*};
use pyo3::types::{PyDict, PyFloat, PyInt, PyList, PyString};
use std::collections::{BTreeMap, BTreeSet};

type Obj<'p> = Bound<'p, PyAny>;
type Map<'p> = Bound<'p, PyDict>;
type Index<'p> = BTreeMap<String, Map<'p>>;
const SECTIONS: [&str; 4] = ["areas", "devices", "entities", "automations"];

macro_rules! row {
    ($py:expr, $($k:literal => $v:expr),+ $(,)?) => {{
        let d = PyDict::new($py);
        $(d.set_item(pyo3::intern!($py, $k), $v)?;)+
        d
    }};
}

mod ambient;
mod source;

fn field<'p>(d: &Map<'p>, k: &str) -> PyResult<Obj<'p>> {
    Ok(d.get_item(k)?.unwrap_or_else(|| d.py().None().into_bound(d.py())))
}

fn first<'p>(py: Python<'p>, choices: &[(&Map<'p>, &str)], default: &str) -> PyResult<Obj<'p>> {
    for (d, key) in choices {
        if let Some(v) = d.get_item(key)? {
            if v.is_truthy()? { return Ok(v); }
        }
    }
    Ok(PyString::new(py, default).into_any())
}

fn index<'p>(rows: &Obj<'p>, key: &str, aliases: Option<&Map<'p>>) -> PyResult<Index<'p>> {
    let mut out = Index::new();
    for row in rows.cast::<PyList>()?.iter() {
        let row = row.cast_into::<PyDict>()?;
        let id = field(&row, key)?.extract::<String>().ok().filter(|s| !s.is_empty())
            .ok_or_else(|| PyRuntimeError::new_err("Home Assistant inventory identity is invalid"))?;
        if let (Some(dst), Some(names)) = (aliases, row.get_item("aliases")?) {
            if let Ok(names) = names.cast::<PyList>() {
                let names: Vec<_> = names.iter().filter(|x| x.extract::<&str>().is_ok_and(|s| !s.is_empty())).collect();
                if !names.is_empty() { dst.set_item(&id, names)?; }
            }
        }
        if out.insert(id, row).is_some() {
            return Err(PyRuntimeError::new_err("Home Assistant inventory identity is invalid"));
        }
    }
    Ok(out)
}

fn valid_member(id: &Obj<'_>) -> bool {
    let Ok(s) = id.extract::<&str>() else { return false };
    s.len() <= 255 && s.split_once('.').is_some_and(|(d, name)| {
        matches!(d, "light" | "switch") && !name.is_empty() && name.bytes().all(identifier_byte)
    })
}

fn comfort<'p>(attrs: &Map<'p>, domain: &str) -> PyResult<Map<'p>> {
    let result = PyDict::new(attrs.py());
    let restored = domain == "climate" && ambient::restored(attrs)?;
    for (key, v) in attrs.iter() {
        let name = key.extract::<&str>().unwrap_or_default();
        if restored && matches!(name, "current_temperature" | "current_humidity") {
            continue;
        }
        if domain == "climate" && matches!(name, "temperature_unit" | "unit_of_measurement") {
            // Only an absent declaration can default to Celsius. A malformed
            // declaration stays present as null without exposing arbitrary data.
            let unit = v.extract::<&str>().ok().filter(|s| s.chars().count() <= 80);
            result.set_item(key, unit)?;
        } else if matches!(name, "current_temperature" | "temperature" | "target_temp_high"
            | "target_temp_low" | "current_humidity" | "hvac_action" | "unit_of_measurement")
            && ((v.is_instance_of::<PyString>() && v.len()? <= 80)
                || ((v.is_exact_instance_of::<PyInt>() || v.is_exact_instance_of::<PyFloat>())
                    && v.extract::<f64>()?.is_finite())) {
            result.set_item(key, v)?;
        }
    }
    // Never truncate or filter a group into false membership.
    if matches!(domain, "light" | "switch") {
        if let Ok(ids) = field(attrs, "entity_id")?.cast_into::<PyList>() {
            if ids.len() <= 50 && ids.iter().all(|id| valid_member(&id)) {
                result.set_item("entity_id", ids.get_slice(0, ids.len()))?;
            }
        }
    }
    Ok(result)
}

#[pyfunction]
fn ha_inventory<'p>(areas: &Obj<'p>, devices: &Obj<'p>, entities: &Obj<'p>, states: &Obj<'p>,
                    captured_at: &str) -> PyResult<Map<'p>> {
    let py = areas.py();
    let inputs = [areas, devices, entities, states];
    if inputs.iter().any(|r| !r.is_instance_of::<PyList>()) {
        return Err(PyRuntimeError::new_err("Home Assistant household inventory is invalid"));
    }
    for rows in inputs {
        if rows.cast::<PyList>()?.iter().any(|r| !r.is_instance_of::<PyDict>()) {
            return Err(PyRuntimeError::new_err("Home Assistant household inventory row is invalid"));
        }
    }
    let area_aliases = PyDict::new(py);
    let entity_aliases = PyDict::new(py);
    let areas = index(areas, "area_id", Some(&area_aliases))?;
    let devices = index(devices, "id", None)?;
    let registry = index(entities, "entity_id", Some(&entity_aliases))?;
    let states = index(states, "entity_id", None)?;
    let empty = PyDict::new(py);
    let items = PyList::empty(py);
    let automations = PyList::empty(py);
    // Domain values are provider data. Share them within this observation only.
    let mut counts = BTreeMap::new();
    for id in registry.keys().chain(states.keys()).collect::<BTreeSet<_>>() {
        let reg = registry.get(id).unwrap_or(&empty);
        let state = states.get(id).unwrap_or(&empty);
        let attrs = state.get_item("attributes")?.unwrap_or_else(|| empty.clone().into_any())
            .cast_into::<PyDict>().map_err(|_| PyRuntimeError::new_err("Home Assistant state attributes are invalid"))?;
        let (domain, _) = id.split_once('.').ok_or_else(|| PyRuntimeError::new_err("Home Assistant entity identity is invalid"))?;
        let (domain_name, count) = counts.entry(domain).or_insert_with(|| (PyString::new(py, domain), 0usize));
        *count += 1;
        let device = field(reg, "device_id")?;
        let mut area = field(reg, "area_id")?;
        device.hash()?;
        if !area.is_truthy()? {
            let item = device.extract::<&str>().ok().and_then(|d| devices.get(d)).unwrap_or(&empty);
            area = field(item, "area_id")?;
        }
        let class = field(&attrs, "device_class")?;
        let entry = row!(py,
            "entity_id" => id, "name" => first(py, &[(reg, "name"), (&attrs, "friendly_name"), (reg, "original_name")], id)?,
            "domain" => &*domain_name, "device_id" => device, "area_id" => area,
            "registered" => registry.contains_key(id), "has_state" => states.contains_key(id),
            "disabled" => !field(reg, "disabled_by")?.is_none(), "entity_category" => field(reg, "entity_category")?,
            "device_class" => &class);
        let group = matches!(domain, "light" | "switch");
        if domain == "sensor" { class.hash()?; }
        if group || domain == "climate" || (domain == "sensor" && matches!(class.extract::<&str>(), Ok("temperature" | "humidity"))) {
            entry.set_item(pyo3::intern!(py, "state"), field(state, "state")?)?;
            entry.set_item(pyo3::intern!(py, "attributes"), comfort(&attrs, domain)?)?;
        }
        if domain == "automation" {
            let automation = entry.copy()?;
            let aid = field(&attrs, "id")?;
            automation.set_item("automation_id", aid.extract::<&str>().ok().filter(|s| !s.is_empty()))?;
            let status = field(state, "state")?;
            status.hash()?;
            automation.set_item("state", status.extract::<&str>().ok().filter(|s| matches!(*s, "on" | "off" | "unavailable" | "unknown")))?;
            automation.set_item("configuration_read", false)?;
            automations.append(automation)?;
        }
        items.append(entry)?;
    }
    let zones = PyList::empty(py);
    for (id, area) in areas {
        let name = area.get_item("name")?.unwrap_or_else(|| PyString::new(py, &id).into_any());
        zones.append(row!(py, "area_id" => id, "name" => name))?;
    }
    let equipment = PyList::empty(py);
    for (id, d) in devices {
        equipment.append(row!(py, "device_id" => &id, "name" => first(py, &[(&d,"name_by_user"), (&d,"name")], &id)?,
                                  "area_id" => field(&d, "area_id")?))?;
    }
    let result = PyDict::new(py);
    if !entity_aliases.is_empty() || !area_aliases.is_empty() {
        result.set_item("_search_aliases", row!(py, "entities" => entity_aliases, "areas" => area_aliases))?;
    }
    result.set_item("captured_at", captured_at)?;
    result.set_item("areas", zones)?;
    result.set_item("devices", equipment)?;
    result.set_item("entities", items)?;
    result.set_item("automations", automations)?;
    let domains = PyDict::new(py);
    for (domain, count) in counts.into_values() { domains.set_item(domain, count)?; }
    result.set_item("domain_counts", domains)?;
    result.set_item("coverage", row!(py, "registry_and_state_entities" => true, "automation_configurations" => false,
        "omitted" => vec!["state values except automation status", "raw state attributes", "device connections and identifiers", "integration credentials and configuration"]))?;
    Ok(result)
}

fn identifier_byte(c: u8) -> bool { c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_' }
fn identifier(s: &str) -> bool {
    s.len() <= 64 && s.as_bytes().first().is_some_and(u8::is_ascii_lowercase) && s.bytes().all(identifier_byte)
}
fn invalid(reason: &'static str) -> PyErr { PyValueError::new_err(reason) }

#[pyfunction]
fn ha_inventory_query(section: &str, query: &Obj<'_>) -> PyResult<String> {
    let bad = || invalid("Home Assistant inventory query is invalid");
    if !query.is_instance_of::<PyString>() || query.len()? > 200 { return Err(bad()); }
    let text = query.call_method0("strip")?.extract::<String>()?;
    if section != "entities" && !text.is_empty() { return Err(bad()); }
    Ok(text)
}

struct Selection {
    section: String, area: String, offset: usize, snapshot: String, domain: String, query: String,
    fields: Vec<String>, limit: usize,
}

fn shape(args: &Map<'_>, page: bool) -> PyResult<(Vec<String>,usize)> {
    let bad = || invalid("Home Assistant inventory fields or page size is invalid");
    let limit = match args.get_item("limit")? {
        Some(n) if n.is_exact_instance_of::<PyInt>() => n.extract::<usize>().map_err(|_| bad())?,
        Some(_) => return Err(bad()), None => 50,
    };
    let fields = field(args,"fields")?;
    let fields = if fields.is_none() { Vec::new() } else {
        let list = fields.cast::<PyList>().map_err(|_| bad())?;
        if list.len() > 16 { return Err(bad()); }
        list.extract::<Vec<String>>().map_err(|_| bad())?
    };
    if !(1..=200).contains(&limit) || (!page && (!fields.is_empty() || limit != 50))
        || fields.iter().any(|s| !identifier(s)) || fields.iter().collect::<BTreeSet<_>>().len() != fields.len() {
        return Err(bad());
    }
    Ok((fields, limit))
}

fn selection(args: &Map<'_>, tool: bool) -> PyResult<Selection> {
    let required = ["section", "area_id", "offset", "snapshot_sha256", "automation_ids"];
    if tool && (!required.iter().all(|key| args.contains(*key).unwrap_or(false))
        || args.iter().any(|(k,_)| !k.extract::<&str>().is_ok_and(|s| required.contains(&s) ||
            matches!(s,"domain"|"fields"|"limit"|"query")))) {
        return Err(invalid("household inventory arguments differ"));
    }
    let section_obj = field(args, "section")?;
    section_obj.hash()?;
    let section = section_obj.extract::<String>().unwrap_or_default();
    let name = section.as_str();
    let details = matches!(name, "automation_details" | "automation_configurations");
    let page = SECTIONS.contains(&name);
    let query = || match args.get_item("query")? {
        Some(q) => ha_inventory_query(name, &q), None => Ok(String::new()),
    };
    // A direct page validates its shape first. Tool errors must identify
    // invalid bindings before malformed query or field arguments.
    let validated = if tool { None } else {
        let (fields, limit) = shape(args,page)?;
        Some((fields, limit, query()?))
    };
    if !page && name != "overview" && !(tool && details) {
        return Err(invalid(if tool {"household inventory section is invalid"} else {"Home Assistant inventory selection is invalid"}));
    }
    let offset = field(args, "offset")?;
    if !offset.is_exact_instance_of::<PyInt>() || offset.lt(0)? {
        return Err(invalid(if tool {"household inventory offset is invalid"} else {"Home Assistant inventory selection is invalid"}));
    }
    let offset = offset.extract::<usize>().unwrap_or(usize::MAX);
    let scope = |k| field(args,k)?.extract::<String>().map_err(|_| invalid(if tool {
        "household inventory scope is invalid"
    } else {"Home Assistant inventory scope is invalid"}));
    let area = scope("area_id")?;
    let snapshot = scope("snapshot_sha256")?;
    let ids = field(args, "automation_ids")?;
    if tool && !ids.cast::<PyList>().is_ok_and(|seq| seq.len() <= 8 && seq.iter().all(|v| v.extract::<&str>().is_ok_and(|s| !s.is_empty()))) {
        return Err(invalid("household automation identifiers are invalid"));
    }
    let domain_error = || invalid(if tool {"household entity domain filter is invalid"} else {"Home Assistant entity domain filter is invalid"});
    let domain = match args.get_item("domain")? {
        Some(d) => d.extract::<String>().map_err(|_| domain_error())?, None => String::new(),
    };
    if !domain.is_empty() && (name != "entities" || !identifier(&domain)) { return Err(domain_error()); }
    let (fields, limit, query) = match validated {
        Some(values) => values,
        None => {
            let query = query()?;
            let (fields, limit) = shape(args,page)?;
            (fields, limit, query)
        }
    };
    if tool && (details != ids.is_truthy()? || (details && offset != 0)) {
        return Err(invalid("household automation selection is invalid"));
    }
    if !tool && name == "overview" && (offset != 0 || !area.is_empty()) {
        return Err(invalid("Home Assistant overview cannot have a page or area filter"));
    }
    Ok(Selection {section,area,offset,snapshot,domain,query,fields,limit})
}

#[pyfunction]
fn ha_inventory_validate(args: &Map<'_>) -> PyResult<()> { selection(args,true).map(drop) }

// Build the search lookup only when a query needs it. Never return private aliases.
struct Search<'p> { names: Map<'p>, entities: Map<'p>, areas: Map<'p>, needle: String }

impl<'p> Search<'p> {
    fn new(inventory: &Map<'p>, query: &str) -> PyResult<Self> {
        let py = inventory.py();
        let names = PyDict::new(py);
        let empty = PyDict::new(py);
        let aliases = |d: &Map<'p>, key: &str| -> PyResult<Map<'p>> {
            Ok(d.get_item(key)?.unwrap_or_else(|| empty.clone().into_any()).cast_into::<PyDict>()?)
        };
        let lookup = aliases(inventory,"_search_aliases")?;
        for zone in field(inventory, "areas")?.try_iter()? {
            let zone = zone?.cast_into::<PyDict>()?;
            names.set_item(field(&zone,"area_id")?,field(&zone,"name")?)?;
        }
        Ok(Self {names,entities: aliases(&lookup,"entities")?,areas: aliases(&lookup,"areas")?,needle: folded(py,query)?})
    }

    fn matches(&self, item: &Map<'p>) -> PyResult<bool> {
        let id = field(item,"entity_id")?;
        if let Some(exact) = self.needle.strip_prefix("entity_id=") { return id.eq(exact); }
        let area = field(item,"area_id")?;
        let contains = |v: &Obj<'p>| -> PyResult<bool> {
            let Ok(s) = v.extract::<&str>() else { return Ok(false); };
            Ok(folded(item.py(),s)?.contains(&self.needle))
        };
        if contains(&id)? || contains(&field(item,"name")?)? { return Ok(true); }
        if let Some(name) = self.names.get_item(&area)? {
            if contains(&name)? { return Ok(true); }
        }
        for (aliases,key) in [(&self.entities,id),(&self.areas,area)] {
            if let Some(names) = aliases.get_item(key)? {
                for alias in names.try_iter()? { if contains(&alias?)? { return Ok(true); } }
            }
        }
        Ok(false)
    }
}

#[pyfunction]
fn ha_inventory_page<'p>(inventory: &Map<'p>, args: &Map<'p>, digest_fn: &Obj<'p>,
                         verified_digest: &Obj<'p>) -> PyResult<Option<Map<'p>>> {
    let py = inventory.py();
    let Selection {section,area,offset,snapshot,domain,query,fields,limit} = selection(args,false)?;
    let digest = if verified_digest.is_none() { digest_fn.call1((inventory,))? } else { verified_digest.clone() };
    if !snapshot.is_empty() && !digest.eq(snapshot)? { return Ok(None); }
    if !area.is_empty() {
        let mut found = false;
        for zone in field(inventory,"areas")?.try_iter()? {
            if zone?.get_item("area_id")?.eq(&area)? { found = true; break; }
        }
        if !found { return Err(invalid("Home Assistant inventory area is unknown")); }
    }
    let result = row!(py,"section" => &section,"area_id" => &area,"offset" => field(args,"offset")?,
        "snapshot_sha256" => digest,"captured_at" => field(inventory,"captured_at")?,"coverage" => field(inventory,"coverage")?);
    if section == "overview" {
        let counts = PyDict::new(py);
        for k in SECTIONS { counts.set_item(k,field(inventory,k)?.len()?)?; }
        result.set_item("counts",counts)?;
        result.set_item("domain_counts",field(inventory,"domain_counts")?)?;
        result.set_item("next_sections",vec!["areas","automations"])?;
        return Ok(Some(result));
    }
    if !domain.is_empty() { result.set_item("domain",&domain)?; }
    let search = if query.is_empty() { None } else {
        result.set_item("query",&query)?;
        Some(Search::new(inventory,&query)?)
    };
    let page = PyList::empty(py);
    let mut total = 0;
    let mut absent = fields.iter().map(String::as_str).collect::<BTreeSet<_>>();
    // One pass over matching rows, including those outside the requested page.
    for item in field(inventory,&section)?.try_iter()? {
        let item = item?.cast_into::<PyDict>()?;
        if !area.is_empty() && !field(&item,"area_id")?.eq(&area)? { continue; }
        if !domain.is_empty() && !field(&item,"domain")?.eq(&domain)? { continue; }
        if let Some(s) = &search { if !s.matches(&item)? {continue;} }
        if !absent.is_empty() {
            for k in &fields { if item.contains(k)? {absent.remove(k.as_str());} }
        }
        if total >= offset && page.len() < limit {
            if fields.is_empty() { page.append(item)?; }
            else {
                let projected = PyDict::new(py);
                for k in &fields { if let Some(v) = item.get_item(k)? { projected.set_item(k,v)?; } }
                page.append(projected)?;
            }
        }
        total += 1;
    }
    if !fields.is_empty() {
        result.set_item("selected_fields",&fields)?;
        result.set_item("absent_fields",absent.into_iter().collect::<Vec<_>>())?;
    }
    if limit != 50 { result.set_item("page_size", limit)?; }
    let next = offset.saturating_add(page.len());
    result.set_item("items",page)?;
    result.set_item("total",total)?;
    result.set_item("has_more",next < total)?;
    result.set_item("next_offset",(next < total).then_some(next))?;
    Ok(Some(result))
}

// Configuration text stays in Python's lossless transport encoder. Only a
// bounded, typed subset is exposed by the summary route.
#[derive(Default)]
struct Omissions { count: usize, paths: Vec<String> }

impl Omissions {
    fn omit(&mut self, path: String) {
        self.count += 1;
        if self.paths.len() < 50 { self.paths.push(path); }
    }

    fn project<'p>(&mut self, value: &Obj<'p>, path: &str, depth: u8) -> PyResult<Obj<'p>> {
        let py = value.py();
        if depth > 32 {
            self.omit(format!("{path}:depth"));
        } else if let Ok(map) = value.cast::<PyDict>() {
            let out = PyDict::new(py);
            for (key,child) in map.iter() {
                let name = key.extract::<&str>().unwrap_or_default();
                if matches!(name, "id" | "alias" | "mode" | "max" | "enabled" | "initial_state" | "trigger" |
                    "triggers" | "platform" | "entity_id" | "device_id" | "area_id" | "from" | "to" |
                    "above" | "below" | "for" | "at" | "weekday" | "event" | "condition" |
                    "conditions" | "state" | "attribute" | "action" | "actions" | "service" | "target" |
                    "if" | "then" | "else" | "wait_for_trigger" | "continue_on_timeout" | "subtype" | "domain" |
                    "type" | "delay" | "timeout" | "sequence" | "choose" | "default" | "repeat" |
                    "until" | "while" | "count" | "hours" | "minutes" | "seconds" | "milliseconds" |
                    "before" | "after" | "sunrise" | "sunset" | "offset") {
                    out.set_item(&key, self.project(&child, &format!("{path}.{name}"), depth+1)?)?;
                } else {
                    let label = key.str()?.to_str()?.chars().take(80).collect::<String>();
                    self.omit(format!("{path}.{label}"));
                }
            }
            return Ok(out.into_any());
        } else if let Ok(list) = value.cast::<PyList>() {
            if list.len() > 50 { self.omit(format!("{path}:remaining_items")); }
            let out = PyList::empty(py);
            let child_path = format!("{path}[]");
            for child in list.iter().take(50) { out.append(self.project(&child,&child_path,depth+1)?)?; }
            return Ok(out.into_any());
        } else if let Ok(s) = value.extract::<&str>() {
            if value.len()? <= 2000 && !s.contains("{{") && !s.contains("{%") { return Ok(value.clone()); }
            self.omit(format!("{path}:template_or_long_text"));
        } else if value.is_none() || value.is_instance_of::<PyInt>() || value.is_instance_of::<PyFloat>() {
            return Ok(value.clone());
        } else { self.omit(format!("{path}:unsupported_value")); }
        Ok(py.None().into_bound(py))
    }
}

#[pyfunction]
fn ha_automation_summary<'p>(config: &Obj<'p>, automation_id: &str) -> PyResult<Map<'p>> {
    let py = config.py();
    let mut omissions = Omissions::default();
    let projected = omissions.project(config,"configuration",0)?;
    let coverage = row!(py,"complete" => omissions.count == 0,"omitted_count" => omissions.count,
                           "omitted_paths" => omissions.paths);
    Ok(row!(py, "automation_id" => automation_id, "configuration_read" => true,
        "configuration" => projected, "coverage" => coverage,
        "guidance" => "Weggelaten servicegegevens, templates en blueprints zijn niet beoordeeld. Trek daarover geen conclusies alsof de volledige automatisering gelezen is."))
}

#[pyfunction]
fn ha_automation_selection(ids: &Obj<'_>, inventory: &Obj<'_>, area: &str) -> PyResult<()> {
    let bad = || invalid("Home Assistant automation selection is invalid");
    if !(1..=8).contains(&ids.len()?) { return Err(bad()); }
    let mut needed = BTreeSet::new();
    for id in ids.try_iter()? {
        let key = id?.extract::<String>().map_err(|_| bad())?;
        if key.is_empty() || !needed.insert(key) { return Err(bad()); }
    }
    if !inventory.is_none() {
        for entry in inventory.get_item("automations")?.try_iter()? {
            let entry = entry?;
            if !area.is_empty() && !entry.get_item("area_id")?.eq(area)? { continue; }
            if let Ok(id) = entry.get_item("automation_id")?.extract::<&str>() { needed.remove(id); }
        }
        if !needed.is_empty() { return Err(invalid("Home Assistant automation is not in the current inventory")); }
    }
    Ok(())
}

#[pyfunction]
fn ha_automation_results<'p>(rows: &Bound<'p,PyList>, full: bool) -> PyResult<Map<'p>> {
    let py = rows.py();
    let mut remaining = 40_000;
    let mut count = 0usize;
    for row in rows.iter() {
        let row = row.cast_into::<PyDict>()?;
        count += usize::from(field(&row,"configuration_read")?.is_truthy()?);
        if !full { continue; }
        if let Some(text) = row.get_item("configuration_json")? {
            if let Some(left) = usize::checked_sub(remaining, text.len()?) { remaining = left; }
            else {
                row.del_item("configuration_json")?;
                row.set_item("coverage",row!(py,"complete" => false))?;
                row.set_item("reason","configuration_output_limit")?;
                row.set_item("guidance","Read fewer selected configurations or use the general API with response_pointer; content was not returned.")?;
            }
        }
    }
    Ok(row!(py,"automations" => rows, "requested" => rows.len(), "configurations_read" => count))
}

// runtime.env is a settings file, never a shell program. Keep the different
// duplicate-key rules of the installer and the read-only service loaders.
#[pyfunction]
fn runtime_settings<'p>(py: Python<'p>, raw: &str, mode: &str) -> PyResult<Map<'p>> {
    let values = PyDict::new(py);
    let ha = matches!(mode, "ha" | "camera");
    if !ha && !matches!(mode, "installer" | "service") {
        return Err(PyValueError::new_err("unknown runtime settings reader"));
    }
    for line in raw.lines() {
        let line = line.trim();
        if line.starts_with('#') { continue; }
        let Some((key, value)) = line.split_once('=') else { continue; };
        let key = if mode == "ha" {key} else {key.trim()};
        if ha && !matches!(key, "EVA_HOME_ASSISTANT_URL" | "EVA_HOME_ASSISTANT_TOKEN_FILE") {
            continue;
        }
        let value = value.trim();
        let value = if ha {
            let v = value.trim_matches('"').trim_matches('\'');
            if key.ends_with("_URL") {v.trim_end_matches('/')} else {v}
        } else if mode == "service" && value.len() >= 2 && value.starts_with(['"', '\''])
            && value.as_bytes().first() == value.as_bytes().last() {
            &value[1..value.len()-1]
        } else { value };
        if (mode == "installer" || !values.contains(key)?) && (!ha || !value.is_empty()) {
            values.set_item(key, value)?;
        }
    }
    Ok(values)
}

pub(super) fn register(m: &Bound<'_,PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(runtime_settings, m)?)?;
    ambient::register(m)?;
    source::register(m)?;
    m.add_function(wrap_pyfunction!(ha_inventory,m)?)?;
    m.add_function(wrap_pyfunction!(ha_inventory_query,m)?)?;
    m.add_function(wrap_pyfunction!(ha_inventory_validate,m)?)?;
    m.add_function(wrap_pyfunction!(ha_inventory_page,m)?)?;
    m.add_function(wrap_pyfunction!(ha_automation_summary,m)?)?;
    m.add_function(wrap_pyfunction!(ha_automation_selection,m)?)?;
    m.add_function(wrap_pyfunction!(ha_automation_results,m)?)
}

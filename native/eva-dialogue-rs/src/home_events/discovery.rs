//! Validate the advertised service and its fields before reading any states.
//! Return a unique nominated target or evidence for clarification, never dispatch.
use super::*;

#[pyfunction]
fn ha_service_path(args: &Obj<'_>, body: &Obj<'_>) -> PyResult<Option<(String, String)>> {
    if !args.get_item("transport")?.eq("rest")?
        || !args.get_item("method")?.eq("POST")?
        || !body.is_instance_of::<PyDict>()
    {
        return Ok(None);
    }
    for k in ["entity_id", "target", "area_id", "device_id", "floor_id", "label_id"] {
        if body.contains(k)? {
            return Ok(None);
        }
    }
    let parsed = args.py().import("urllib.parse")?.call_method1("urlsplit", (args.get_item("path")?,))?;
    if !parsed.getattr("query")?.eq("return_response")?
        || parsed.getattr("scheme")?.is_truthy()?
        || parsed.getattr("netloc")?.is_truthy()?
        || parsed.getattr("fragment")?.is_truthy()?
    {
        return Ok(None);
    }
    let path = parsed.getattr("path")?;
    let Some((d, s)) = path.extract::<&str>()?.strip_prefix("/api/services/").and_then(|s| s.split_once('/'))
    else {
        return Ok(None);
    };
    Ok((domain(d) && domain(s)).then(|| (d.into(), s.into())))
}
fn multiple<'p>(value: Obj<'p>, many: bool) -> Option<Vec<Obj<'p>>> {
    if many {
        Some(value.cast::<PyList>().ok()?.iter().collect())
    } else {
        Some(vec![value])
    }
}
fn selectors<'p>(definition: &Obj<'p>) -> PyResult<Option<HashMap<String, Vec<Obj<'p>>>>> {
    let target = get(definition, "target")?;
    if !keys(&target, &["entity"])? {
        return Ok(None);
    }
    let entries = target.get_item("entity")?;
    if !entries.is_instance_of::<PyList>() || !(1..=16).contains(&entries.len()?) {
        return Ok(None);
    }
    let mut groups: HashMap<String, Vec<Obj<'p>>> = HashMap::new();
    for entry in entries.try_iter()? {
        let entry = entry?;
        if !keys(&entry, &["domain"])? && !keys(&entry, &["domain", "supported_features"])? {
            return Ok(None);
        }
        let raw = entry.get_item("domain")?;
        let plural = !raw.is_instance_of::<PyString>();
        let Some(domains) = multiple(raw, plural) else { return Ok(None) };
        if domains.is_empty() {
            return Ok(None);
        }
        let masks = get(&entry, "supported_features")?;
        if !masks.is_none() {
            if !masks.is_instance_of::<PyList>() || !masks.is_truthy()? {
                return Ok(None);
            }
            for mask in masks.try_iter()? {
                let mask = mask?;
                if !mask.is_exact_instance_of::<PyInt>() || mask.le(0)? {
                    return Ok(None);
                }
            }
        }
        for item in domains {
            let Ok(key) = item.extract::<&str>() else { return Ok(None) };
            if !domain(key) {
                return Ok(None);
            }
            groups.entry(key.into()).or_default().push(masks.clone());
        }
    }
    Ok(Some(groups))
}
fn feature_match(masks: &[Obj<'_>], attributes: &Obj<'_>) -> PyResult<bool> {
    for alternatives in masks {
        if alternatives.is_none() {
            return Ok(true);
        }
        let actual = field(attributes, "supported_features")?;
        if !actual.is_exact_instance_of::<PyInt>() {
            continue;
        }
        for mask in alternatives.try_iter()? {
            let mask = mask?;
            if actual.call_method1("__and__", (&mask,))?.eq(mask)? {
                return Ok(true);
            }
        }
    }
    Ok(false)
}
fn verify_fields(fields: &Obj<'_>, body: &Obj<'_>) -> PyResult<Option<&'static str>> {
    if !fields.is_instance_of::<PyDict>() {
        return Ok(Some("service_fields_differ"));
    }
    for key in body.try_iter()? {
        if !fields.contains(key?)? {
            return Ok(Some("service_fields_differ"));
        }
    }
    for (key, spec) in fields.cast::<PyDict>()?.iter() {
        if !spec.is_instance_of::<PyDict>() {
            return Ok(Some("unsupported_service_fields"));
        }
        if !body.contains(&key)? {
            if flag(&spec, "required")? {
                return Ok(Some("required_service_field_missing"));
            }
            continue;
        }
        let select = field(&get(&spec, "selector")?, "select")?;
        if !select.is_instance_of::<PyDict>() || flag(&select, "custom_value")? {
            continue;
        }
        let options = get(&select, "options")?;
        if !options.is_instance_of::<PyList>() {
            return Ok(Some("unsupported_service_fields"));
        }
        let allowed = PyList::empty(body.py());
        for v in options.try_iter()? {
            let v = v?;
            allowed.append(if v.is_instance_of::<PyDict>() { get(&v, "value")? } else { v })?;
        }
        let Some(items) = multiple(body.get_item(&key)?, flag(&select, "multiple")?) else {
            return Ok(Some("service_field_value_invalid"));
        };
        for item in items {
            if !allowed.contains(item)? {
                return Ok(Some("service_field_value_invalid"));
            }
        }
    }
    Ok(None)
}
#[pyfunction]
fn ha_service_validate<'p>(
    definition: &Obj<'p>,
    body: &Obj<'p>,
) -> PyResult<(Option<&'static str>, Obj<'p>)> {
    let py = body.py();
    if !field(definition, "response")?.eq(row!(py,"optional"=>false))? {
        return Ok((Some("mandatory_response_service_unavailable"), none(py)));
    }
    let Some(groups) = selectors(definition)? else {
        return Ok((Some("unsupported_service_target"), none(py)));
    };
    let error = verify_fields(&get(definition, "fields")?, body)?;
    Ok((error, groups.into_pyobject(py)?.into_any()))
}
#[pyfunction]
fn ha_service_target<'p>(
    states: &Obj<'p>,
    groups: HashMap<String, Vec<Obj<'p>>>,
    query: &str,
) -> PyResult<(Option<&'static str>, Map<'p>)> {
    let py = states.py();
    if !states.is_instance_of::<PyList>() || states.len()? > 20000 {
        return Err(fail("Home Assistant state discovery is invalid"));
    }
    let mut seen = HashSet::with_capacity(states.len()?);
    let mut count = 0usize;
    let mut first = None;
    let candidates = PyList::empty(py);
    for row in states.try_iter()? {
        let row = row?;
        let identifier = text(&row, "entity_id")?;
        let Ok(id) = identifier.extract::<&str>() else {
            return Err(fail("Home Assistant state identity is invalid"));
        };
        if !seen.insert(id.to_owned()) {
            return Err(fail("Home Assistant state identity is duplicated"));
        }
        let (d, short) = id.split_once('.').unwrap_or((id, ""));
        let Some(features) = groups.get(d) else { continue };
        let attrs = get(&row, "attributes")?;
        if !feature_match(features, &attrs)? {
            continue;
        }
        let name = val(&attrs, "friendly_name")?;
        if query != "*"
            && !identifier.call_method0("casefold")?.eq(query)?
            && !PyString::new(py, short).call_method0("casefold")?.eq(query)?
            && !PyString::new(py, &name).call_method0("casefold")?.eq(query)?
        {
            continue;
        }
        count += 1;
        if count <= 8 {
            let details = row!(py,"entity_id"=>identifier,"name"=>name);
            candidates.append(&details)?;
            if count == 1 {
                first = Some((row, details));
            }
        }
    }
    if count != 1 {
        return Ok((
            Some("target_absent_or_ambiguous"),
            row!(py,"candidate_count"=>count,"candidates"=>candidates),
        ));
    }
    let (row, details) = first.ok_or_else(|| fail("Home Assistant state identity is invalid"))?;
    let state = get(&row, "state")?;
    let unavailable = state.is_none() || state.eq("unknown")? || state.eq("unavailable")?;
    Ok((unavailable.then_some("target_unavailable"), details))
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    exports!(m, ha_service_path, ha_service_validate, ha_service_target)
}

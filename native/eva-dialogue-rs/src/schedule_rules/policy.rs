//! Validate a fresh mandate without retaining any authority across calls.
use super::*;
use std::collections::HashSet;
const PG: &str = "eva.adapters.postgres.initiative_execution";
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, mandate_profile, mandate_patterns, mandate_validate, mandate_repair_profile, mandate_recovery)
}
pub(super) fn denied(py: Python<'_>, message: &str) -> PyErr {
    match py.import(PG).and_then(|module| module.getattr("InitiativeMandateDenied")) {
        Ok(class) => custom(&class, message),
        Err(e) => e,
    }
}
pub(super) fn valid_hash(obj: &Obj<'_>) -> bool {
    obj.extract::<String>().is_ok_and(|s| digest(&s))
}
fn contains_only(d: &Dict<'_>, required: &[&str], optional: &[&str]) -> PyResult<bool> {
    for name in required {
        if !d.contains(*name)? {
            return Ok(false);
        }
    }
    for (key, _) in d.iter() {
        let Ok(name) = key.extract::<String>() else {
            return Ok(false);
        };
        if !required.contains(&name.as_str()) && !optional.contains(&name.as_str()) {
            return Ok(false);
        }
    }
    Ok(true)
}

// Check the supported constraint subset and public-input selection in the
// same traversal. A constant or enumeration fixes its entire subtree.
fn schema(node: &Obj<'_>, depth: usize) -> PyResult<bool> {
    let py = node.py();
    let bad = || denied(py, "unsupported capability schema constraint");
    if depth > 256 {
        return Err(bad());
    }
    let d = node.cast::<PyDict>().map_err(|_| bad())?;
    let kind = get(node, "type")?.extract::<String>().map_err(|_| bad())?;
    let options: &[&str] = match kind.as_str() {
        "object" => &["properties", "required", "additionalProperties"],
        "array" => &["items", "minItems", "maxItems"],
        "string" => &["minLength", "maxLength", "pattern"],
        "integer" | "number" => &["minimum", "maximum"],
        "boolean" | "null" => &[],
        _ => return Err(bad()),
    };
    for (key, _) in d.iter() {
        let key = key.extract::<String>().map_err(|_| bad())?;
        if !matches!(key.as_str(), "type" | "const" | "enum") && !options.contains(&key.as_str()) {
            return Err(bad());
        }
    }
    let mut fixed = false;
    if kind == "object" {
        let bad = || denied(py, "capability object boundary is invalid");
        let props = get(node, "properties")?;
        let props = props.cast::<PyDict>().map_err(|_| bad())?;
        let names = get(node, "required")?;
        let names = names.cast::<PyList>().map_err(|_| bad())?;
        if !get(node, "additionalProperties")?.is(PyBool::new(py, false)) {
            return Err(bad());
        }
        for name in names.iter() {
            if !name.is_instance_of::<PyString>() || !props.contains(name)? {
                return Err(bad());
            }
        }
        fixed = true;
        for (_, child) in props.iter() {
            fixed &= schema(&child, depth + 1)?;
        }
    } else if kind == "array" {
        fixed = schema(&get(node, "items")?, depth + 1)? && d.contains("maxItems")?;
    }
    if let Some(pattern) = d.get_item("pattern")? {
        if let Err(e) = py.import("re")?.call_method1("compile", (pattern,)) {
            if !e.is_instance_of::<PyException>(py) {
                return Err(e);
            }
            let error = denied(py, "capability path pattern is invalid");
            error.set_cause(py, Some(e));
            return Err(error);
        }
    }
    Ok(fixed || d.contains("const")? || d.contains("enum")?)
}
#[pyfunction]
fn mandate_profile(node: &Obj<'_>) -> PyResult<()> {
    schema(node, 0).map(|_| ())
}

// validate_schema_value already checked every node. Only the extra full-match
// constraints require another pass, not recursive validation of each subtree.
#[pyfunction]
fn mandate_patterns(value: &Obj<'_>, node: &Obj<'_>) -> PyResult<bool> {
    fn walk(value: &Obj<'_>, node: &Obj<'_>, depth: usize) -> PyResult<bool> {
        if depth > 256 {
            return Ok(false);
        }
        if value.is_instance_of::<PyString>() && node.contains("pattern")? {
            return Ok(!value
                .py()
                .import("re")?
                .call_method1("fullmatch", (node.get_item("pattern")?, value))?
                .is_none());
        }
        if let Ok(fields) = value.cast::<PyDict>() {
            for (key, item) in fields.iter() {
                if !walk(&item, &node.get_item("properties")?.get_item(key)?, depth + 1)? {
                    return Ok(false);
                }
            }
        } else if let Ok(items) = value.cast::<PyList>() {
            for item in items.iter() {
                if !walk(&item, &node.get_item("items")?, depth + 1)? {
                    return Ok(false);
                }
            }
        }
        Ok(true)
    }
    walk(value, node, 0)
}

fn capability(cap: &Obj<'_>) -> PyResult<()> {
    let py = cap.py();
    let bad = || denied(py, "capability lacks a known zero-cost authority profile");
    let dict = cap.cast::<PyDict>().map_err(|_| bad())?;
    let scope = get(cap, "data_scope")?.extract::<String>().map_err(|_| bad())?;
    let cost = get(cap, "new_cost_eur_cents")?;
    if !exact(
        dict,
        &[
            "action_name",
            "configuration_sha256",
            "new_cost_eur_cents",
            "new_obligation",
            "data_scope",
            "communication_scope",
            "cost_evidence",
            "execute_schema",
            "observe_schema",
            "tool_name",
            "observation_tool_name",
        ],
    )? || !cost.is_exact_instance_of::<PyInt>()
        || !cost.eq(0)?
        || !get(cap, "new_obligation")?.is(PyBool::new(py, false))
        || !matches!(
            scope.as_str(),
            "owner_private_local" | "public_no_private_input" | "public_research_minimized"
        )
        || !get(cap, "communication_scope")?.eq("none")?
        || !valid_text(&get(cap, "cost_evidence")?, usize::MAX)?
        || !valid_text(&get(cap, "action_name")?, usize::MAX)?
        || !valid_hash(&get(cap, "configuration_sha256")?)
    {
        return Err(bad());
    }
    for key in ["execute_schema", "observe_schema"] {
        let item = get(cap, key)?;
        if !item.is_instance_of::<PyDict>()
            || !get(&item, "type")?.eq("object")?
            || !get(&item, "additionalProperties")?.is(PyBool::new(py, false))
            || py.import("json")?.call_method1("dumps", (&item,))?.contains("\"$ref\"")?
        {
            return Err(denied(py, "capability argument boundary is invalid"));
        }
        if scope == "public_research_minimized" {
            let properties = get(&item, "properties")?;
            let required = get(&item, "required")?;
            if !get(cap, "action_name")?.eq("research_current_options")?
                || !get(cap, "tool_name")?.eq("research.public_sources")?
                || !get(cap, "observation_tool_name")?.eq("research.public_sources")?
                || !properties.is_instance_of::<PyDict>()
                || !get(&properties, "public_review")?
                    .eq(fields!(py,"type"=>"string","const"=>"public_unlinked"))?
                || !required.is_instance_of::<PyList>()
                || !required.contains("public_review")?
            {
                return Err(denied(py, "minimized public scope is only for reviewed research input"));
            }
        }
        if !schema(&item, 0)? && scope == "public_no_private_input" {
            return Err(denied(py, "public capability requires host-selected input values"));
        }
    }
    Ok(())
}

#[pyfunction]
fn mandate_repair_profile(digital: &Obj<'_>, repair: &Obj<'_>) -> PyResult<bool> {
    let Ok(data) = repair.cast::<PyDict>() else {
        return Ok(false);
    };
    let sha = get(repair, "worker_profile_release_sha256")?;
    if !digital.is_instance_of::<PyDict>()
        || !exact(data, &["worker_profile_release_sha256", "capability_ids"])?
        || !valid_hash(&sha)
        || !sha.eq(get(digital, "worker_profile_release_sha256")?)?
    {
        return Ok(false);
    }
    let ids = get(repair, "capability_ids")?;
    let Ok(names) = ids.cast::<PyList>() else {
        return Ok(false);
    };
    let mut seen = HashSet::new();
    for name in names.iter() {
        let Ok(name) = name.extract::<String>() else {
            return Ok(false);
        };
        if !matches!(
            name.as_str(),
            "manage_own_runtime_repair"
                | "read_own_component_source"
                | "write_programming_file"
                | "start_programming_process"
                | "use_programming_tool"
                | "list_programming_tools"
                | "save_work_progress"
        ) || !seen.insert(name)
        {
            return Ok(false);
        }
    }
    Ok(["manage_own_runtime_repair", "write_programming_file", "use_programming_tool"]
        .iter()
        .all(|n| seen.contains(*n)))
}
fn digital(data: &Dict<'_>) -> PyResult<()> {
    let py = data.py();
    let profile = get(data, "digital_work")?;
    let repair = data.call_method1("get", ("self_repair", PyDict::new(py)))?;
    let separate = get(&repair, "digital_work")?;
    let caps = get(data, "capabilities")?;
    if repair.contains("digital_work")? {
        let err = || denied(py, "separate repair requires an isolated private draft profile");
        if !mandate_repair_profile(&profile, &separate)? || caps.is_truthy()? {
            return Err(err());
        }
        let names = get(&profile, "capability_ids")?;
        if !names.is_instance_of::<PyList>()
            || names.len()? != 2
            || !names.contains("save_private_draft")?
            || !names.contains("save_work_progress")?
        {
            return Err(err());
        }
    }
    if profile.is_none() {
        return Ok(());
    }
    let err = || denied(py, "digital initiative requires an explicit local host profile");
    let d = profile.cast::<PyDict>().map_err(|_| err())?;
    let names = get(&profile, "capability_ids")?;
    if !exact(d, &["worker_profile_release_sha256", "capability_ids"])?
        || !valid_hash(&get(d, "worker_profile_release_sha256")?)
        || !names.is_instance_of::<PyList>()
        || !names.is_truthy()?
    {
        return Err(err());
    }
    let local =
        py.import("eva.contracts.delegated_digital_work")?.getattr("INITIATIVE_LOCAL_CAPABILITIES")?;
    let mut seen = HashSet::new();
    for name in names.try_iter()? {
        let name = name?.extract::<String>().map_err(|_| err())?;
        if !local.contains(&name)? || !seen.insert(name) {
            return Err(err());
        }
    }
    if seen.contains("save_private_draft")
        && (seen.iter().any(|k| !matches!(k.as_str(), "save_work_progress" | "save_private_draft"))
            || caps.is_truthy()?
            || (repair.is_truthy()? && separate.is_none())
            || get(data, "component_maintenance")?.is_truthy()?)
    {
        return Err(denied(py, "private draft work must remain isolated"));
    }
    Ok(())
}

fn recovery(data: &Dict<'_>, rule: &Obj<'_>) -> PyResult<()> {
    let py = data.py();
    let err = || denied(py, "explicit bounded private work recovery policy required");
    let d = rule.cast::<PyDict>().map_err(|_| err())?;
    let auth = get(rule, "authorization_source")?;
    let fixed = fields!(py,"source_contract"=>"DelegatedDigitalWork/v4","error_codes"=>PyList::new(py,["provider_unavailable"])?,
        "maximum_additional_attempts"=>1,"manual_successors_count"=>true,"new_attempt_grant"=>"same_limits_as_original_attempt",
        "new_attempt_clock"=>"current_admission_time_original_timeout","provider_route"=>"same_existing_subscription_only",
        "require_no_finite_monetary_cap"=>true,"prior_effects"=>"verified_reads_only");
    if !exact(
        d,
        &[
            "enabled",
            "authorization_source",
            "model_profile_release_sha256",
            "source_admitted_not_before",
            "source_contract",
            "error_codes",
            "maximum_additional_attempts",
            "manual_successors_count",
            "new_attempt_grant",
            "new_attempt_clock",
            "provider_route",
            "require_no_finite_monetary_cap",
            "prior_effects",
        ],
    )? || !get(rule, "enabled")?.is_instance_of::<PyBool>()
        || !auth.is_instance_of::<PyString>()
        || !(1..=1000).contains(&auth.call_method0("strip")?.len()?)
        || !valid_hash(&get(rule, "model_profile_release_sha256")?)
    {
        return Err(err());
    }
    for (k, v) in fixed.iter() {
        let actual = rule.get_item(k)?;
        if !actual.get_type().is(v.get_type()) || !actual.eq(v)? {
            return Err(err());
        }
    }
    if get(rule, "enabled")?.is_truthy()? {
        let repair = get(data, "self_repair")?;
        if !repair.is_instance_of::<PyDict>() || !get(&repair, "enabled")?.is(PyBool::new(py, true)) {
            return Err(err());
        }
    }
    if let Err(e) = parse(&get(rule, "source_admitted_not_before")?) {
        if e.is_instance_of::<PyValueError>(py) || e.is_instance_of::<pyo3::exceptions::PyTypeError>(py) {
            return Err(denied(py, "private work recovery activation time is invalid"));
        }
        return Err(e);
    }
    Ok(())
}

#[pyfunction]
fn mandate_validate(owner: &Obj<'_>, value: &Obj<'_>) -> PyResult<()> {
    let py = value.py();
    let invalid = || denied(py, "initiative mandate is invalid");
    let d = value.cast::<PyDict>().map_err(|_| invalid())?;
    let id = owner.getattr("_owner")?.str()?;
    let scope = owner.getattr("_scope")?;
    if !contains_only(
        d,
        &[
            "contract",
            "mandate_id",
            "owner_principal_id",
            "enabled",
            "authorization_source",
            "capabilities",
            "tenant_scope",
            "installation_scope",
        ],
        &["digital_work", "private_contact", "self_repair", "component_maintenance", "private_work_recovery"],
    )? || !get(d, "contract")?.eq("EvaCostlessInitiativeMandate/v1")?
        || !get(d, "owner_principal_id")?.eq(&id)?
        || !get(d, "tenant_scope")?.eq(scope.getattr("tenant_id")?.str()?)?
        || !get(d, "installation_scope")?.eq(scope.getattr("installation_id")?.str()?)?
        || !get(d, "enabled")?.is_instance_of::<PyBool>()
        || !valid_text(&get(d, "mandate_id")?, usize::MAX)?
        || !valid_text(&get(d, "authorization_source")?, usize::MAX)?
        || !get(d, "capabilities")?.is_instance_of::<PyList>()
    {
        return Err(invalid());
    }
    if let Some(rule) = d.get_item("private_work_recovery")? {
        recovery(d, &rule)?;
    }
    if let Some(item) = d.get_item("component_maintenance")? {
        let err = || denied(py, "explicit bounded component maintenance policy required");
        let m = item.cast::<PyDict>().map_err(|_| err())?;
        let auth = get(m, "authorization_source")?;
        if !exact(m, &["enabled", "authorization_source", "packages", "target_version"])?
            || !get(m, "enabled")?.is_instance_of::<PyBool>()
            || !auth.is_instance_of::<PyString>()
            || !(1..=1000).contains(&auth.len()?)
            || !get(m, "packages")?.eq(PyList::new(py, ["psycopg", "psycopg-binary"])?)?
            || !get(m, "target_version")?.eq("3.3.6")?
        {
            return Err(err());
        }
    }
    if let Some(item) = d.get_item("self_repair")? {
        let err = || denied(py, "automatic repair requires owner authorization");
        let m = item.cast::<PyDict>().map_err(|_| err())?;
        if !contains_only(m, &["enabled", "authorization_source"], &["digital_work"])?
            || !get(m, "enabled")?.is_instance_of::<PyBool>()
            || !valid_text(&get(m, "authorization_source")?, 1000)?
        {
            return Err(err());
        }
    }
    if let Some(item) = d.get_item("private_contact")? {
        let err = || denied(py, "private contact requires the current private owner");
        let m = item.cast::<PyDict>().map_err(|_| err())?;
        if !exact(m, &["enabled", "channel", "owner_principal_id"])?
            || !get(m, "enabled")?.is_instance_of::<PyBool>()
            || !get(m, "channel")?.eq("telegram")?
            || !get(m, "owner_principal_id")?.eq(id)?
        {
            return Err(err());
        }
    }
    digital(d)?;
    for item in get(d, "capabilities")?.try_iter()? {
        capability(&item?)?;
    }
    Ok(())
}

#[pyfunction]
pub(super) fn mandate_recovery(data: &Obj<'_>, fingerprint: &Obj<'_>) -> PyResult<bool> {
    let proof = get(data, "rate_limit_evidence")?;
    let Ok(d) = proof.cast::<PyDict>() else {
        return Ok(false);
    };
    if !exact(
        d,
        &[
            "contract",
            "work_id",
            "spec_sha256",
            "incident_id",
            "incident_event_sha256",
            "scope_sha256",
            "usage_sha256",
            "error_fingerprint",
            "tool_calls",
            "action_slots",
            "completed_at",
            "not_before",
            "resumed_at",
        ],
    )? || !get(d, "contract")?.eq("EvaNativeRepairRateLimitRecovery/v1")?
        || !get(data, "generation")?.eq(2)?
        || !get(data, "previous_mandate_sha256")?.eq(get(data, "mandate_sha256")?)?
        || !get(d, "work_id")?.eq(get(data, "previous_work_id")?)?
        || !get(d, "spec_sha256")?.eq(get(data, "previous_spec_sha256")?)?
        || !get(d, "error_fingerprint")?.eq(fingerprint)?
        || !get(d, "incident_id")?
            .extract::<String>()
            .is_ok_and(|s| s.strip_prefix("self-repair:").is_some_and(digest))
    {
        return Ok(false);
    }
    for k in ["tool_calls", "action_slots"] {
        let n = get(d, k)?;
        if !n.is_exact_instance_of::<PyInt>() || !n.eq(0)? {
            return Ok(false);
        }
    }
    for k in ["spec_sha256", "incident_event_sha256", "scope_sha256", "usage_sha256"] {
        if !valid_hash(&get(d, k)?) {
            return Ok(false);
        }
    }
    let sha = checksum(&proof)?;
    if !get(data, "rate_limit_evidence_sha256")?.eq(&sha)?
        || !get(data, "recovery_ingress_sha256")?.eq(sha)?
        || !get(data, "recovery_conversation_id")?.is_none()
        || !get(data, "recovery_message_id")?.is_none()
    {
        return Ok(false);
    }
    let py = data.py();
    let check = || -> PyResult<bool> {
        let completed = parse(&get(d, "completed_at")?)?;
        let eligible = parse(&get(d, "not_before")?)?;
        let resumed = parse(&get(d, "resumed_at")?)?;
        Ok(eligible.eq(completed.add(py.import("datetime")?.call_method1("timedelta", (0, 300))?)?)?
            && resumed.ge(eligible)?)
    };
    match check() {
        Err(e)
            if e.is_instance_of::<PyValueError>(py)
                || e.is_instance_of::<pyo3::exceptions::PyTypeError>(py) =>
        {
            Ok(false)
        }
        result => result,
    }
}

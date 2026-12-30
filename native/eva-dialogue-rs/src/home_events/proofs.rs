//! Command admission, readback and partial evidence. Receipt fields alone
//! never turn an ambiguous light group into a successful write.
use super::*;
fn conversation(py: Python<'_>) -> PyResult<Bound<'_, PyModule>> {
    py.import("eva.application.conversation")
}
fn clarify(py: Python<'_>, message: &str) -> PyErr {
    match conversation(py).and_then(|m| m.call_method1("ConversationClarificationRequired", (message,))) {
        Ok(e) => PyErr::from_value(e),
        Err(e) => e,
    }
}
fn permitted(planner: &Obj<'_>, turn: &Obj<'_>) -> PyResult<bool> {
    planner.getattr("_principal_sha256_allowlist")?.contains(sha_text(&turn.getattr("principal_id")?)?)
}
fn on_off(s: &str) -> bool {
    matches!(s, "on" | "off")
}
fn service(state: &str) -> &'static str {
    if state == "on" {
        "turn_on"
    } else {
        "turn_off"
    }
}
fn light(v: &Obj<'_>) -> bool {
    v.extract::<&str>().is_ok_and(|s| s.starts_with("light."))
}
#[pyfunction]
fn ha_effect_reply(planner: &Obj<'_>, turn: &Obj<'_>, receipt: &Obj<'_>, silent: bool) -> PyResult<bool> {
    let call = receipt.getattr("call")?;
    let name = call.getattr("name")?;
    let args = call.getattr("arguments")?;
    let out = receipt.getattr("output")?;
    let status = val(&out, "status")?;
    if !planner.getattr("action_names")?.contains(&name)?
        || (silent && (!flag(&args, "finish_without_reply")? || status != "verified"))
        || !permitted(planner, turn)?
    {
        return Ok(false);
    }
    if !silent && status == "verified" {
        return Ok(true);
    }
    let state = val(&args, "state")?;
    let proof = get(&out, "proof")?;
    let expected = field(&proof, "expected")?;
    let observed = field(&proof, "observed")?;
    if !on_off(&state)
        || !expected.is_instance_of::<PyDict>()
        || !observed.is_instance_of::<PyDict>()
        || !get(&expected, "state")?.eq(&state)?
        || !get(&out, "requested_state")?.eq(&state)?
    {
        return Ok(false);
    }
    let py = planner.py();
    if silent {
        for (k, v) in expected.cast::<PyDict>()?.iter() {
            if !observed.call_method1("get", (k,))?.eq(v)? {
                return Ok(false);
            }
        }
        let group = out.contains("entity_ids")?;
        let key = if group { "entity_ids" } else { "entity_id" };
        let ids = get(&out, key)?;
        if !ids.is_truthy()? || !get(&expected, key)?.eq(&ids)? {
            return Ok(false);
        }
        let allowed = planner.getattr("_allowlist")?;
        let ids = if group { ids } else { PyList::new(py, [ids])?.into_any() };
        for id in ids.try_iter()? {
            let id = id?;
            if !id.is_instance_of::<PyString>()
                || (!allowed.is_none() && !allowed.contains((&id, service(&state)))?)
            {
                return Ok(false);
            }
        }
        return Ok(true);
    }
    let id = get(&out, "entity_id")?;
    let evidence = get(&proof, "evidence")?;
    if !name.eq("set_home_assistant_light")?
        || status != "failed"
        || !light(&id)
        || !expected.eq(row!(py,"entity_id"=>&id,"state"=>&state))?
        || !get(&observed, "entity_id")?.eq(&id)?
        || !get(&observed, "state")?.eq(&state)?
        || !field(&evidence, "entity_id")?.eq(&id)?
        || !get(&evidence, "source")?.eq("home_assistant")?
        || !get(&evidence, "group_verification")?.eq("partial")?
        || !flag(&evidence, "group_state_confirmed")?
    {
        return Ok(false);
    }
    let states = get(&evidence, "member_states")?;
    let missing = get(&evidence, "unverified_member_ids")?;
    if !states.is_instance_of::<PyDict>()
        || !(1..=32).contains(&states.len()?)
        || !get(&observed, "member_states")?.eq(&states)?
        || !missing.is_instance_of::<PyList>()
        || !missing.is_truthy()?
    {
        return Ok(false);
    }
    let mut unverified = HashSet::new();
    for (k, v) in states.cast::<PyDict>()?.iter() {
        if !light(&k) || !v.is_instance_of::<PyString>() {
            return Ok(false);
        }
        if !v.eq(&state)? {
            unverified.insert(k.extract::<String>()?);
        }
    }
    for k in missing.try_iter()? {
        let k = k?;
        let Ok(id) = k.extract::<&str>() else { return Ok(false) };
        if !unverified.remove(id) {
            return Ok(false);
        }
    }
    Ok(unverified.is_empty())
}
#[pyfunction]
fn ha_effect_args(
    planner: &Obj<'_>,
    turn: &Obj<'_>,
    call: &Obj<'_>,
) -> PyResult<(String, String, &'static str)> {
    let py = turn.py();
    let action = call.getattr("name")?;
    if !planner.getattr("action_names")?.contains(&action)? {
        return Err(conflict(py, &format!("unsupported provider action {}", action.repr()?)));
    }
    if !permitted(planner, turn)? {
        return Err(clarify(py, "Met dit profiel mag je deze externe tool nog niet bedienen."));
    }
    let args = call.getattr("arguments")?;
    if !args.contains("state")?
        || !args.contains("target")?
        || args.cast::<PyDict>()?.iter().any(|(k, _)| {
            !matches!(
                k.extract::<&str>(),
                Ok("state" | "target" | "finish_without_reply" | "reusable_command")
            )
        })
    {
        return Err(conflict(py, "provider effect action has wrong fields"));
    }
    for (k, kind) in [("finish_without_reply", "completion"), ("reusable_command", "reuse")] {
        if args.contains(k)? && !args.get_item(k)?.is_instance_of::<PyBool>() {
            return Err(conflict(py, &format!("provider effect {kind} choice is invalid")));
        }
    }
    let state = val(&args, "state")?;
    let target = args.get_item("target")?;
    if !on_off(&state) {
        return Err(conflict(py, "provider effect state is invalid"));
    }
    if !bounded(&target, 160)? {
        return Err(conflict(py, "provider effect target is invalid"));
    }
    Ok((state, target.extract()?, if action.eq("set_home_assistant_switch")? { "switch" } else { "light" }))
}
#[pyfunction]
fn ha_effect_plan<'p>(targets: &Obj<'p>, state: &str, domain: &str, allowed: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = targets.py();
    let svc = service(state);
    let ids = PyList::empty(py);
    let names = PyList::empty(py);
    for item in targets.try_iter()? {
        let item = item?;
        let id = item.get_item("entity_id")?;
        let name = item.get_item("friendly_name")?;
        if !allowed.is_none() && !allowed.contains((&id, svc))? {
            let mut services = HashSet::new();
            for pair in allowed.try_iter()? {
                let pair = pair?;
                if pair.get_item(0)?.eq(&id)? {
                    services.insert(pair.get_item(1)?.extract::<String>()?);
                }
            }
            let message = if services.len() == 1 && services.contains("turn_off") {
                format!("Ik mag {name} nu alleen uitzetten, niet aanzetten.")
            } else if services.len() == 1 && services.contains("turn_on") {
                format!("Ik mag {name} nu alleen aanzetten, niet uitzetten.")
            } else {
                format!("{name} mag ik nog niet bedienen. Alleen vooraf veilig vrijgegeven toolacties zijn nu beschikbaar.")
            };
            return Err(clarify(py, &message));
        }
        ids.append(id)?;
        names.append(name)?;
    }
    let group = ids.len() > 1;
    let key = if group { "entity_ids" } else { "entity_id" };
    let name_key = if group { "friendly_names" } else { "friendly_name" };
    let values = if group { ids.into_any() } else { ids.get_item(0)? };
    let names = if group { names.into_any() } else { names.get_item(0)? };
    let args = row!(py,"domain"=>domain,"service"=>svc);
    args.set_item(key, &values)?;
    if !group {
        args.set_item("service_data", PyDict::new(py))?;
    }
    let proof = row!(py,"state"=>state);
    proof.set_item(key, &values)?;
    let out = row!(py,"requested_state"=>state);
    out.set_item(key, &values)?;
    out.set_item(name_key, names)?;
    let lane = if group { "light_group" } else { domain };
    let kw = row!(py,"tool_name"=>format!("home_assistant.{lane}.{svc}"),"arguments"=>args,"expected_proof"=>proof,"receipt_output"=>out);
    if group {
        kw.set_item("execution_timeout_seconds", 45)?;
    }
    conversation(py)?.getattr("ConversationToolPreparation")?.call((), Some(&kw))
}
#[pyfunction]
fn ha_read_plan<'p>(turn: &Obj<'p>, args: &Obj<'p>, rows: &Obj<'p>, history: bool) -> PyResult<Obj<'p>> {
    let py = turn.py();
    let ids = PyList::empty(py);
    let names = PyList::empty(py);
    for item in rows.try_iter()? {
        let item = item?;
        ids.append(item.get_item("entity_id")?)?;
        names.append(item.get_item("friendly_name")?)?;
    }
    let (kind, arguments, expected) = if history {
        (
            "history",
            row!(py,"entity_ids"=>&ids,"observed_at"=>turn.getattr("occurred_at")?,
            "period"=>args.get_item("period")?,"transition_to"=>args.get_item("transition_to")?),
            row!(py,"entity_ids"=>ids),
        )
    } else {
        let proof = row!(py,"entity_id"=>ids.get_item(0)?);
        ("state", proof.copy()?, proof)
    };
    let label = if names.len() == 1 { names.get_item(0)? } else { names.into_any() };
    let kw = row!(py,"tool_name"=>format!("home_assistant.read_{kind}"),"arguments"=>arguments,"expected_proof"=>expected,
        "receipt_output"=>row!(py,"friendly_name"=>label),"observation_output_key"=>kind);
    conversation(py)?.getattr("ConversationToolPreparation")?.call((), Some(&kw))
}
pub(super) fn proof<'p>(disposition: &str, observed: &Obj<'p>, evidence: &Map<'p>) -> PyResult<Obj<'p>> {
    observed
        .py()
        .import("eva.application.orchestration")?
        .call_method1("ToolProofObservation", (disposition, observed, evidence))
}
#[pyfunction]
fn ha_read_proof<'p>(command: &Obj<'p>, dispatch: &Obj<'p>) -> PyResult<Obj<'p>> {
    if dispatch.is_none() || !dispatch.getattr("accepted")?.is_truthy()? {
        return Err(fail("Home Assistant read lacks an observation"));
    }
    let observed = get(&dispatch.getattr("details")?, "observation")?;
    if !observed.is_instance_of::<PyDict>() {
        return Err(fail("Home Assistant read lacks an observation"));
    }
    let expected = command.getattr("expected_proof")?;
    if command.getattr("tool_name")?.eq("home_assistant.read_state")? {
        if !get(&observed, "entity_id")?.eq(get(&expected, "entity_id")?)? {
            return Err(fail("Home Assistant state observation differs"));
        }
    } else {
        let ids = get(&expected, "entity_ids")?;
        if !ids.is_instance_of::<PyList>()
            || ids.len()? == 0
            || (ids.len()? == 1 && !get(&observed, "entity_id")?.eq(ids.get_item(0)?)?)
            || (ids.len()? > 1 && !get(&observed, "entity_ids")?.eq(&ids)?)
        {
            return Err(fail("Home Assistant history observation differs"));
        }
    }
    proof("verified", &expected, &row!(command.py(),"observation"=>observed,"source"=>"home_assistant_read"))
}
#[pyfunction]
fn ha_group_proof<'p>(
    expected: &Obj<'p>,
    dispatch: &Obj<'p>,
    ids: &Obj<'p>,
    states: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = states.py();
    let complete = !dispatch.is_none()
        && dispatch.getattr("accepted")?.is_truthy()?
        && flag(&dispatch.getattr("details")?, "dispatch_complete")?
        && get(&dispatch.getattr("details")?, "completed_entity_ids")?.eq(ids)?;
    let actual = PyDict::new(py);
    let mut matched = complete && states.len()? == ids.len()?;
    for (i, state) in states.try_iter()?.enumerate() {
        let state = state?;
        let id = state.get_item("entity_id")?;
        let value = state.get_item("state")?;
        matched = matched && ids.get_item(i)?.eq(&id)? && value.eq(expected.get_item("state")?)?;
        actual.set_item(id, value)?;
    }
    let observed =
        if matched { expected.clone() } else { row!(py,"entity_ids"=>ids,"states"=>actual).into_any() };
    proof(
        if matched { "verified" } else { "conflict" },
        &observed,
        &row!(py,"source"=>"home_assistant","dispatch_complete"=>complete,"states"=>states),
    )
}
#[pyfunction]
fn ha_member_proof<'p>(
    members: &Obj<'p>,
    states: &Obj<'p>,
    expected: &Obj<'p>,
    observed: &Obj<'p>,
    evidence: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let missing = PyList::empty(members.py());
    let mut binary = on_off(&val(observed, "state")?);
    for member in members.try_iter()? {
        let member = member?;
        let value = states.get_item(&member)?;
        if !value.eq(get(expected, "state")?)? {
            missing.append(member)?;
        }
        binary &= value.extract::<&str>().is_ok_and(on_off);
    }
    let confirmed = observed.eq(expected)?;
    let complete = confirmed && missing.is_empty();
    let (status, detail) = if complete {
        ("verified", "complete")
    } else if binary {
        ("pending", "pending")
    } else {
        ("conflict", "partial")
    };
    let evidence = copy(evidence)?;
    evidence.set_item("group_verification", detail)?;
    evidence.set_item("group_state_confirmed", confirmed)?;
    evidence.set_item("member_states", states)?;
    evidence.set_item("unverified_member_ids", missing)?;
    evidence.set_item(
        "guidance",
        "Report member uncertainty explicitly; do not repeat this group write automatically.",
    )?;
    let result = copy(observed)?;
    if !complete {
        result.set_item("member_states", states)?;
    }
    proof(status, result.as_any(), &evidence)
}
#[pyfunction]
fn ha_history_result<'p>(
    ids: &Obj<'p>,
    period: &str,
    to: &str,
    start: &Obj<'p>,
    end: &Obj<'p>,
    zone: &str,
    group: bool,
    matches: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = ids.py();
    let out = if group {
        row!(py,"aggregation"=>"any_member_on_all_members_off","contract"=>"EvaHomeAssistantGroupHistory/v1",
        "entity_ids"=>py.import("builtins")?.call_method1("list",(ids,))?)
    } else {
        row!(py,"contract"=>"EvaHomeAssistantHistory/v1","entity_id"=>ids.get_item(0)?)
    };
    out.set_item("matches", matches.get_item(pyo3::types::PySlice::new(py, -32, isize::MAX, 1))?)?;
    if group {
        out.set_item("minimum_stable_seconds", 30)?;
    }
    for (key, v) in [
        ("period", period),
        ("source", "home_assistant_recorder"),
        ("time_zone", zone),
        ("transition_to", to),
    ] {
        out.set_item(key, v)?;
    }
    let format = row!(py,"timespec"=>"seconds");
    for (key, date) in [("window_end", end), ("window_start", start)] {
        out.set_item(key, date.call_method("isoformat", (), Some(&format))?)?;
    }
    py.import("eva.contracts.base")?.call_method1("validate_json_value", (&out,))?;
    Ok(out)
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    exports!(
        m,
        ha_effect_reply,
        ha_effect_args,
        ha_effect_plan,
        ha_read_plan,
        ha_read_proof,
        ha_state_view,
        ha_state_proof,
        ha_member_state,
        ha_recheck_members,
        ha_rechecked,
        ha_group_proof,
        ha_member_proof,
        ha_history_result
    )
}

fn identity<'p>(state: &Obj<'p>, id: &str, source: &str) -> PyResult<Map<'p>> {
    if !state.is_instance_of::<PyDict>() || !field(state, "entity_id")?.eq(id)? {
        return Err(fail("Home Assistant returned an invalid state object"));
    }
    Ok(row!(state.py(),"entity_id"=>id,"last_changed"=>text(state,"last_changed")?,
        "last_updated"=>text(state,"last_updated")?,"source"=>source))
}
#[pyfunction]
fn ha_state_view<'p>(state: &Obj<'p>, id: &str) -> PyResult<Map<'p>> {
    let output = identity(state, id, "home_assistant_state")?;
    let value = get(state, "state")?;
    if !value.is_instance_of::<PyString>() {
        return Err(fail("Home Assistant state is invalid"));
    }
    output.set_item("contract", "EvaHomeAssistantCurrentState/v1")?;
    output.set_item("state", value)?;
    state.py().import("eva.contracts.base")?.call_method1("validate_json_value", (&output,))?;
    Ok(output)
}
#[pyfunction]
fn ha_state_proof<'p>(
    native: &Obj<'p>,
    state: &Obj<'p>,
    id: &str,
    expected: &Obj<'p>,
    original: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = state.py();
    let evidence = identity(state, id, "home_assistant")?;
    let observed = native.call_method1("ha_observed", (expected, state))?;
    py.import("eva.contracts.base")?.call_method1("validate_json_value", (&observed,))?;
    let attrs = get(state, "attributes")?;
    let matched = observed.eq(expected)?;
    if !id.starts_with("light.") || !attrs.is_instance_of::<PyDict>() || !attrs.contains("entity_id")? {
        if !original.is_none() {
            return proof("conflict", &observed, &evidence);
        }
        return proof(if matched { "verified" } else { "pending" }, &observed, &evidence);
    }
    let members = get(&attrs, "entity_id")?;
    if !original.is_none()
        && (!members.is_instance_of::<PyList>()
            || members.extract::<Vec<String>>().is_err()
            || !py.import("builtins")?.call_method1("frozenset", (&members,))?.eq(original)?)
    {
        return proof("conflict", &observed, &evidence);
    }
    let mut valid = members.is_instance_of::<PyList>() && (1..=32).contains(&members.len()?);
    if valid {
        let mut seen = HashSet::new();
        for member in members.try_iter()? {
            let member = member?;
            if !light(&member)
                || member.eq(id)?
                || !native.call_method1("ha_entity", (&member,))?.is_truthy()?
                || !seen.insert(member.extract::<String>()?)
            {
                valid = false;
                break;
            }
        }
    }
    if !valid {
        evidence.set_item("group_verification", "invalid_membership")?;
        evidence.set_item("group_state_confirmed", matched)?;
        evidence.set_item(
            "guidance",
            "Group membership cannot be verified. Do not claim all members succeeded or repeat the write.",
        )?;
        return proof("conflict", &observed, &evidence);
    }
    Ok((members, observed, evidence).into_pyobject(py)?.into_any())
}
#[pyfunction]
fn ha_member_state(raw: &Obj<'_>, member: &str) -> PyResult<String> {
    let invalid = || fail("Home Assistant returned an invalid member state");
    if val(raw, "entity_id")? != member {
        return Err(invalid());
    }
    let state = get(raw, "state")?.extract::<String>().map_err(|_| invalid())?;
    let attrs = get(raw, "attributes")?;
    if attrs.is_instance_of::<PyDict>() && attrs.contains("entity_id")? {
        Ok("nested_group_unverified".into())
    } else {
        Ok(state)
    }
}
#[pyfunction]
fn ha_recheck_members<'p>(command: &Obj<'p>, first: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    let evidence = first.getattr("evidence")?;
    let states = get(&evidence, "member_states")?;
    if !matches!(
        command.getattr("tool_name")?.extract::<String>()?.as_str(),
        "home_assistant.light.turn_on" | "home_assistant.light.turn_off"
    ) || val(&evidence, "group_verification")? != "partial"
    {
        return Ok(None);
    }
    let Ok(items) = states.cast::<PyDict>() else { return Ok(None) };
    let mut unknown = false;
    for (_, v) in items.iter() {
        match v.extract::<String>().unwrap_or_default().as_str() {
            "unknown" | "unavailable" => unknown = true,
            "on" | "off" => {}
            _ => return Ok(None),
        }
    }
    if unknown {
        Ok(Some(first.py().import("builtins")?.call_method1("frozenset", (states,))?))
    } else {
        Ok(None)
    }
}
#[pyfunction]
fn ha_rechecked(command: &Obj<'_>, check: &Obj<'_>) -> PyResult<bool> {
    let evidence = check.getattr("evidence")?;
    Ok(check.getattr("disposition")?.eq("verified")?
        && check.getattr("observed")?.eq(command.getattr("expected_proof")?)?
        && val(&evidence, "group_verification")? == "complete"
        && get(&evidence, "unverified_member_ids")?.eq(PyList::empty(check.py()))?)
}

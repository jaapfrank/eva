//! One bounded builder for traditional and multistep HA automations.
use super::*;
const ACTIONS: [&str; 6] = ["automation", "fan", "input_boolean", "light", "scene", "switch"];
const TRIGGERS: [&str; 6] = ["binary_sensor", "input_boolean", "light", "person", "sensor", "switch"];
const BASIC: [&str; 5] = ["action_entity_id", "action_service", "alias", "trigger_entity_id", "trigger_to"];
const LEGACY: [&str; 7] = [
    "actions",
    "alias",
    "condition_entity_id",
    "condition_state",
    "trigger_entity_id",
    "trigger_from",
    "trigger_to",
];
const EXTRA: [&str; 4] = ["trigger_above", "trigger_at", "trigger_below", "trigger_kind"];
const ACTION: [&str; 3] = ["delay_after_seconds", "entity_id", "service"];
fn service(s: &str) -> bool {
    matches!(s, "turn_on" | "turn_off" | "toggle")
}
fn valid_id(id: &str) -> bool {
    id.strip_prefix("eva2_").is_some_and(|v| token(v) && v.len() <= 58)
}
fn clock(t: &str) -> bool {
    let b = t.as_bytes();
    if !matches!(b.len(), 5 | 8) || b[2] != b':' || (b.len() == 8 && b[5] != b':') {
        return false;
    }
    t.split(':').enumerate().all(|(i, f)| {
        f.len() == 2 && f.bytes().all(|x| x.is_ascii_digit()) && f < if i == 0 { "24" } else { "60" }
    })
}
fn action<'p>(out: &List<'p>, id: &str, op: &str, delay: Option<Obj<'p>>) -> PyResult<()> {
    if !entity(id) {
        return Err(err("Eva automation action entity is invalid"));
    }
    if !ACTIONS.contains(&id.split('.').next().unwrap_or_default()) {
        return Err(err("Eva automation action domain is not allowed"));
    }
    if !service(op) {
        return Err(err("Eva automation service is invalid"));
    }
    let py = out.py();
    out.append(row!(py,"action"=>format!("homeassistant.{op}"),"target"=>row!(py,"entity_id"=>id)))?;
    if let Some(v) = delay {
        if !integer(&v, 0, 86400)? {
            return Err(err("Eva automation delay is invalid"));
        }
        if v.is_truthy()? {
            out.append(row!(py,"delay"=>row!(py,"seconds"=>v)))?;
        }
    }
    Ok(())
}
fn trigger<'p>(args: &Obj<'p>, kind: &str) -> PyResult<Map<'p>> {
    let py = args.py();
    let id = get(args, "trigger_entity_id")?;
    let from = get(args, "trigger_from")?;
    let to = get(args, "trigger_to")?;
    let at = get(args, "trigger_at")?;
    let above = get(args, "trigger_above")?;
    let below = get(args, "trigger_below")?;
    let valid = id.extract::<&str>().is_ok_and(entity);
    match kind {
        "state" => {
            if !valid {
                return Err(err("Eva automation trigger entity is invalid"));
            }
            if !bounded(&to, 80)? {
                return Err(err("Eva automation target state is invalid"));
            }
            if !from.is_none() && !bounded(&from, 80)? {
                return Err(err("Eva automation source state is invalid"));
            }
            if !at.is_none() || !above.is_none() || !below.is_none() {
                return Err(err("Eva state trigger contains other trigger fields"));
            }
            let d = row!(py,"entity_id"=>id,"to"=>to.call_method0("strip")?,"trigger"=>"state");
            if !from.is_none() {
                d.set_item("from", from.call_method0("strip")?)?;
            }
            Ok(d)
        }
        "time" => {
            if !at.extract::<&str>().is_ok_and(clock)
                || [id, from, to, above, below].iter().any(|v| !v.is_none())
            {
                return Err(err("Eva time trigger is invalid"));
            }
            Ok(row!(py,"at"=>at,"trigger"=>"time"))
        }
        _ => {
            if !valid
                || !from.is_none()
                || !to.is_none()
                || !at.is_none()
                || (above.is_none() && below.is_none())
                || (!above.is_none() && !integer(&above, -100000, 100000)?)
                || (!below.is_none() && !integer(&below, -100000, 100000)?)
                || (!above.is_none() && !below.is_none() && above.ge(&below)?)
            {
                return Err(err("Eva numeric trigger is invalid"));
            }
            let d = row!(py,"entity_id"=>id,"trigger"=>"numeric_state");
            if !above.is_none() {
                d.set_item("above", above)?;
            }
            if !below.is_none() {
                d.set_item("below", below)?;
            }
            Ok(d)
        }
    }
}

#[pyfunction]
fn ha_automation_config<'p>(args: &Obj<'p>, advanced: bool) -> PyResult<Map<'p>> {
    let py = args.py();
    if !valid_id(&val(args, "automation_id")?) {
        return Err(err("Eva automation ID is invalid"));
    }
    let alias = args.get_item("alias")?;
    if !bounded(&alias, 160)? {
        return Err(err("Eva automation alias is invalid"));
    }
    let actions = PyList::empty(py);
    let conditions = PyList::empty(py);
    let (trigger, mode, description) = if advanced {
        let kind = val(args, "trigger_kind")?;
        if !matches!(kind.as_str(), "state" | "time" | "numeric_state") {
            return Err(err("Eva automation trigger kind is invalid"));
        }
        let cond = get(args, "condition_entity_id")?;
        let state = get(args, "condition_state")?;
        if cond.is_none() != state.is_none() {
            return Err(err("Eva automation condition must be complete"));
        }
        if !cond.is_none() {
            if !cond.extract::<&str>().is_ok_and(entity) || !bounded(&state, 80)? {
                return Err(err("Eva automation condition is invalid"));
            }
            conditions.append(
                row!(py,"condition"=>"state","entity_id"=>cond,"state"=>state.call_method0("strip")?),
            )?;
        }
        let items = args.get_item("actions")?;
        if !(1..=6).contains(&items.len()?) {
            return Err(err("Eva automation must contain 1..6 actions"));
        }
        for item in items.try_iter()? {
            let item = item?;
            if !keys(&item, &ACTION)? {
                return Err(err("Eva automation action fields differ"));
            }
            action(
                &actions,
                &val(&item, "entity_id")?,
                &val(&item, "service")?,
                Some(item.get_item("delay_after_seconds")?),
            )?;
        }
        (
            trigger(args, &kind)?,
            "restart",
            "Beheerd door Eva2; gesloten meerstapsregel met bewijs en herstelpad.",
        )
    } else {
        let t = trigger(args, "state")?;
        action(&actions, &val(args, "action_entity_id")?, &val(args, "action_service")?, None)?;
        (t, "single", "Beheerd door Eva2; wijziging vereist bewijs en een herstelpad.")
    };
    Ok(row!(py,"actions"=>actions,"alias"=>alias.call_method0("strip")?,"conditions"=>conditions,
        "description"=>description,"mode"=>mode,"triggers"=>PyList::new(py,[trigger])?))
}

#[pyfunction]
fn ha_automation_plan<'p>(raw: &Obj<'p>, advanced: bool) -> PyResult<(Map<'p>, Tup<'p>)> {
    let py = raw.py();
    let bad = |s: &str| conflict(py, s);
    let args = PyDict::new(py);
    let mut queries = Vec::new();
    let triggers = PyTuple::new(py, TRIGGERS)?;
    let actions = PyTuple::new(py, ACTIONS)?;
    if !advanced {
        if !keys(raw, &BASIC)? {
            return Err(bad("automation provider action has wrong fields"));
        }
        for k in BASIC {
            let value = raw.get_item(k)?;
            if !bounded(&value, 160)? {
                return Err(bad(&format!("automation provider {k} is invalid")));
            }
            args.set_item(k, value.call_method0("strip")?)?;
        }
        if !service(&val(args.as_any(), "action_service")?) {
            return Err(bad("automation provider service is invalid"));
        }
        queries.push((raw.get_item("trigger_entity_id")?.call_method0("strip")?, triggers));
        queries.push((raw.get_item("action_entity_id")?.call_method0("strip")?, actions));
    } else {
        let legacy = keys(raw, &LEGACY)?;
        if !legacy && !keys(raw, &[LEGACY.as_slice(), EXTRA.as_slice()].concat())? {
            return Err(bad("advanced automation provider has wrong fields"));
        }
        let alias = raw.get_item("alias")?;
        if !bounded(&alias, 160)? {
            return Err(bad("advanced automation provider alias is invalid"));
        }
        args.set_item("alias", alias.call_method0("strip")?)?;
        let kind = if legacy { "state".to_owned() } else { val(raw, "trigger_kind")? };
        if !matches!(kind.as_str(), "state" | "time" | "numeric_state") {
            return Err(bad("advanced automation trigger kind is invalid"));
        }
        args.set_item("trigger_kind", kind)?;
        for k in [
            "trigger_entity_id",
            "trigger_from",
            "trigger_to",
            "trigger_at",
            "condition_entity_id",
            "condition_state",
        ] {
            let mut value = get(raw, k)?;
            if !value.is_none() {
                if !bounded(&value, 160)? {
                    return Err(bad(&format!("advanced automation {k} is invalid")));
                }
                value = value.call_method0("strip")?;
                if k.ends_with("entity_id") {
                    queries.push((value.clone(), triggers.clone()));
                }
            }
            args.set_item(k, value)?;
        }
        for k in ["trigger_above", "trigger_below"] {
            let value = get(raw, k)?;
            if !value.is_none() && !integer(&value, -100000, 100000)? {
                return Err(bad(&format!("advanced automation {k} is invalid")));
            }
            args.set_item(k, value)?;
        }
        if raw.get_item("condition_entity_id")?.is_none() != raw.get_item("condition_state")?.is_none() {
            return Err(bad("advanced automation condition is incomplete"));
        }
        let input = raw.get_item("actions")?;
        if !input.is_instance_of::<PyList>() || !(1..=6).contains(&input.len()?) {
            return Err(bad("advanced automation actions are invalid"));
        }
        let validated = PyList::empty(py);
        for item in input.try_iter()? {
            let item = item?;
            if !keys(&item, &ACTION)? {
                return Err(bad("advanced automation action is malformed"));
            }
            let id = item.get_item("entity_id")?;
            if !bounded(&id, 160)?
                || !service(&val(&item, "service")?)
                || !integer(&item.get_item("delay_after_seconds")?, 0, 86400)?
            {
                return Err(bad("advanced automation action is invalid"));
            }
            let name = id.call_method0("strip")?;
            queries.push((name.clone(), actions.clone()));
            let entry = copy(&item)?;
            entry.set_item("entity_id", name)?;
            validated.append(entry)?;
        }
        args.set_item("actions", validated)?;
    }
    Ok((args, PyTuple::new(py, queries)?))
}

#[pyfunction]
fn ha_automation_resolved<'p>(
    args: &Obj<'p>,
    id: &str,
    resolved: &Obj<'p>,
    advanced: bool,
) -> PyResult<Map<'p>> {
    let result = copy(args)?;
    let mut at = 0;
    for key in ["trigger_entity_id", if advanced { "condition_entity_id" } else { "action_entity_id" }] {
        if !args.get_item(key)?.is_none() {
            result.set_item(key, resolved.get_item(at)?.get_item("entity_id")?)?;
            at += 1;
        }
    }
    if advanced {
        let actions = PyList::empty(args.py());
        for item in args.get_item("actions")?.try_iter()? {
            let action = copy(&item?)?;
            action.set_item("entity_id", resolved.get_item(at)?.get_item("entity_id")?)?;
            actions.append(action)?;
            at += 1;
        }
        result.set_item("actions", actions)?;
    }
    if resolved.len()? != at {
        return Err(err("Home Assistant automation resolution count differs"));
    }
    result.set_item("automation_id", id)?;
    ha_automation_config(result.as_any(), advanced)
}

#[pyfunction]
fn ha_automation_command<'p>(args: &Obj<'p>) -> PyResult<(Obj<'p>, Obj<'p>)> {
    if !keys(args, &["automation_id", "config"])? {
        return Err(err("Home Assistant automation command fields differ"));
    }
    let id = args.get_item("automation_id")?;
    if !id.extract::<&str>().is_ok_and(valid_id) {
        return Err(err("Home Assistant automation ID is invalid"));
    }
    let config = args.get_item("config")?;
    if !config.is_instance_of::<PyDict>() {
        return Err(err("Home Assistant automation config is invalid"));
    }
    args.py().import("eva.contracts.base")?.call_method1("validate_json_value", (&config,))?;
    Ok((id, config))
}

#[pyfunction]
fn ha_automation_selected<'p>(value: &Obj<'p>) -> PyResult<Map<'p>> {
    let selected = PyDict::new(value.py());
    for key in ["actions", "alias", "conditions", "description", "mode", "triggers"] {
        if !value.contains(key)? {
            return Err(fail("Home Assistant automation readback is incomplete"));
        }
        selected.set_item(key, value.get_item(key)?)?;
    }
    value.py().import("eva.contracts.base")?.call_method1("validate_json_value", (&selected,))?;
    Ok(selected)
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    exports!(
        m,
        ha_automation_config,
        ha_automation_plan,
        ha_automation_resolved,
        ha_automation_command,
        ha_automation_selected
    )
}

//! Resident attention, quiet hours and private notification routing. State is
//! immutable across turns. Store access uses the caller's existing transaction.
use super::Obj;
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PyString, PyTuple};

const API: &str = "eva.application.resident_attention";
const CALM: &str = "eva.application.calm_escalation";
const STAMPS: &str = "eva.contracts.timestamps";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(resident_attention, m)?)?;
    m.add_function(wrap_pyfunction!(attention_quiet_hours, m)?)?;
    m.add_function(wrap_pyfunction!(attention_route, m)?)?;
    m.add_function(wrap_pyfunction!(attention_source_watch, m)?)?;
    m.add_function(wrap_pyfunction!(attention_reference, m)?)
}

fn invalid(message: &'static str) -> PyErr { PyValueError::new_err(message) }

#[pyfunction]
fn attention_quiet_hours(value: &Obj<'_>, start: &Obj<'_>, end: &Obj<'_>) -> PyResult<bool> {
    if start.eq(end)? { return Ok(true); }
    if start.lt(end)? { return Ok(start.le(value)? && value.lt(end)?); }
    Ok(value.ge(start)? || value.lt(end)?)
}

fn local_time<'p>(now: &Obj<'p>, policy: &Obj<'p>) -> PyResult<Obj<'p>> {
    let tz = now.py().import("zoneinfo")?.call_method1("ZoneInfo", (policy.getattr("timezone_name")?,))?;
    now.call_method1("astimezone", (tz,))
}

fn quiet(local: &Obj<'_>, policy: &Obj<'_>) -> PyResult<bool> {
    attention_quiet_hours(&local.call_method0("time")?, &policy.getattr("quiet_start")?, &policy.getattr("quiet_end")?)
}

type Rule = (&'static str, u8, &'static str);
const BUDGET: Rule = ("daily_notification_budget", 0, "Het vooraf ingestelde dagelijkse aandachtbudget is bereikt.");
const QUIET: Rule = ("quiet_hours", 0, "Deze niet-urgente gebeurtenis valt binnen de afgesproken stille uren.");

fn temperature<'p>(rule: &Obj<'p>, state: &Obj<'p>, sensor: &Obj<'p>, raw: &Obj<'p>, unit: &Obj<'p>)
    -> PyResult<(Rule, Obj<'p>)> {
    let py = rule.py();
    unit.hash()?; // Preserve TypeError for a malformed unhashable unit.
    if !unit.eq("°C")? && !unit.eq("C")? && !unit.eq("celsius")? {
        return Ok((("temperature_unit_rejected", 0, "Een temperatuurwaarde zonder toegestane Celsius-eenheid is onbruikbaar."), state.clone()));
    }
    // Sensor strings can contain Python-compatible numeric separators and Unicode digits.
    let builtins = py.import("builtins")?;
    let value = match raw.str().and_then(|s| builtins.call_method1("float", (s,))) {
        Ok(v) => v.extract::<f64>()?,
        Err(e) if e.is_instance_of::<PyTypeError>(py) || e.is_instance_of::<PyValueError>(py) =>
            return Ok((("temperature_value_rejected", 0, "De temperatuurwaarde is niet numeriek en wordt niet geïnterpreteerd."), state.clone())),
        Err(e) => return Err(e),
    };
    if !(-80.0..=80.0).contains(&value) {
        return Ok((("temperature_value_rejected", 0, "De temperatuurwaarde ligt buiten de toegestane meetgrens."), state.clone()));
    }
    let values = builtins.call_method1("dict", (state.getattr("temperature_values")?,))?;
    values.set_item(sensor.str()?, value)?;
    let inside = rule.getattr("inside_entity_id")?;
    let outside = rule.getattr("outside_entity_id")?;
    let fields = PyDict::new(py);
    let sorted = builtins.call_method1("sorted", (values.call_method0("items")?,))?;
    fields.set_item("temperature_values", builtins.call_method1("tuple", (sorted,))?)?;
    let decision = if !values.contains(&outside)? || !values.contains(&inside)? {
        ("temperature_pair_incomplete", 0, "Beide actuele temperatuurbronnen zijn nodig vóór een beslissing.")
    } else {
        let delta = values.get_item(inside)?.sub(values.get_item(outside)?)?;
        let threshold = rule.getattr("colder_by_celsius")?;
        if state.getattr("temperature_latched")?.is_truthy()? {
            if delta.le(threshold.sub(rule.getattr("reset_margin_celsius")?)?)? {
                fields.set_item("temperature_latched", false)?;
                ("temperature_hysteresis_reset", 0, "De temperatuurconditie is aantoonbaar gereset.")
            } else {
                ("temperature_hysteresis_hold", 0, "De gemelde temperatuurconditie blijft binnen haar hysteresisvenster.")
            }
        } else if delta.ge(threshold)? {
            fields.set_item("temperature_latched", true)?;
            ("temperature_threshold_crossed", 1, "Buiten werd voor het eerst aantoonbaar voldoende kouder dan binnen.")
        } else {
            ("temperature_below_threshold", 0, "De bewonersdrempel voor het temperatuurverschil is niet bereikt.")
        }
    };
    let next = py.import("dataclasses")?.call_method("replace", (state,), Some(&fields))?;
    Ok((decision, next))
}

#[pyfunction]
fn resident_attention<'p>(event: &Obj<'p>, policy: &Obj<'p>, state: &Obj<'p>, delivered: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = event.py();
    if delivered.lt(0)? { return Err(invalid("resident delivered-notification count is invalid")); }
    let payload = event.getattr("payload")?;
    let field = |key: &str| payload.call_method1("get", (key,));
    let entity = field("entity_id")?;
    let new = field("new_state")?;
    let class = field("device_class")?;
    if !entity.is_instance_of::<PyString>() || !new.is_instance_of::<PyString>() {
        return Ok(py.None().into_bound(py));
    }
    let decide = |(key, urgency, reason): Rule, next: &Obj<'p>| {
        let disposition = if urgency == 0 { "silence" } else { "model" };
        py.import(API)?.call_method1("ResidentAttentionDecision", (disposition, reason, urgency, next, key))
    };
    if class.is_instance_of::<PyString>() && policy.getattr("urgent_device_classes")?.contains(class)? && new.eq("on")? {
        return decide(("urgent_exception", 3, "Een vooraf toegestane urgente melder werd actief."), state);
    }
    let rule = policy.getattr("temperature_rule")?;
    let at = event.getattr("occurred_at")?;
    let over_budget = || delivered.ge(policy.getattr("notification_budget_per_day")?);
    let in_quiet = || quiet(&local_time(&at, policy)?, policy);
    let (candidate, next) = if !rule.is_none() && (entity.eq(rule.getattr("outside_entity_id")?)?
            || entity.eq(rule.getattr("inside_entity_id")?)?) {
        temperature(&rule, state, &entity, &new, &field("unit_of_measurement")?)?
    } else if policy.getattr("camera_incident_entities")?.contains(entity)? && new.eq("on")? {
        let start = state.getattr("camera_cluster_started_at")?;
        if !start.is_none() {
            let span = py.import("datetime")?.call_method1("timedelta", (0, policy.getattr("camera_coalesce_seconds")?))?;
            if at.sub(start)?.le(span)? {
                return decide(("camera_duplicate_coalesced", 0, "Deze cameratrigger valt binnen hetzelfde incidentcluster."), state);
            }
        }
        let fields = PyDict::new(py);
        fields.set_item("camera_cluster_started_at", &at)?;
        let next = py.import("dataclasses")?.call_method("replace", (state,), Some(&fields))?;
        (("camera_distinct_incident", 1, "Een nieuwe trigger van een expliciet toegestane camera verdient beoordeling."), next)
    } else {
        // Generic events check quiet hours first. State-changing rules prioritize the budget.
        if in_quiet()? { return decide(QUIET, state); }
        if over_budget()? { return decide(BUDGET, state); }
        return Ok(py.None().into_bound(py));
    };
    decide(if over_budget()? { BUDGET } else if in_quiet()? { QUIET } else { candidate }, &next)
}

type Route<'p> = (u8, Bound<'p, PyTuple>, bool, String, Obj<'p>, bool);

#[pyfunction]
fn attention_route<'p>(request: &Obj<'p>, env: &Obj<'p>, policy: &Obj<'p>, store: &Obj<'p>, now: &Obj<'p>)
    -> PyResult<Route<'p>> {
    let py = request.py();
    let calm = py.import(CALM)?;
    let channels = env.getattr("channels")?;
    let has = |name: &str| channels.getattr(name)?.is_truthy();
    let flag = |name: &str| request.getattr(name)?.is_truthy();
    let level = request.getattr("requested_tier")?;
    let safety = flag("is_safety_override")? || level.eq(4)? || {
        let class = request.getattr("device_class")?;
        if class.is_truthy()? {
            let code = class.call_method0("strip")?.call_method0("lower")?;
            code.is_truthy()? && (policy.getattr("urgent_device_classes")?.contains(&code)?
                || calm.getattr("DEFAULT_SAFETY_DEVICE_CLASSES")?.contains(&code)?)
        } else { false }
    };
    if safety {
        let mut selected = Vec::new();
        if has("has_voice_satellite")? { selected.push("voice"); }
        if has("has_wall_screen")? { selected.push("wall_card"); }
        else if has("has_web_dashboard")? { selected.push("web_card"); }
        if has("has_telegram")? { selected.push("telegram"); }
        if has("has_pocket_push")? { selected.push("pocket_push"); }
        if has("has_agentmail")? { selected.push("agentmail"); }
        if selected.is_empty() { selected.push("safety_override"); }
        return Ok((4, PyTuple::new(py, selected)?, false, "safety_override".into(), py.None().into_bound(py), false));
    }
    let principal = request.getattr("principal_id")?;
    let args = PyDict::new(py);
    args.set_item("principal_id", &principal)?;
    args.set_item("topic_key", request.getattr("topic_key")?)?;
    args.set_item("now", now)?;
    let bandit = store.call_method("evaluate_bandit", (), Some(&args))?;
    let outcome = |tier: u8, channel: &str, suppressed: bool, reason: &str, wait: bool| -> PyResult<Route<'p>> {
        Ok((tier, PyTuple::new(py, [channel])?, suppressed, reason.into(), bandit.clone(), wait))
    };
    let silent = |reason: &str| outcome(0, "digest", true, reason, false);
    if bandit.getattr("muted")?.is_truthy()? { return silent("topic_muted"); }
    let payload = request.getattr("action_payload")?;
    let timer = |name: &str| -> PyResult<bool> { Ok(payload.call_method1("get", (name,))?.is(PyBool::new(py, true))) };
    let requested = timer("personal_timer")? && timer("private_reminder")? && has("has_telegram")?
        && level.eq(2)? && (flag("requested_by_recipient")? || flag("requested_timer_return")?);
    let until = bandit.getattr("backoff_until")?;
    if !requested && !until.is_none() && now.lt(until)? { return silent("implicit_ignore_backoff"); }
    let penalty = bandit.getattr("tier_penalty")?.extract::<i64>()?;
    let mut tier = if requested { 2 } else {
        let requested_tier = py.import("builtins")?.call_method1("int", (level,))?.extract::<i64>()?;
        requested_tier.saturating_sub(penalty).clamp(0, 3)
    };
    let mut reasons = Vec::new();
    if !requested && penalty > 0 { reasons.push(format!("bandit_demoted_by_{penalty}")); }
    let reason = |items: &[String], default: &str| if items.is_empty() { default.to_owned() } else { items.join(",") };
    if tier == 0 {
        return outcome(0, "digest", false, &reason(&reasons, "silent_digest"), flag("wait_until_greeted")?);
    }
    let local = local_time(now, policy)?;
    let guest = env.getattr("guest_mode_active")?.is_truthy()?;
    let wait = tier == 1 && flag("wait_until_greeted")?;
    if quiet(&local, policy)? && !(wait && !guest && (has("has_wall_screen")? || has("has_web_dashboard")?)) {
        return silent("quiet_hours");
    }
    let mut count = env.getattr("notifications_delivered_today")?;
    if count.is_none() {
        let fields = PyDict::new(py);
        for name in ["hour", "minute", "second", "microsecond"] { fields.set_item(name, 0)?; }
        let midnight = local.call_method("replace", (), Some(&fields))?;
        let utc = py.import("datetime")?.getattr("UTC")?;
        let kw = PyDict::new(py);
        kw.set_item("principal_id", principal)?;
        kw.set_item("since_utc", midnight.call_method1("astimezone", (utc,))?)?;
        count = store.call_method("count_delivered_today", (), Some(&kw))?;
    }
    if count.ge(policy.getattr("notification_budget_per_day")?)? && !requested {
        return silent("daily_notification_budget");
    }
    if tier == 3 {
        let mut blocked = Vec::new();
        if !flag("time_sensitive")? { blocked.push("not_time_sensitive"); }
        if !env.getattr("resident_present")?.is(PyBool::new(py, true)) { blocked.push("resident_not_present"); }
        if guest { blocked.push("guest_mode_active"); }
        if env.getattr("media_playing")?.is_truthy()? { blocked.push("media_playing"); }
        if env.getattr("active_voice_session")?.is_truthy()? { blocked.push("active_voice_session"); }
        if env.getattr("conversation_silence_seconds")?.lt(calm.getattr("VOICE_MIN_SILENCE_SECONDS")?)? {
            blocked.push("conversation_active");
        }
        if !has("has_voice_satellite")? { blocked.push("no_voice_satellite"); }
        if blocked.is_empty() { return outcome(3, "voice", false, &reason(&reasons, "calm_voice_prompt"), false); }
        tier = 2;
        reasons.push(format!("voice_demoted:{}", blocked.join("+")));
    }
    if tier == 1 && !guest {
        let channel = if has("has_wall_screen")? { "wall_card" }
            else if has("has_web_dashboard")? { "web_card" }
            else if has("has_pocket_push")? { "pocket_push" }
            else if has("has_telegram")? { "telegram" }
            else if has("has_agentmail")? { "agentmail" }
            else { "digest" };
        return outcome(u8::from(channel != "digest"), channel, false, &reason(&reasons, "glanceable_card"), wait);
    }
    let (effective, channel) = if has("has_telegram")? { (2, "telegram") }
        else if has("has_pocket_push")? { (2, "pocket_push") }
        else if has("has_agentmail")? { (2, "agentmail") }
        else if !guest && has("has_web_dashboard")? { (1, "web_card") }
        else { (0, "digest") };
    if tier == 1 {
        if effective == 0 { return silent("guest_mode_shielded"); }
        reasons.push("guest_shield_rerouted_private".into());
    }
    let hidden = effective == 0 && guest;
    let fallback = if hidden { "guest_mode_shielded" } else { "personal_notification" };
    outcome(effective, channel, hidden, &reason(&reasons, fallback), false)
}

fn fields(value: &Obj<'_>, keys: &[&str]) -> PyResult<bool> {
    let Ok(data) = value.cast::<PyDict>() else { return Ok(false); };
    if data.len() != keys.len() { return Ok(false); }
    for key in keys {
        if !data.contains(*key)? { return Ok(false); }
    }
    Ok(true)
}

fn digest(value: &Obj<'_>) -> bool {
    let Ok(s) = value.cast::<PyString>() else { return false; };
    let text = s.to_string_lossy();
    text.len() == 64 && text.bytes().all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
}

#[pyfunction]
fn attention_source_watch<'p>(value: &Obj<'p>, decided: &Obj<'p>, observed: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = value.py();
    if !fields(value, &["source_event_id", "source_sha256", "selected_at", "binding"])? {
        return Err(invalid("attention source watch fields differ"));
    }
    let id = value.get_item("source_event_id")?;
    if !id.is_instance_of::<PyString>() || id.is_empty()? || id.len()? > 240
        || !id.eq(id.call_method0("strip")?)? || id.str()?.to_string_lossy().bytes().any(|c| c.is_ascii_control())
        || !digest(&value.get_item("source_sha256")?) {
        return Err(invalid("attention source watch identity differs"));
    }
    let at = value.get_item("selected_at")?;
    if !at.is_instance_of::<PyString>() { return Err(invalid("attention source watch time differs")); }
    let stamps = py.import(STAMPS)?;
    let selected = stamps.call_method1("parse_utc_timestamp", (at,))?;
    let datetime = py.import("datetime")?.getattr("datetime")?;
    for clock in [decided, observed] {
        if !clock.is_instance(&datetime)? { return Err(invalid("attention source watch clock differs")); }
        stamps.call_method1("require_utc_second", (clock, "attention source watch"))?;
    }
    if !selected.eq(decided)? || observed.gt(selected)? {
        return Err(invalid("attention source watch chronology differs"));
    }
    let source = py.import("eva.application.sensory")?.getattr("SensoryAttentionSource")?;
    let binding = value.get_item("binding")?;
    let err = || invalid("attention source watch binding fields differ");
    let data = binding.cast::<PyDict>().map_err(|_| err())?;
    let required = py.import("dataclasses")?.call_method1("fields", (&source,))?;
    if data.len() != required.len()? { return Err(err()); }
    for field in required.try_iter()? {
        if !data.contains(field?.getattr("name")?)? { return Err(err()); }
    }
    source.call((), Some(data))?;
    Ok(value.clone())
}

#[pyfunction]
fn attention_reference<'p>(value: &Obj<'p>, prefix: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = value.py();
    if !fields(value, &["source_thread_id", "source_event_id", "source_decision_sequence",
        "source_decision_sha256", "source_occurred_at", "origin_thread_id", "origin_occurred_at",
        "requested_at", "effective_at", "reason"])? {
        return Err(invalid("attention provenance fields differ"));
    }
    let err = || invalid("attention provenance identity differs");
    for name in ["source_thread_id", "origin_thread_id"] {
        let thread = value.get_item(name)?;
        if !thread.is_instance_of::<PyString>() || !thread.call_method1("startswith", (prefix,))?.is_truthy()?
            || thread.len()? > 256 { return Err(err()); }
    }
    let seq = value.get_item("source_decision_sequence")?;
    if !value.get_item("source_event_id")?.eq(value.get_item("source_thread_id")?.call_method1("removeprefix", ("sensory:",))?)?
        || !seq.is_exact_instance_of::<PyInt>() || seq.lt(2)?
        || !digest(value.get_item("source_decision_sha256")?.str()?.as_any()) {
        return Err(err());
    }
    let data = PyDict::new(py);
    data.set_item("at", value.get_item("requested_at")?)?;
    data.set_item("reason", value.get_item("reason")?)?;
    let choice = py.import(API)?.getattr("NextAttention")?.call_method1("from_payload", (data,))?;
    let stamps = py.import(STAMPS)?;
    let parse = |name: &str| stamps.call_method1("parse_utc_timestamp", (value.get_item(name)?,));
    let source = parse("source_occurred_at")?;
    parse("origin_occurred_at")?;
    let effective = parse("effective_at")?;
    if effective.lt(choice.getattr("at")?)? || effective.le(source)? {
        return Err(invalid("attention provenance time differs"));
    }
    Ok(value.clone())
}

use super::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(initiative_calendar_member, m)?)?;
    m.add_function(wrap_pyfunction!(initiative_escalation, m)?)?;
    m.add_function(wrap_pyfunction!(initiative_calendar_rows, m)?)?;
    m.add_function(wrap_pyfunction!(initiative_house_due, m)?)
}

pub(crate) enum Poll {
    Mail,
    House,
}

impl Poll {
    fn fields(&self) -> (&'static str, &'static str) {
        match self {
            Self::Mail => ("_last_mail_poll", "_mail_poll_interval"),
            Self::House => ("_last_house_hook", "_house_hook_interval"),
        }
    }

    pub(crate) fn due(&self, worker: &Obj<'_>, now: &Obj<'_>) -> PyResult<bool> {
        let (field, interval) = self.fields();
        let last = worker.getattr(field)?;
        Ok(last.is_none()
            || delta_seconds(now, &last)? >= worker.getattr(interval)?.extract::<f64>()?)
    }

    pub(crate) fn reserve(&self, worker: &Obj<'_>, now: &Obj<'_>) -> PyResult<bool> {
        let lock = worker.getattr("_state_lock")?;
        lock.call_method0("acquire")?;
        let result = self.due(worker, now).and_then(|due| {
            if due {
                worker.setattr(self.fields().0, now)?;
            }
            Ok(due)
        });
        lock.call_method0("release")?;
        result
    }
}

pub(crate) fn initiative_render<'p>(template: &Obj<'p>, context: &Obj<'p>) -> PyResult<Obj<'p>> {
    let mut text = template.clone();
    for key in [
        "subject",
        "sender",
        "summary",
        "entity_id",
        "new_state",
        "topic",
        "person_name",
    ] {
        let value = get(context, key)?;
        if !value.is_none() {
            text = text.call_method1("replace", (format!("{{{key}}}"), value.str()?))?;
        }
    }
    Ok(text)
}

#[pyfunction]
fn initiative_house_due(
    local: &Obj<'_>,
    state: &Obj<'_>,
    ts: f64,
) -> PyResult<(Option<String>, bool)> {
    let hour: u8 = local.getattr("hour")?.extract()?;
    let day: String = local.call_method1("strftime", ("%Y-%m-%d",))?.extract()?;
    let nightly = (3..5).contains(&hour) && !state.get_item("last_sleep_day")?.eq(&day)?;
    let health = (7..22).contains(&hour)
        && ts - state.get_item("last_aide2_ts")?.extract::<f64>()? >= 14_400.0;
    Ok((nightly.then_some(day), health))
}

/// The adapter holds its local lock only during reservation. Every permitted
/// read resolves the active member again; a missed lookup never consumes a slot.
#[pyfunction]
fn initiative_calendar_member<'p>(
    polls: &Dict<'p>,
    principal: &Obj<'p>,
    now: &Obj<'p>,
    dir: &Obj<'p>,
) -> PyResult<Option<(Obj<'p>, bool)>> {
    if let Some(last) = polls.get_item(principal)? {
        if (0.0..30.0).contains(&delta_seconds(now, &last)?) {
            return Ok(None);
        }
    }
    let py = now.py();
    let hh = py
        .import("eva.application.household_head_settings")?
        .call_method1("HouseholdHeadSettings", (dir,))?;
    if !hh
        .getattr("state_file")?
        .call_method0("is_file")?
        .is_truthy()?
    {
        return Ok(None);
    }
    let status = hh.call_method0("status")?;
    if !status.is_truthy()? {
        return Ok(None);
    }
    let members = get(&status, "members")?;
    if !members.is_truthy()? {
        return Ok(None);
    }
    let mut owner = None;
    let mut names = Vec::new();
    let target = principal.str()?.into_any();
    for row in members.try_iter()? {
        let row = row?;
        if !row.is_instance_of::<PyDict>() {
            continue;
        }
        let name: String = row
            .call_method1("get", ("display_name", ""))?
            .str()?
            .call_method0("strip")?
            .call_method0("casefold")?
            .extract()?;
        if owner.is_none() {
            let id = get(&row, "principal_id")?;
            if id.is_truthy()?
                && id.str()?.as_any().eq(&target)?
                && get(&row, "status")?.str()?.as_any().eq("active")?
            {
                owner = Some((row, name.clone()));
            }
        }
        names.push(name);
    }
    let Some((member, name)) = owner else {
        return Ok(None);
    };
    polls.set_item(principal, now)?;
    Ok(Some((
        member,
        !name.is_empty() && names.iter().filter(|n| **n == name).count() == 1,
    )))
}

#[pyfunction]
fn initiative_calendar_rows<'p>(
    events: &Obj<'p>,
    tz: &Obj<'p>,
    parse: &Obj<'p>,
) -> PyResult<Bound<'p, PyList>> {
    let py = events.py();
    let result = PyList::empty(py);
    for row in events.try_iter()? {
        let row = row?;
        if !row.is_instance_of::<PyDict>() {
            continue;
        }
        let start = parse.call1((&row, tz))?;
        if start.is_none() {
            continue;
        }
        let pick = |keys: &[&str]| -> PyResult<Obj<'p>> {
            for name in keys {
                let v = get(&row, name)?;
                if v.is_truthy()? {
                    return Ok(v.str()?.into_any());
                }
            }
            Ok(PyString::new(py, "").into_any())
        };
        result.append(args!(py, "uid"=>pick(&["uid","id","summary"])?,
            "summary"=>pick(&["summary","title"])?, "start"=>start.call_method0("isoformat")?))?;
    }
    Ok(result)
}

#[pyfunction]
fn initiative_escalation<'p>(
    trigger: &Obj<'p>,
    text: &Obj<'p>,
    context: &Obj<'p>,
    request: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = trigger.py();
    let raw = trigger.getattr("action_payload")?;
    let payload = match raw.cast::<PyDict>() {
        Ok(d) => d.copy()?,
        Err(_) => PyDict::new(py),
    };
    let config = trigger.getattr("match_config")?;
    let kind = trigger.getattr("trigger_kind")?;
    let principal = trigger.getattr("principal_id")?;
    let one_shot = kind.eq("one_shot")?;
    let timer = one_shot && trigger.getattr("execution_mode")?.eq("deterministic")?;
    let condition = (kind.eq("ha_state")? || kind.eq("arrival")?)
        && get(
            &config.call_method1("get", ("_condition", PyDict::new(py)))?,
            "status",
        )?
        .eq("confirmed")?;
    let private = condition || one_shot || kind.eq("cron")? || kind.eq("calendar")?;
    let fires = config.call_method1("get", ("_fires", PyList::empty(py)))?;
    let postponed = fires.len()? >= 2
        && one_shot
        && fires.get_item(-2)?.get_item("state")?.eq("delivered")?
        && fires
            .get_item(-2)?
            .get_item("token")?
            .eq(get(&config, "_postponed_after")?)?;
    let tier = get(payload.as_any(), "requested_tier")?;
    let tier = if !tier.is_instance_of::<PyInt>() || tier.is_instance_of::<PyBool>() {
        2
    } else if tier.lt(0)? {
        0
    } else if tier.gt(4)? {
        4
    } else {
        tier.extract::<u8>()?
    };
    let name = trigger.getattr("name")?;
    let topic = get(payload.as_any(), "topic_key")?;
    let topic = if topic.is_truthy()? {
        topic.str()?.into_any()
    } else {
        PyString::new(py, &format!("trigger:{}:{}", kind.str()?, name.str()?)).into_any()
    };
    let mut device = get(context, "device_class")?;
    if !device.is_truthy()? {
        device = get(payload.as_any(), "device_class")?;
    }
    if device.is_truthy()? {
        device = device.str()?.call_method0("strip")?;
    }
    let safety = get(payload.as_any(), "is_safety_override")?.is_truthy()?
        || get(context, "is_safety_override")?.is_truthy()?;
    let sensitive = get(payload.as_any(), "time_sensitive")?.is_truthy()?
        || kind.eq("arrival")?
        || kind.eq("calendar")?;
    payload.set_item("private_reminder", private)?;
    payload.set_item("personal_timer", timer)?;
    payload.set_item(
        "private_fire",
        if private && fires.is_truthy()? {
            Some(fires.get_item(-1)?.get_item("token")?)
        } else {
            None
        },
    )?;
    let fields = args!(py,
        "requested_by_recipient"=>timer && get(&config, "_requested_by_recipient")?.eq(&principal)?,
        "requested_timer_return"=>postponed, "principal_id"=>principal,
        "topic_key"=>topic.call_method0("strip")?.get_item(pyo3::types::PySlice::new(py, 0, 120, 1))?,
        "title"=>name, "body"=>text, "requested_tier"=>tier, "is_safety_override"=>safety,
        "device_class"=>device.is_truthy()?.then_some(device), "time_sensitive"=>sensitive,
        "wait_until_greeted"=>get(payload.as_any(), "wait_until_greeted")?.is_truthy()?,
        "action_payload"=>payload);
    request.call((), Some(&fields))
}

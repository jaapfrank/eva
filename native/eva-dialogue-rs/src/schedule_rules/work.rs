use super::*;
const BIND: &str = "eva.adapters.postgres.scheduled_work_failure";
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        schedule_request,
        schedule_selector,
        schedule_pin,
        schedule_digest,
        schedule_view,
        scheduled_login_bind,
        scheduled_login_current,
        scheduled_login_key
    )
}

#[pyfunction]
fn schedule_selector<'p>(value: &Obj<'p>) -> PyResult<Dict<'p>> {
    let bad = || fail("watch requires an action name and a pointer");
    let selection = value.cast::<PyDict>().map_err(|_| bad())?;
    if !exact(selection, &["action_name", "pointer"])? || !valid_text(&get(value, "action_name")?, 128)? {
        return Err(bad());
    }
    let pointer = get(value, "pointer")?;
    if !pointer.is_instance_of::<PyString>() || pointer.len()? > 256 {
        return Err(bad());
    }
    value.py().import("eva.application.effect_verification")?.call_method1("_pointer_tokens", (pointer,))?;
    selection.copy()
}

#[pyfunction]
pub(super) fn schedule_digest<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
    if !value.extract::<String>().is_ok_and(|s| digest(&s)) {
        return Err(fail("invalid source fingerprint"));
    }
    Ok(value.clone())
}

#[pyfunction]
fn schedule_pin(watch: &Dict<'_>, pin: &Obj<'_>) -> PyResult<()> {
    let bad = || fail("watch source differs from the requested selector");
    if !pin.is_instance_of::<PyDict>() {
        return Err(bad());
    }
    for (k, v) in watch.iter() {
        if !pin.call_method1("get", (k,))?.eq(v)? {
            return Err(bad());
        }
    }
    schedule_digest(&get(pin, "sha256")?)?;
    if pin.contains("binding_sha256")? {
        schedule_digest(&pin.get_item("binding_sha256")?)?;
    }
    canonical(pin)?;
    Ok(())
}

pub(super) fn schedule_watch_state<'p>(
    request: &Obj<'p>,
    baseline: &Obj<'p>,
    observed: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<Dict<'p>> {
    // An authenticated source must first establish its baseline silently.
    let status = if observed.is_none() {
        "unavailable"
    } else if observed.eq(baseline)?
        || ((request.contains("website")? || request.contains("login")?) && baseline.eq("0".repeat(64))?)
    {
        "unchanged"
    } else {
        "changed"
    };
    Ok(fields!(request.py(),"sha256"=>if observed.is_truthy()?{observed}else{baseline},"status"=>status,
        "checked_at"=>now.call_method0("isoformat")?.call_method1("replace",("+00:00","Z"))?))
}

#[pyfunction]
fn scheduled_login_bind<'p>(svc: &Obj<'p>, turn: &Obj<'p>, request: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = svc.py();
    let api = py.import(LOGIN)?;
    let receipt =
        api.call_method1("LoginReceipts", (svc.getattr("watch_source")?,))?.call_method1("find", (turn,))?;
    let args = receipt.get_item(1)?;
    let pin = api
        .call_method1("_proof", (svc,))?
        .call_method1("pending", (&args, receipt.get_item(2)?, turn.getattr("occurred_at")?))?;
    if !pin.get_item("service_id")?.eq(request.get_item("after_login")?)? {
        return Err(fail("Login target differs"));
    }
    let selection = get(request, "watch")?;
    let kind = args.get_item("service_kind")?;
    if selection.is_truthy()? {
        if !selection.get_item("action_name")?.eq("use_vault_service")? {
            return Err(fail("An authenticated watch needs its fixed service reader"));
        }
        api.call_method1(
            "validate_selection",
            (&kind, args.get_item("auth_mode")?, selection.get_item("pointer")?),
        )?;
    }
    Ok(fields!(py,"action"=>receipt.get_item(0)?,"identity"=>receipt.get_item(3)?,"pin"=>pin,"kind"=>kind))
}

#[pyfunction]
fn scheduled_login_current<'p>(
    svc: &Obj<'p>,
    turn: &Obj<'p>,
    request: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let api = svc.py().import(LOGIN)?;
    let login = request.get_item("login")?;
    let pin = login.get_item("pin")?;
    let binding = api.call_method1("_proof", (svc,))?.call_method1("verified", (&pin,))?;
    if binding.is_none() {
        return Ok(None);
    }
    let receipt = api
        .call_method1("LoginReceipts", (svc.getattr("watch_source")?,))?
        .call_method1("resolve", (turn, login.get_item("action")?))?;
    if !receipt.get_item(2)?.eq(login.get_item("identity")?)?
        || !receipt.get_item(0)?.get_item("service_id")?.eq(request.get_item("after_login")?)?
        || !receipt
            .get_item(1)?
            .get_item("request")?
            .get_item("request_id")?
            .eq(pin.get_item("request_id")?)?
    {
        return Err(fail("Login does not belong to this turn"));
    }
    Ok(Some(schedule_digest(&binding)?))
}

#[pyfunction]
fn scheduled_login_key(turn: &Obj<'_>, service_id: &Obj<'_>) -> PyResult<String> {
    let py = turn.py();
    if !py.import("eva.application.channel_routes")?.call_method1("private_text", (turn,))?.is_truthy()?
        || !py
            .import("eva.application.background_execution")?
            .call_method1("background_execution_namespace", (turn,))?
            .is_none()
        || !valid_text(service_id, usize::MAX)?
    {
        return Err(custom(
            &py.import(LOGIN)?.getattr("UnverifiedLogin")?,
            "A private owner text request is required",
        ));
    }
    let identity = PyList::empty(py);
    for field in ["tenant_id", "installation_id", "principal_id", "conversation_id", "message_id"] {
        identity.append(turn.getattr(field)?)?;
    }
    identity.append(service_id)?;
    Ok(format!("login:{}", checksum(&identity)?.str()?))
}

fn grant<'p>(profile: &Obj<'p>) -> PyResult<Obj<'p>> {
    checksum(&profile.call_method0("grant")?.call_method0("to_payload")?)
}

#[pyfunction]
fn schedule_request<'p>(
    scheduler: &Obj<'p>,
    turn: &Obj<'p>,
    request_key: &Obj<'p>,
    raw: &Obj<'p>,
    resume: bool,
    wait: bool,
) -> PyResult<Obj<'p>> {
    let py = scheduler.py();
    let svc = scheduler.getattr("service")?;
    svc.call_method1("validate_authority", (turn,))?;
    let adapter = scheduler.getattr("audience_adapter")?;
    if wait && !resume {
        return Err(fail("waiting for stop requires resumption"));
    }
    if !request_key.is_instance_of::<PyString>() || !(1..=2048).contains(&request_key.len()?) {
        return Err(fail("schedule request key is invalid"));
    }
    let field = if resume { "work_id" } else { "task" };
    let bad = || fail("scheduled work requires its task or work ID and exact UTC time");
    let input = raw.cast::<PyDict>().map_err(|_| bad())?;
    for (k, _) in input.iter() {
        let key = k.extract::<String>().map_err(|_| bad())?;
        if key != field
            && !matches!(
                key.as_str(),
                "run_at"
                    | "after_work_id"
                    | "after_schedule_id"
                    | "repeat_minutes"
                    | "watch"
                    | "after_login"
                    | "website_url"
                    | "website_action"
            )
        {
            return Err(bad());
        }
    }
    let task = get(raw, field)?;
    let site = input.contains("website_url")?;
    if (input.contains("website_action")? && !site)
        || !valid_text(&task, usize::MAX)?
        || task.call_method0("encode")?.len()? > if resume { 240 } else { 8192 }
    {
        return Err(bad());
    }
    let immediate = get(raw, "run_at")?.eq("now")?;
    if immediate {
        if resume || !exact(input, &["task", "run_at"])? {
            return Err(fail("now requires an independent private one-time task"));
        }
        join::private(turn, &adapter)?;
    }
    let mut keys = Vec::new();
    for k in ["after_work_id", "after_schedule_id"] {
        if input.contains(k)? {
            keys.push(k.to_owned());
        }
    }
    let login = input.contains("after_login")?;
    let mut key = request_key.extract::<String>()?;
    if site {
        key = py.import(SITE)?.call_method1("identity", (scheduler, turn, raw, resume))?.extract()?;
    }
    if login {
        if resume || !keys.is_empty() || !adapter.is_none() || svc.getattr("digital_profile")?.is_none() {
            return Err(custom(
                &py.import(LOGIN)?.getattr("UnverifiedLogin")?,
                "Login requires private digital work",
            ));
        }
        key = scheduled_login_key(turn, &raw.get_item("after_login")?)?;
    }
    let request = crate::scheduling::schedule_normalize(input)?;
    let repeat = get(&request, "repeat_minutes")?.is_truthy()?;
    if request.contains("repeat_minutes")? {
        let id = turn.getattr("conversation_id")?.extract::<String>()?;
        if !repeat
            || resume
            || !keys.is_empty()
            || !adapter.is_none()
            || !turn.getattr("project_id")?.is_none()
            || !turn.getattr("observation_binding")?.is_none()
            || !turn.getattr("media_context")?.is_none()
            || !(id.starts_with("dashboard:") || id.starts_with("telegram:"))
            || id.starts_with("telegram:-")
        {
            return Err(fail("repetition requires an independent private owner task and a valid interval"));
        }
    }
    if request.contains("watch")? && !repeat {
        return Err(fail("watch requires a private recurring task"));
    }
    let joined = join::schedule_predecessors(&request, keys.clone(), turn, resume, &adapter)?;
    let explicit = request.contains("run_at")?;
    if !explicit && keys.is_empty() && !login && !site {
        return Err(fail("an independent start requires its UTC time"));
    }
    let run_at = if immediate || !explicit { turn.getattr("occurred_at")? } else { get(&request, "run_at")? };
    let due = parse(&run_at)?;
    let thread = format!("{}{}", scheduler.getattr("prefix")?.str()?, hash(py, key.as_bytes())?);
    let binding = if adapter.is_none() {
        py.import(BIND)?.call_method1("schedule_return_binding", (&svc, turn))?
    } else {
        adapter.call_method1("return_binding", (turn,))?
    };
    let pinned = joined || immediate || repeat || login || site;
    if pinned && (binding.is_none() || svc.getattr("digital_profile")?.is_none()) {
        return Err(fail("scheduled work requires a current private return channel"));
    }
    let data = fields!(py,"return_binding"=>binding,"source"=>py.import("dataclasses")?.call_method1("asdict",(turn,))?,
        "operation"=>if resume{"resume"}else{"digital"},field=>task,"run_at"=>run_at);
    if immediate {
        data.set_item("immediate", true)?;
    }
    if wait {
        data.set_item("wait_for_stop", true)?;
    }
    if pinned {
        data.set_item("grant_sha256", grant(&svc.getattr("digital_profile")?)?)?;
    }
    for k in [
        "repeat_minutes",
        "grace_minutes",
        "after_work_id",
        "after_schedule_id",
        "website_url",
        "website_action",
        "after_login",
    ] {
        if let Some(value) = request.get_item(k)? {
            data.set_item(k, value)?;
        }
    }
    if !adapter.is_none() {
        data.set_item(
            "audience_context",
            adapter.call_method1("request_context", (turn, &request, resume))?,
        )?;
    }
    if site && repeat {
        data.set_item("watch", fields!(py,"action_name"=>"website_read","pointer"=>""))?;
    } else if !site && request.contains("watch")? {
        data.set_item("watch", schedule_selector(&get(&request, "watch")?)?)?;
    }
    let save = |explicit: bool| {
        scheduler.call_method(
            "_save_schedule",
            (&thread, &data, &due),
            Some(&fields!(py,"explicit"=>explicit)),
        )
    };
    // Check an existing reservation before any connector access. The adapter
    // releases its transaction before binding the source and rechecks on save.
    if site || login || data.contains("watch")? {
        let existing = save(!site && (!login || explicit))?;
        if !existing.is_none() {
            return Ok(existing);
        }
        if site || login {
            let (field, bound) = if site {
                (
                    "website",
                    py.import(SITE)?.call_method1(
                        "bind",
                        (scheduler, turn, get(&request, "website_url")?, get(&request, "website_action")?),
                    )?,
                )
            } else {
                ("login", py.import(LOGIN)?.call_method1("bind", (&svc, turn, &data))?)
            };
            data.set_item(field, &bound)?;
            if data.contains("watch")? {
                let pin = get(&data, "watch")?.cast::<PyDict>()?.copy()?;
                pin.set_item("sha256", "0".repeat(64))?;
                pin.set_item("binding_sha256", checksum(&bound)?)?;
                data.set_item("watch_pin", pin)?;
            }
        } else {
            data.set_item(
                "watch_pin",
                py.import(WATCH)?.call_method1("pin_source", (&svc, turn, get(&data, "watch")?))?,
            )?;
        }
    }
    save(!immediate && explicit)
}

pub(super) fn schedule_cycle<'p>(
    scheduler: &Obj<'p>,
    conn: &Obj<'p>,
    request: &Dict<'p>,
    previous: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = scheduler.py();
    for (field, api, method) in [("website", SITE, "status"), ("login", LOGIN, "dependency")] {
        if request.contains(field)? {
            let result = py.import(api)?.call_method1(method, (scheduler, request))?;
            if !result.get_item("state")?.eq("none")? {
                return Ok(result);
            }
        }
    }
    if !get(request, "repeat_minutes")?.is_truthy()? {
        return join::schedule_resolve(scheduler, conn, request);
    }
    if !scheduler.call_method1("_series_current", (request,))?.is_truthy()? {
        return Ok(fields!(py,"state"=>"blocked","reason"=>"De bevoegdheden, het budget of het privégesprek zijn gewijzigd.").into_any());
    }
    if !previous.is_none() {
        let one = request.copy()?;
        one.set_item("after_work_id", previous)?;
        let prior = join::schedule_resolve(scheduler, conn, &one)?;
        if !prior.get_item("state")?.eq("ready")?
            || !scheduler
                .call_method1("_load_work", (prior.get_item("work_id")?, request))?
                .getattr("retention_until")?
                .le(scheduler.getattr("service")?.call_method0("now")?)?
        {
            return Ok(prior);
        }
    }
    Ok(fields!(py,"state"=>"none").into_any())
}

#[pyfunction]
fn schedule_view<'p>(
    scheduler: &Obj<'p>,
    conn: &Obj<'p>,
    row: &Obj<'p>,
    request: &Dict<'p>,
    reason: &Obj<'p>,
) -> PyResult<Dict<'p>> {
    let py = scheduler.py();
    let phase = row.getattr("phase")?;
    let scheduled = phase.eq("scheduled")?;
    let launching = phase.eq("launching")?;
    let active = scheduled || launching;
    let pending = scheduled && row.getattr("revision")?.eq(1)?;
    let website = request.contains("website")?;
    let login = request.contains("login")?;
    let dep = if website && pending {
        let d = fields!(py,"state"=>"waiting","website_login"=>"pending");
        if request.contains("website_action")? {
            let permission = get(request, "website")?.call_method1("get", ("permission", PyDict::new(py)))?;
            d.set_item(
                "website_action",
                if get(&permission, "allowed")?.is_truthy()? {
                    "checking_permission"
                } else {
                    "local_confirmation_required"
                },
            )?;
        }
        d.into_any()
    } else if scheduled && login {
        py.import(LOGIN)?.call_method1("dependency", (scheduler, request))?
    } else if scheduled {
        join::schedule_resolve(scheduler, conn, request)?
    } else {
        fields!(py,"state"=>"none").into_any()
    };
    dep.call_method1("pop", ("result", py.None()))?;
    let repeat = get(request, "repeat_minutes")?.is_truthy()?;
    let next = if repeat && active {
        row.getattr("deadline")?.call_method0("isoformat")?.call_method1("replace", ("+00:00", "Z"))?
    } else {
        request.as_any().get_item("run_at")?
    };
    let show = (repeat && !launching)
        || phase.eq("dispatched")?
        || phase.eq("stop_pending")?
        || phase.eq("chain_stopped")?;
    let out = py
        .import("eva.adapters.postgres.scheduled_catchup")?
        .call_method1("view", (conn, scheduler.getattr("scope")?, row, request))?
        .cast_into::<PyDict>()?;
    let info = fields!(py,"schedule_id"=>row.getattr("thread_id")?,"state"=>&phase,"dependency"=>dep,
        "block_reason"=>reason,"after_work_id"=>get(request,"after_work_id")?,"after_schedule_id"=>get(request,"after_schedule_id")?,
        "run_at"=>next,"task"=>get(request,"task")?,"resume_work_id"=>get(request,"work_id")?,
        "work_id"=>if show{Some(row.getattr("operation_id")?)}else{None},"can_cancel"=>active);
    out.call_method1("update", (info,))?;
    if website {
        let status = if pending {
            "pending".to_owned()
        } else if phase.eq("blocked")? || phase.eq("cancelled")? {
            phase.extract()?
        } else {
            "verified".to_owned()
        };
        out.set_item("website_login", status)?;
    }
    if login {
        out.set_item("after_login", request.as_any().get_item("after_login")?)?;
    }
    Ok(out)
}

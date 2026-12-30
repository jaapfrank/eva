//! Reject invalid owner inputs before creating a durable action. Admission
//! itself still checks the current owner, grant and scheduler transaction.
use super::*;

const BACKGROUND: &str = "eva.application.background_execution";
const SITE: &str = "eva.operations.website_action";
const URL: &str = "eva.operations.website_browser";
fn reject<T>(py: Python<'_>, field: &str, prompt: &str) -> PyResult<T> {
    Err(PyErr::from_value(
        py.import(CONVERSATION)?
            .getattr("ConversationActionInputRejected")?
            .call(((field,),), Some(&dict!(py,"prompt"=>prompt)))?,
    ))
}
fn require_private(turn: &Obj<'_>) -> PyResult<()> {
    if !turn
        .py()
        .import("eva.application.channel_routes")?
        .call_method1("private_text", (turn,))?
        .is_truthy()?
    {
        return conflict(turn.py(), "this action requires the private owner text channel");
    }
    Ok(())
}
#[pyfunction]
fn delegation_revoke(turn: &Obj<'_>, url: &Obj<'_>) -> PyResult<()> {
    let py = turn.py();
    require_private(turn)?;
    if !py.import(BACKGROUND)?.call_method1("background_execution_namespace", (turn,))?.is_none() {
        return conflict(py, "a background worker cannot change website permissions");
    }
    let valid = py.import(URL)?.call_method1("validate_url", (url,)).and_then(|_| {
        py.import(SITE)?.call_method1("requests_revocation", (turn.getattr("text")?, url))?.is_truthy()
    });
    match valid{
        Ok(true)=>Ok(()),
        Err(e) if !e.is_instance_of::<PyValueError>(py)=>Err(e),
        _=>reject(py,"website_url","Trek alleen in op uitdrukkelijk verzoek. Gebruik het exacte HTTPS-adres uit dit bericht zonder inloggegevens, parameters of fragment. Vraag bij twijfel om het adres van de pagina.")
    }
}
const SCHEDULE_KEYS: &[&str] = &[
    "task",
    "website_url",
    "website_action",
    "after_login",
    "run_at",
    "after_work_id",
    "after_schedule_id",
    "repeat_minutes",
    "repeat_basis",
    "watch",
];
fn independent_task(schedule: &Obj<'_>) -> PyResult<bool> {
    let task = get(schedule, "task")?;
    if !nonempty(&task)? || task.call_method0("encode")?.len()? > 8192 {
        return Ok(false);
    }
    for k in schedule.try_iter()? {
        if !k?.extract::<String>().is_ok_and(|s| SCHEDULE_KEYS.contains(&s.as_str())) {
            return Ok(false);
        }
    }
    Ok(true)
}
fn site(
    turn: &Obj<'_>,
    schedule: &Obj<'_>,
    url: &Obj<'_>,
    action: &Obj<'_>,
    interval: &Obj<'_>,
    basis: &Obj<'_>,
) -> PyResult<bool> {
    let py = turn.py();
    if !url.is_instance_of::<PyString>() {
        return Ok(false);
    }
    py.import(URL)?.call_method1("validate_url", (url,))?;
    for k in ["watch", "run_at", "after_login", "after_work_id", "after_schedule_id"] {
        if !get(schedule, k)?.is_none() {
            return Ok(false);
        }
    }
    if !action.is_none() {
        if !independent_task(schedule)? || !interval.is_none() || !basis.is_none() {
            return Ok(false);
        }
        py.import(SITE)?.call_method1("validate_action", (url, action, turn.getattr("text")?))?;
    }
    Ok(true)
}
fn checked<T>(py: Python<'_>, result: PyResult<T>, message: &str) -> PyResult<T> {
    match result {
        Err(e) if e.is_instance_of::<PyValueError>(py) => {
            let conflict =
                PyErr::from_value(py.import(CONVERSATION)?.call_method1("ConversationConflict", (message,))?);
            conflict.set_cause(py, Some(e));
            Err(conflict)
        }
        other => other,
    }
}
#[pyfunction]
fn delegation_schedule(turn: &Obj<'_>, operation: &str, schedule: &Obj<'_>) -> PyResult<()> {
    let py = turn.py();
    let Ok(data) = schedule.cast::<PyDict>() else { return Ok(()) };
    let digital = operation == "schedule_digital";
    let join = py.import("eva.adapters.postgres.scheduled_join")?;
    if get(schedule, "run_at")?.eq("now")? {
        require_private(turn)?;
        let msg = "an immediate task must be independent";
        if !digital {
            return conflict(py, msg);
        }
        for (k, v) in data.iter() {
            if !v.is_none() && k.ne("task")? && k.ne("run_at")? {
                return conflict(py, msg);
            }
        }
    }
    if join.call_method1("group", (schedule,))?.is_truthy()? {
        let mut keys = Vec::new();
        for k in ["after_work_id", "after_schedule_id"] {
            if !get(schedule, k)?.is_none() {
                keys.push(k)
            }
        }
        checked(
            py,
            join.call_method1("validate", (schedule, keys, turn, !digital, py.None())),
            "a combined step requires distinct predecessor IDs",
        )?;
    }
    if !["repeat_minutes", "repeat_basis", "watch", "website_url", "website_action", "grace_minutes"]
        .iter()
        .any(|k| data.contains(*k).unwrap_or(false))
    {
        return Ok(());
    }
    if !digital {
        return conflict(py, "a resumption cannot set an interval");
    }
    let engine = py.import("eva.application.task_runtime")?.call_method0("engine")?;
    let normalized = checked(
        py,
        engine.call_method1("schedule_normalize", (schedule,)),
        "repeating work needs a valid catch-up policy",
    )?;
    let interval = get(&normalized, "repeat_minutes")?;
    let basis = get(schedule, "repeat_basis")?;
    let watch = get(schedule, "watch")?;
    let url = get(schedule, "website_url")?;
    let action = get(schedule, "website_action")?;
    if !url.is_none() || !action.is_none() {
        if !py.import(BACKGROUND)?.call_method1("background_execution_namespace", (turn,))?.is_none() {
            return conflict(py, "a background worker cannot request owner login");
        }
        match site(turn,schedule,&url,&action,&interval,&basis){
            Ok(true)=>(),
            Err(e) if !e.is_instance_of::<PyValueError>(py)=>return Err(e),
            _ if !action.is_none()=>return reject(py,"website_action","Controleer adres, veldnamen en waarden in dit privébericht. Gebruik voor 2–8 velden samen website_action.steps. Gebruik alleen task, website_url en website_action. Vraag bij twijfel om verduidelijking. Gebruik geen andere route."),
            _=>return reject(py,"website_url","Gebruik de beschermde HTTPS-pagina zonder inloggegevens, parameters of fragment. Laat watch, run_at, after_login en voorgangers null.")
        }
    }
    if !watch.is_none() {
        checked(
            py,
            py.import("eva.adapters.postgres.scheduled_work_watch")?.call_method1("selector", (&watch,)),
            "a watch requires an exact read action and JSON pointer",
        )?;
    }
    if interval.is_none() {
        if !basis.is_none() || !watch.is_none() {
            return conflict(py, "a repetition quote requires a matching interval");
        }
        if url.is_none() {
            return Ok(());
        }
    } else {
        let msg = "repeating work requires the owner's own words from this turn";
        if !basis.is_instance_of::<PyString>() {
            return conflict(py, msg);
        }
        let trimmed = basis.call_method0("strip")?;
        if !(3..=256).contains(&trimmed.len()?) || !turn.getattr("text")?.contains(trimmed)? {
            return conflict(py, msg);
        }
    }
    require_private(turn)?;
    if interval.is_none() {
        return Ok(());
    }
    let mut at = get(schedule, "run_at")?;
    if at.is_none() && (get(schedule, "after_login")?.is_truthy()? || !url.is_none()) {
        at = turn.getattr("occurred_at")?
    }
    if !independent_task(schedule)?
        || !at.is_instance_of::<PyString>()
        || !get(schedule, "after_work_id")?.is_none()
        || !get(schedule, "after_schedule_id")?.is_none()
    {
        return conflict(py, "repeating work needs an independent task, UTC start and valid interval");
    }
    checked(
        py,
        py.import("eva.contracts.timestamps")?.call_method1("parse_utc_timestamp", (at,)),
        "repeating work requires an exact first start in UTC",
    )?;
    Ok(())
}
#[pyfunction]
fn delegation_arguments<'p>(
    provider: &Obj<'p>,
    call: &Obj<'p>,
) -> PyResult<(String, Obj<'p>, Obj<'p>, Obj<'p>)> {
    let py = call.py();
    let name = call.getattr("name")?;
    let spec = provider.call_method1("operation_spec", (&name,))?;
    if spec.is_none() || !provider.getattr("action_names")?.contains(&name)? {
        return conflict(py, "unknown delegated action");
    }
    let operation = spec.get_item(0)?.extract::<String>()?;
    let op = operation.as_str();
    let key = spec.get_item(1)?;
    let args = call.getattr("arguments")?;
    let allowed = PySet::empty(py)?;
    if !key.is_none() {
        allowed.add(&key)?
    }
    if op == "initiative_feedback" {
        let feedback = get(&args, "feedback")?;
        if !feedback.is_instance_of::<PyString>()
            || !(1..=800).contains(&feedback.call_method0("strip")?.len()?)
        {
            return conflict(py, "initiative feedback must contain 1..800 characters");
        }
        allowed.add("feedback")?;
    }
    let required = allowed.call_method1("issubset", (&args,))?.is_truthy()?;
    allowed.call_method1("update", (provider.call_method1("optional_arguments", (op,))?,))?;
    if matches!(op, "start" | "research" | "digital") {
        allowed.add("acceptance_message")?
    }
    if matches!(op, "research" | "digital") {
        allowed.add("prior_work_id")?;
        if get(&args, "destination_satellite_id")?.is_none() {
            allowed.add("destination_satellite_id")?
        }
    }
    let prior = get(&args, "prior_work_id")?;
    if !prior.is_none() && (!prior.is_instance_of::<PyString>() || !(1..=240).contains(&prior.len()?)) {
        return conflict(py, "work predecessor is invalid");
    }
    let acceptance = get(&args, "acceptance_message")?;
    let argument = if key.is_none() { py.None().into_bound(py) } else { args.call_method1("get", (&key,))? };
    let max = if key.eq("task")? {
        8192
    } else if key.eq("website_url")? {
        260
    } else {
        240
    };
    let scalar = !key.is_none()
        && !matches!(
            op,
            "research"
                | "schedule_digital"
                | "schedule_resume"
                | "search"
                | "revise_digital"
                | "household_destination"
        );
    if !required
        || !allowed.call_method1("issuperset", (&args,))?.is_truthy()?
        || (args.contains("acceptance_message")?
            && !(op == "digital" && acceptance.is_none())
            && (!nonempty(&acceptance)? || acceptance.len()? > 240))
        || (scalar && (!nonempty(&argument)? || argument.call_method0("encode")?.len()? > max))
    {
        if op == "digital" {
            return Err(PyErr::from_value(
                py.import(CONVERSATION)?
                    .call_method1("ConversationActionInputRejected", (("task", "acceptance_message"),))?,
            ));
        }
        return conflict(py, "delegated action arguments differ");
    }
    Ok((operation, key, argument, acceptance))
}
#[pyfunction]
fn delegation_independent<'p>(
    provider: &Obj<'p>,
    turn: &Obj<'p>,
    call: &Obj<'p>,
    index: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let py = provider.py();
    let api = py.import("eva.application.independent_work")?;
    let task = call.getattr("arguments")?.get_item("task")?.str()?.call_method0("strip")?;
    if !task.call_method1("startswith", (api.getattr("MARKER")?,))?.is_truthy()? {
        return Ok(None);
    }
    let slot = api.call_method1("group_slot", (turn, call, index))?;
    let profile = super::runner::default_attr(&provider.getattr("_service")?, "digital_profile")?;
    let capabilities = super::runner::default_attr(&profile, "capability_ids")?;
    let mut allowed = false;
    if !capabilities.is_none() {
        for value in capabilities.try_iter()? {
            let value = value?;
            if value.ne("save_work_progress")? && api.getattr("ISOLATED")?.contains(&value)? {
                allowed = true;
                break;
            }
        }
    }
    if !py.import("eva.application.voice_context")?.call_method0("current_voice_context")?.is_none()
        || slot.is_none()
        || !allowed
    {
        return reject(py, "task", "Controleer de volledige onafhankelijke lijst.");
    }
    if index.is_truthy()? {
        let previous = index.sub(1)?;
        let receipt = provider.call_method("pending", (turn,), Some(&dict!(py,"step_index"=>&previous)))?;
        let expected = slot.call_method0("copy")?;
        expected.set_item("index", previous)?;
        if !receipt.is_truthy()?
            || !api.call_method1("admitted", (&receipt,))?.is_truthy()?
            || get(&receipt.getattr("output")?, "independent_slot")?.ne(expected)?
        {
            return conflict(py, "independent work requires its preceding admission");
        }
    }
    Ok(Some(slot))
}
register!(delegation_revoke, delegation_schedule, delegation_arguments, delegation_independent);

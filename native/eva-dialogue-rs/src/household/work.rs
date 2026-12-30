//! Bounded household work operations. A saved destination is not proof of
//! delivery. Only the host journal can commit the resulting transition.
use super::*;

const DIGITAL: &[&str] = &["start_digital_work", "revise_digital_work"];
const COMMON: &[&str] = &[
    "start_background_research",
    "set_household_work_destination",
    "list_delegated_work",
    "get_related_work",
    "stop_related_work",
    "get_delegated_work",
    "stop_delegated_work",
    "resume_delegated_work",
];

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        household_work_operation,
        household_work_arguments,
        household_action_names,
        household_tools,
        household_delivery_step,
        household_delivery_binding,
        household_work_list,
        household_saved
    );
    Ok(())
}

#[pyfunction]
fn household_work_operation(operation: &str, task: &Obj<'_>, key: &Obj<'_>) -> PyResult<()> {
    if (!task.is_none() && operation != "digital")
        || !matches!(
            operation,
            "digital"
                | "household_destination"
                | "revise_digital"
                | "research"
                | "list"
                | "related"
                | "stop_related"
                | "get"
                | "result"
                | "stop"
                | "resume"
        )
    {
        return Err(error("household work operation unavailable"));
    }
    if !key.is_instance_of::<PyString>() || !(1..=2048).contains(&key.len()?) {
        return Err(error("household action key required"));
    }
    Ok(())
}

fn pair(d: &Obj<'_>, k: &str) -> PyResult<bool> {
    Ok(d.is_instance_of::<PyDict>() && d.len()? == 2 && d.contains("work_id")? && d.contains(k)?)
}
fn named(o: &Obj<'_>) -> PyResult<bool> {
    Ok(o.is_instance_of::<PyString>() && o.is_truthy()?)
}

#[pyfunction]
fn household_work_arguments(operation: &str, args: &Obj<'_>, authority: &Obj<'_>) -> PyResult<()> {
    let (research, work, prior) =
        (get(args, "research")?, get(args, "work_id")?, get(args, "prior_work_id")?);
    let (dest, rev, satellite) =
        (get(args, "destination")?, get(args, "revision")?, get(args, "destination_satellite_id")?);
    let standalone = research.is_none() && work.is_none() && prior.is_none();
    if !satellite.is_none()
        && (!matches!(operation, "research" | "digital")
            || !satellite.is_instance_of::<PyString>()
            || !authority.getattr("policy")?.getattr("devices")?.contains(satellite)?)
    {
        return Err(error("household start destination is not admitted"));
    }
    if operation == "household_destination" {
        if !pair(&dest, "satellite_id")? || !standalone || !rev.is_none() {
            return Err(error("household destination arguments differ"));
        }
        return Ok(());
    }
    if !dest.is_none() {
        return Err(error("destination requires its own operation"));
    }
    if operation == "revise_digital" {
        if !standalone
            || !pair(&rev, "instruction")?
            || !named(&rev.get_item("work_id")?)?
            || !rev.get_item("instruction")?.is_instance_of::<PyString>()
            || !(1..=2000).contains(&rev.get_item("instruction")?.call_method0("strip")?.len()?)
        {
            return Err(error("household correction requires a work ID and instruction"));
        }
        return Ok(());
    }
    if !rev.is_none() {
        return Err(error("correction arguments require their own operation"));
    }
    match operation {
        "digital" if !standalone => {
            return Err(error("household digital admission cannot select another destination"))
        }
        "list" if !standalone => return Err(error("household listing cannot select another destination")),
        "related" | "stop_related" if !research.is_none() || !prior.is_none() || !named(&work)? => {
            return Err(error(if operation == "related" {
                "related household work requires one work ID"
            } else {
                "related stop requires one work ID"
            }));
        }
        _ => {}
    }
    if !prior.is_none() && (operation != "research" || !named(&prior)? || prior.len()? > 240) {
        return Err(error("prior work is only valid for research follow-up"));
    }
    if operation == "research" && !work.is_none() {
        return Err(error("household admission cannot choose a work destination"));
    }
    if matches!(operation, "get" | "result" | "stop" | "resume")
        && (!research.is_none() || !work.is_instance_of::<PyString>())
    {
        return Err(error("household work identity required"));
    }
    Ok(())
}

#[pyfunction]
fn household_action_names<'p>(py: Python<'p>, digital: bool) -> PyResult<Bound<'p, PyTuple>> {
    let items = if digital { [DIGITAL, COMMON].concat() } else { COMMON.to_vec() };
    PyTuple::new(py, items)
}

#[pyfunction]
fn household_tools<'p>(
    py: Python<'p>,
    tools: Vec<Obj<'p>>,
    digital: bool,
    destination: &Obj<'p>,
) -> PyResult<Bound<'p, PyTuple>> {
    let replace = py.import("dataclasses")?.getattr("replace")?;
    let mut output = Vec::new();
    for tool in tools {
        let name = tool.getattr("name")?.extract::<String>()?;
        let key = name.as_str();
        if key == "set_household_work_destination"
            || !(COMMON.contains(&key) || (digital && DIGITAL.contains(&key)))
        {
            continue;
        }
        let changes = PyDict::new(py);
        if key == "list_delegated_work" {
            changes.set_item("description","Bekijk de toegankelijke taken binnen de huidige persoons- of nog geldige openbare spraaksessies binnen hetzelfde huishouden, met titel, work_id en status.")?;
        }
        if key == "start_digital_work" {
            let description = tool.getattr("description")?.extract::<String>()?;
            changes.set_item("description",description+" In een openbaar huisgesprek heeft deze taak uitsluitend de bestaande Home Assistant-koppeling, geen webzoekfunctie. Gebruik start_background_research voor openbare actuele informatie buiten die gekoppelde huisgegevens, zoals een weersverwachting voor een opgegeven stad. Een thuisweerbron bewijst geen verwachting voor een andere locatie.")?;
        }
        if matches!(key, "start_digital_work" | "start_background_research") {
            let schema = py.import("builtins")?.call_method1("dict", (tool.getattr("input_schema")?,))?;
            let props = schema.get_item("properties")?;
            let required = schema.get_item("required")?;
            if !props.is_instance_of::<PyDict>() || !required.is_instance_of::<PyList>() {
                return Err(error("invalid household work descriptor"));
            }
            let props = props.call_method0("copy")?;
            let required = required.call_method0("copy")?;
            props.set_item("destination_satellite_id",map!(py,"type"=>vec!["string","null"],
                "description"=>"Alleen bij expliciet gevraagde andere afleverplek: toegelaten assist_satellite entity uit de HA-inventaris; anders null. Aflevering gebruikt HA announce en diens ingestelde stem, niet gegarandeerd de Codexstem."))?;
            required.call_method1("append", ("destination_satellite_id",))?;
            schema.set_item("properties", props)?;
            schema.set_item("required", required)?;
            changes.set_item("input_schema", schema)?;
        }
        output.push(if changes.is_empty() { tool } else { replace.call((tool,), Some(&changes))? });
    }
    output.push(destination.clone());
    PyTuple::new(py, output)
}

#[pyfunction]
fn household_work_list<'p>(service: &Obj<'p>, jobs: Vec<Obj<'p>>) -> PyResult<Obj<'p>> {
    let mut out = Vec::new();
    for job in jobs.iter().take(20) {
        let view = service.call_method1("view", (job,))?;
        out.push(pick(
            &view,
            &[
                "work_id",
                "title",
                "question",
                "state",
                "generation",
                "stop_requested",
                "delivery_destination",
                "created_at",
                "updated_at",
                "completed_at",
            ],
        )?);
    }
    Ok(map!(service.py(),"jobs"=>out,"truncated"=>jobs.len()>20))
}

#[pyfunction]
fn household_delivery_binding<'p>(work: &Obj<'p>, work_id: &str, result: &Obj<'p>) -> PyResult<Obj<'p>> {
    let spec = work.getattr("spec")?;
    let origin = spec.getattr("origin")?;
    Ok(map!(work.py(),"work_id"=>work_id,"generation"=>spec.getattr("generation")?,
        "result_sha256"=>result.getattr("output_sha256")?,"origin_message_id"=>origin.getattr("message_id")?,
        "session_generation"=>origin.getattr("session_generation")?,"destination_sha256"=>spec.getattr("destination_sha256")?))
}

#[pyfunction]
fn household_delivery_step<'p>(
    row: &Obj<'p>,
    thread: &str,
    operation: &str,
    disposition: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let phase = required(row, "phase")?;
    let revision = row.get_item("revision")?.extract::<i64>()?;
    let (event, next, checkpoint, status) = match operation {
        "claim" | "defer" => {
            let claim = operation == "claim";
            let (expected, next, event) = if claim {
                ("deferred", "claimed", "HOUSEHOLD_WORK_RESULT_RECLAIMED")
            } else {
                ("claimed", "deferred", "HOUSEHOLD_WORK_RESULT_DEFERRED")
            };
            if phase != expected {
                return Err(error("household result cannot be deferred or reclaimed"));
            }
            (event, next.to_owned(), format!("{thread}:{next}:{}", revision + 1), "active")
        }
        "authorize" => return Ok(None),
        _ => {
            let d = disposition.extract::<String>().unwrap_or_default();
            if operation != "ack"
                || !matches!(d.as_str(), "offered" | "completed" | "interrupted" | "ambiguous")
            {
                return Err(error("household delivery acknowledgement invalid"));
            }
            if phase == d {
                return Ok(None);
            }
            if !matches!(phase.as_str(), "claimed" | "offered") {
                return Err(error("household delivery already terminal"));
            }
            let status = if d == "offered" { "active" } else { "completed" };
            ("HOUSEHOLD_WORK_RESULT_ACKNOWLEDGED", d.clone(), format!("{thread}:{d}"), status)
        }
    };
    Ok(Some(map!(row.py(),"thread_id"=>thread,"expected_revision"=>revision,"checkpoint_id"=>checkpoint,
        "event_type"=>event,"phase"=>next,"status"=>status)))
}

#[pyfunction]
fn household_saved<'p>(receipt: &Obj<'p>) -> PyResult<(Vec<Obj<'p>>, bool, Obj<'p>)> {
    let py = receipt.py();
    let call = receipt.getattr("call")?;
    let name = call.getattr("name")?.extract::<String>()?;
    let args = call.getattr("arguments")?;
    let result = receipt.getattr("output")?.call_method1("get", ("operation_result", PyDict::new(py)))?;
    let mut ids = Vec::new();
    for key in ["work", "previous"] {
        let work = get(&result, key)?;
        if !work.is_none() {
            ids.push(work.get_item("work_id")?);
        }
    }
    if name == "revise_digital_work" && !get(&result, "work_id")?.is_none() {
        ids.push(result.get_item("work_id")?);
    }
    for work in rows(&result, "jobs")? {
        if !work.is_none() {
            ids.push(work.get_item("work_id")?);
        }
    }
    let destination = if name == "set_household_work_destination" {
        args.get_item("destination")?.get_item("satellite_id")?
    } else {
        get(&args, "destination_satellite_id")?
    };
    Ok((ids, matches!(name.as_str(), "list_delegated_work" | "get_delegated_work"), destination))
}

//! Local tool admission and proof binding. Inventory reads may be repeated,
//! a missing API receipt never causes an implicit replay.
use super::controls::rejected;
use super::proofs::proof;
use super::*;
fn prepare<'p>(name: &Obj<'p>, args: &Obj<'p>, inventory: bool, timeout: i64) -> PyResult<Obj<'p>> {
    let py = args.py();
    let options = row!(py,"tool_name"=>name,"arguments"=>args,"execution_timeout_seconds"=>timeout);
    if inventory {
        options.set_item("expected_proof", args)?;
        options.set_item("receipt_output", row!(py,"provider"=>"home_assistant"))?;
        options.set_item("observation_output_key", "inventory")?;
    } else {
        options.set_item("expected_proof", PyDict::new(py))?;
        options.set_item(
            "receipt_output",
            row!(py,"operation_kind"=>"invoke","external_state_verified"=>false),
        )?;
        options.set_item("observation_output_key", "result")?;
        options.set_item("verification_timeout_seconds", 10)?;
    }
    py.import("eva.application.conversation")?.call_method("ConversationToolPreparation", (), Some(&options))
}
#[pyfunction]
fn ha_inventory_admit<'p>(tool: &Obj<'p>, turn: &Obj<'p>, call: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = tool.py();
    let args = call.getattr("arguments")?;
    if get(&args, "section")?.eq("automation_configurations")? {
        let audience = turn.getattr("audience").unwrap_or_else(|_| none(py));
        let kind = audience.getattr("kind").and_then(|v| v.extract::<String>()).unwrap_or_default();
        let principal = turn.getattr("principal_id").unwrap_or_else(|_| none(py));
        if !matches!(kind.as_str(), "private_person" | "household")
            || principal.is_none()
            || !audience.getattr("principal_id").unwrap_or_else(|_| none(py)).eq(principal)?
        {
            return Err(conflict(py, "full automation configuration requires an authorized bound audience"));
        }
    }
    let names = tool.getattr("action_names")?;
    if !names.contains(call.getattr("name")?)? {
        return Err(conflict(py, "household inventory tool is unavailable"));
    }
    if let Err(e) = tool.call_method1("_validate", (&args,)) {
        if !e.is_instance(py, &py.import("eva.application.conversation")?.getattr("ConversationConflict")?) {
            return Err(e);
        }
        let message = e.value(py).str()?.to_string().chars().take(100).collect::<String>();
        return Err(rejected(py,&["section","domain","query","fields","limit","area_id","offset","snapshot_sha256","automation_ids"],
            Some(&format!("No Home Assistant request was sent. {message}. Outside entities, leave domain/query empty. Follow the fields/limit schema."))));
    }
    prepare(&names.get_item(0)?, &args, true, 45)
}
#[pyfunction]
fn ha_inventory_command<'p>(tool: &Obj<'p>, command: &Obj<'p>, execute: bool) -> PyResult<Obj<'p>> {
    let py = tool.py();
    let args = command.getattr("arguments")?;
    if !tool.getattr("action_names")?.contains(command.getattr("tool_name")?)?
        || !command.getattr("expected_proof")?.eq(&args)?
    {
        return Err(conflict(py, "household inventory command binding differs"));
    }
    if !execute {
        return Ok(none(py));
    }
    tool.call_method1("_validate", (&args,))?;
    let reader = tool.getattr("_reader")?;
    let section = args.get_item("section")?;
    let opts =
        row!(py,"area_id"=>args.get_item("area_id")?,"snapshot_sha256"=>args.get_item("snapshot_sha256")?);
    if section.eq("automation_configurations")? || section.eq("automation_details")? {
        if section.eq("automation_configurations")? {
            opts.set_item("full", true)?
        }
        reader.call_method("automation_details_many", (args.get_item("automation_ids")?,), Some(&opts))
    } else {
        opts.set_item("section", section)?;
        opts.set_item("offset", args.get_item("offset")?)?;
        if get(&args, "domain")?.is_truthy()? {
            opts.set_item("domain", args.get_item("domain")?)?
        }
        for key in ["fields", "limit", "query"] {
            if args.contains(key)? {
                opts.set_item(key, args.get_item(key)?)?
            }
        }
        reader.call_method("household_page", (), Some(&opts))
    }
}
#[pyfunction]
fn ha_inventory_proof<'p>(command: &Obj<'p>, dispatch: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = command.py();
    let details = dispatch.getattr("details")?;
    let expected = command.getattr("expected_proof")?;
    if !dispatch.getattr("accepted")?.is_truthy()? || !get(&details, "selection")?.eq(&expected)? {
        return Err(fail("Home Assistant inventory observation scope differs"));
    }
    let reference = dispatch.getattr("provider_ref")?;
    let error = get(&details, "read_error")?;
    if val(&error, "code")? == "snapshot_unavailable" && digest(&error)?.eq(&reference)? {
        return proof(
            "conflict",
            PyDict::new(py).as_any(),
            &row!(py,"source"=>"home_assistant_inventory_read_error","operation_kind"=>"read","error"=>error),
        );
    }
    let observed = get(&details, "observation")?;
    if !observed.is_instance_of::<PyDict>() || !digest(&observed)?.eq(reference)? {
        return Err(fail("Home Assistant inventory observation differs"));
    }
    proof("verified", &expected, &row!(py,"observation"=>observed,"source"=>"home_assistant_inventory"))
}
#[pyfunction]
fn ha_api_admit<'p>(tool: &Obj<'p>, turn: &Obj<'p>, args: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = tool.py();
    let module = py.import("eva.adapters.connectors.home_assistant_api")?;
    let mut name = PyString::new(py, "home_assistant.api.request").into_any();
    let mut timeout = 25;
    if val(args, "transport")? == "rest" {
        let path = py
            .import("urllib.parse")?
            .call_method1("urlsplit", (args.get_item("path")?,))?
            .getattr("path")?
            .extract::<String>()?;
        if val(args, "method")? == "GET"
            && path.strip_prefix("/api/camera_proxy/camera.").is_some_and(token)
            && (tool.getattr("vision")?.is_truthy()? || tool.getattr("faces")?.is_truthy()?)
        {
            timeout = 45
        }
        if module.call_method1("_protect_media", (args,))?.eq("thumbnail")? {
            if turn.is_none()
                || !turn.getattr("audience")?.getattr("kind")?.eq("private_person")?
                || !turn.getattr("audience")?.getattr("principal_id")?.eq(turn.getattr("principal_id")?)?
                || !py
                    .import("eva.application.initiative_execution")?
                    .call_method1("require_initiative_context", (turn,))?
                    .is_none()
            {
                return Err(conflict(py, "Protect event photos require an authorized private user turn"));
            }
            if !api::ha_thumbnail(args)? {
                return Err(rejected(
                    py,
                    &["path"],
                    Some("Gebruik het exacte gebeurtenisfotopad met alleen optionele width en height."),
                ));
            }
            name = module.getattr("_THUMBNAIL")?;
        }
    }
    prepare(&name, args, false, timeout)
}
#[pyfunction]
fn ha_api_proof<'p>(request: &Obj<'p>, dispatch: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = request.py();
    let observed = PyDict::new(py);
    let evidence = row!(py,"external_state_verified"=>false);
    if dispatch.is_none() {
        evidence.set_item("reason", "Missing durable response; automatic replay is unsafe.")?;
        return proof("pending", observed.as_any(), &evidence);
    }
    let details = dispatch.getattr("details")?;
    let result = get(&details, "response")?;
    let args = request.getattr("arguments")?;
    if !dispatch.getattr("accepted")?.is_truthy()?
        || !result.is_instance_of::<PyDict>()
        || !get(&details, "request_sha256")?.eq(digest(&args)?)?
        || !dispatch.getattr("provider_ref")?.eq(digest(&result)?)?
    {
        return Err(fail("Home Assistant durable API response differs"));
    }
    let is_false = |v: Obj<'p>| -> PyResult<bool> { Ok(v.is_instance_of::<PyBool>() && !v.is_truthy()?) };
    if is_false(get(&result, "success")?)? {
        let module = py.import("eva.adapters.connectors.home_assistant_api")?;
        let media = module.call_method1("_protect_media", (&args,))?.is_truthy()?;
        let code = get(&result, "error_code")?;
        if media || code.eq("unsupported_binary_response")? {
            if val(&args, "transport")? != "rest"
                || val(&args, "method")? != "GET"
                || args.get_item("body_json")?.is_truthy()?
                || get(&args, "target_query")?.is_truthy()?
            {
                evidence.set_item("source", "home_assistant_unsupported_media")?;
            } else {
                let msg = module.getattr(if media { "_PHOTO_GUIDANCE" } else { "_BINARY_GUIDANCE" })?;
                evidence.set_item("source", "home_assistant_api_read_error")?;
                evidence.set_item("operation_kind", "read")?;
                evidence.set_item("error", row!(py,"code"=>code,"messages"=>vec![msg]))?;
            }
            return proof("conflict", observed.as_any(), &evidence);
        }
    }
    evidence.set_item(
        "source",
        if is_false(get(&result, "request_sent")?)? {
            "home_assistant_request_validation"
        } else {
            "home_assistant_api_response"
        },
    )?;
    evidence.set_item("observation", result)?;
    proof("verified", observed.as_any(), &evidence)
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    exports!(m, ha_api_proof, ha_api_admit, ha_inventory_admit, ha_inventory_command, ha_inventory_proof)
}

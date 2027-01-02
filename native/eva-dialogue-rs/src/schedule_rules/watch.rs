//! Pin one private journal receipt. A later observation checks identical
//! provenance, account and selection, without replaying the original invocation.
use super::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, schedule_watch_receipt, schedule_watch_pin, schedule_watch_digest, schedule_public_digest)
}

fn select<'p>(mut value: Obj<'p>, pointer: &Obj<'p>) -> PyResult<Obj<'p>> {
    let bad = || fail("Invalid or missing watch selection");
    let tokens = value
        .py()
        .import("eva.application.effect_verification")?
        .call_method1("_pointer_tokens", (pointer,))?;
    for token in tokens.try_iter()? {
        let token = token?;
        value = if let Ok(map) = value.cast::<PyDict>() {
            map.get_item(token)?.ok_or_else(bad)?
        } else if let Ok(rows) = value.cast::<PyList>() {
            // Watch pointers are strict RFC 6901, including ASCII indices.
            let key = token.extract::<&str>()?;
            if !key.bytes().all(|c| c.is_ascii_digit()) || (key.len() > 1 && key.starts_with('0')) {
                return Err(bad());
            }
            let index = key.parse::<usize>().ok().filter(|&i| i < rows.len()).ok_or_else(bad)?;
            rows.get_item(index)?
        } else {
            return Err(bad());
        };
    }
    checksum(&value)
}

#[pyfunction]
fn schedule_public_digest<'p>(data: &Obj<'p>, pointer: &Obj<'p>) -> PyResult<Obj<'p>> {
    if pointer.eq("")? {
        return checksum(data);
    }
    select(fields!(data.py(), "data"=>data).into_any(), pointer)
}

#[pyfunction]
fn schedule_watch_digest<'p>(proof: &Obj<'p>, pointer: &Obj<'p>, args: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = proof.py();
    let invalid = || fail("Missing or invalid gateway read evidence");
    if !proof.is_instance_of::<PyDict>() || !get(proof, "source")?.eq("mcp_gateway_read")? {
        return Err(invalid());
    }
    let result = get(proof, "observation")?;
    let fields = result.cast::<PyDict>().map_err(|_| invalid())?;
    let digest = checksum(&result)?;
    if !get(proof, "observation_sha256")?.eq(&digest)? {
        return Err(invalid());
    }

    let incomplete = || fail("Incomplete or failed watch source");
    if get(&result, "contract")?.eq("EvaStoredConnectorResult/v1")?
        || matches!(
            get(&result, "status")?.extract::<&str>(),
            Ok("error" | "failed" | "unavailable" | "partial" | "truncated")
        )
    {
        return Err(incomplete());
    }
    for key in ["ok", "success", "complete"] {
        if fields.get_item(key)?.is_some_and(|v| !v.is(PyBool::new(py, true))) {
            return Err(incomplete());
        }
    }
    for key in [
        "error",
        "errors",
        "isError",
        "eva_mcp_read_error",
        "truncated",
        "partial",
        "has_more",
        "nextCursor",
        "next_cursor",
    ] {
        if get(&result, key)?.is_truthy()? {
            return Err(incomplete());
        }
    }
    // Never auto-select an account on a recurring read.
    if fields.contains("service_id")? || args.contains("service_id")? {
        let service = get(args, "service_id")?;
        if !service.is_instance_of::<PyString>()
            || !service.call_method0("strip")?.is_truthy()?
            || !get(&result, "service_id")?.eq(service)?
            || (fields.contains("source_kind")? && !get(&result, "source_kind")?.eq(get(args, "kind")?)?)
        {
            return Err(fail("A watch requires an explicit, matching service"));
        }
    }
    if pointer.eq("")? {
        Ok(digest)
    } else {
        select(result, pointer)
    }
}

type Receipt<'p> = (Obj<'p>, Obj<'p>, Obj<'p>);

fn verified<'p>(load: &Obj<'p>, thread: Obj<'p>) -> PyResult<Receipt<'p>> {
    let invalid = || fail("Watch source has no verified receipt");
    let events = load.call1((&thread,))?.get_item(1)?;
    if !events.is_truthy()? {
        return Err(invalid());
    }
    let first = events.get_item(0)?;
    let last = events.get_item(-1)?;
    let admission = get(&first.getattr("payload")?, "data")?;
    let terminal = get(&last.getattr("payload")?, "data")?;
    if !first.getattr("event_type")?.eq("TOOL_REQUEST_ADMITTED")?
        || !last.getattr("event_type")?.eq("STATE_VERIFIED")?
        || !admission.is_instance_of::<PyDict>()
        || admission.contains("execution_namespace")?
        || !terminal.is_instance_of::<PyDict>()
    {
        return Err(invalid());
    }
    let proof = get(&terminal, "proof")?;
    if !proof.is_instance_of::<PyDict>() || !get(&proof, "evidence")?.is_instance_of::<PyDict>() {
        return Err(invalid());
    }
    Ok((thread, admission, proof.get_item("evidence")?))
}

fn public_params<'p>(args: &Obj<'p>) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let py = args.py();
    let params = py.import("json")?.call_method1("loads", (args.get_item("params_json")?,))?;
    let query = params.call_method1("get", ("query", PyDict::new(py)))?;
    Ok((params, query))
}

fn request_json<'p>(query: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = query.py();
    let opts = fields!(py,"allow_nan"=>false,"sort_keys"=>true,"separators"=>(",",":"));
    py.import("json")?.call_method("dumps", (fields!(py, "query"=>query),), Some(&opts))
}

fn public_target<'p>(admission: &Obj<'p>) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let args = admission.get_item("action_arguments")?;
    let (_, query) = public_params(&args)?;
    Ok((args.get_item("service_id")?, request_json(&query)?))
}

#[pyfunction]
fn schedule_watch_receipt<'p>(ids: &Obj<'p>, public: bool, load: &Obj<'p>) -> PyResult<Receipt<'p>> {
    let count = ids.len()?;
    if count == 0 || count > if public { 8 } else { 1 } {
        return Err(fail("Watch source is absent or ambiguous"));
    }
    let current = verified(load, ids.get_item(0)?)?;
    if count > 1 {
        let (service, target) = public_target(&current.1)?;
        for index in 1..count {
            let (_, prior, proof) = verified(load, ids.get_item(index)?)?;
            let result = get(&proof, "observation")?;
            if result.is_instance_of::<PyDict>() && get(&result, "ok")?.is(PyBool::new(ids.py(), false)) {
                continue;
            }
            let (sid, query) = public_target(&prior)?;
            if !service.eq(sid)? || !target.eq(query)? {
                return Err(fail("Ambiguous public watch"));
            }
        }
    }
    Ok(current)
}

// Only the query of a proven public response may become a future GET.
fn public_pin<'p>(
    public: &Obj<'p>,
    args: &Obj<'p>,
    proof: &Obj<'p>,
    pointer: &Obj<'p>,
) -> PyResult<Receipt<'p>> {
    let py = public.py();
    let invalid = || fail("Public source could not be verified");
    let (params, query) = public_params(args)?;
    let sid = args.get_item("service_id")?;
    let op = args.get_item("operation")?;
    let allowed: &[&str] = match op.extract::<&str>()? {
        "connect_public" => &["url", "query", "expect_keys"],
        "request" => &["query"],
        "repair_public" => &["query", "source_version", "field_map"],
        _ => return Err(invalid()),
    };
    for key in params.try_iter()? {
        if !allowed.contains(&key?.extract::<&str>()?) {
            return Err(invalid());
        }
    }
    let result = get(proof, "observation")?;
    let shape = ["ok", "status", "service_id", "data", "http_status", "expect_keys", "public_query_keys"];
    let sorted = py.import("builtins")?.getattr("sorted")?;
    let url = get(&params, "url")?;
    if !exact(result.cast::<PyDict>().map_err(|_| invalid())?, &shape)?
        || !get(proof, "observation_sha256")?.eq(checksum(&result)?)?
        || !get(&result, "ok")?.is(PyBool::new(py, true))
        || !get(&result, "status")?.eq("verified")?
        || !get(&result, "http_status")?.eq(200)?
        || !get(&result, "service_id")?.eq(&sid)?
        || !get(&result, "public_query_keys")?.eq(sorted.call1((&query,))?)?
        || !sorted.call1((get(&result, "expect_keys")?,))?.eq(sorted.call1((get(&result, "data")?,))?)?
        || (op.eq("connect_public")?
            && (!url.is_truthy()? || !get(&params, "expect_keys")?.eq(get(&result, "expect_keys")?)?))
    {
        return Err(invalid());
    }
    let data = result.get_item("data")?;
    let options = fields!(py,"expected_url"=>url);
    let binding = public.call_method("pin", (&sid, &query, &data), Some(&options))?;
    let request = fields!(py,"service_id"=>sid,"operation"=>"request","params_json"=>request_json(&query)?);
    Ok((schedule_public_digest(&data, pointer)?, binding, request.into_any()))
}

type Binding<'p> = (Dict<'p>, Obj<'p>, Obj<'p>, Obj<'p>, Dict<'p>);

#[pyfunction]
fn schedule_watch_pin<'p>(
    source: &Obj<'p>,
    turn: &Obj<'p>,
    name: &str,
    pointer: &Obj<'p>,
    ids: &Obj<'p>,
) -> PyResult<Binding<'p>> {
    let py = source.py();
    let public = name == "use_vault_service";
    let load = source.getattr("timeline")?.getattr("load_with_events")?;
    let (thread, admission, proof) = schedule_watch_receipt(ids, public, &load)?;
    let (gateway, command, registration): (Obj, Obj, Obj) =
        source.call_method1("_bound_read", (turn, name, &thread, &admission, &proof))?.extract()?;
    let identity = fields!(py, "thread"=>&thread, "admission"=>checksum(&admission)?,
        "mandate"=>source.getattr("authority")?.getattr("configuration_sha256")?, "pointer"=>pointer,
        "gateway"=>gateway.getattr("_config")?.getattr("base_url")?, "configuration"=>command.getattr("tool_configuration_sha256")?);
    let pin = fields!(py, "action_name"=>name, "pointer"=>pointer);
    if public || name == "use_connector_tool" {
        pin.set_item("origin", thread)?;
    }
    let args = command.getattr("arguments")?;
    let digest = if public {
        let (digest, binding, request) = public_pin(&source.getattr("public")?, &args, &proof, pointer)?;
        identity.set_item("public", binding)?;
        pin.set_item("request", request)?;
        digest
    } else {
        if registration.is_truthy()? {
            pin.set_item("tool_id", registration.get_item("tool_id")?)?;
            identity.set_item("registration", registration)?;
        }
        schedule_watch_digest(&proof, pointer, &args)?
    };
    pin.set_item("sha256", digest)?;
    pin.set_item("binding_sha256", checksum(&identity)?)?;
    Ok((pin, gateway, command, admission, identity))
}

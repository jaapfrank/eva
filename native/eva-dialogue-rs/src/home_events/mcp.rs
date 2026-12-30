//! MCP catalog admission is immutable for a call. Never retry an effect and
//! never accept an acknowledgement for a different request or multiple devices.
use super::*;
use pyo3::types::PyBytes;
const PROTOCOL: &str = "2025-06-18";
const EFFECT: &str = "712dde1bf07fd0158e1171dd9ca0991bc952c8247bd83a4c798570b4de92f9ea";

fn bad(py: Python<'_>, message: &str) -> PyErr {
    match py
        .import("eva.adapters.connectors.home_assistant_mcp")
        .and_then(|m| m.call_method1("HomeAssistantMcpError", (format!("Home Assistant MCP {message}"),)))
    {
        Ok(exc) => PyErr::from_value(exc),
        Err(e) => e,
    }
}
#[pyfunction]
fn ha_mcp_result<'p>(
    request: &Obj<'p>,
    raw: &[u8],
    mime: &str,
    status: u16,
    expected: u16,
) -> PyResult<Map<'p>> {
    let py = request.py();
    if status != expected || raw.len() > 1_048_576 {
        return Err(bad(py, "response boundary failed"));
    }
    if expected == 202 {
        if !raw.is_empty() {
            return Err(bad(py, "notification returned data"));
        }
        return Ok(PyDict::new(py));
    }
    let invalid = || bad(py, "response is invalid");
    let body = match mime {
        "application/json" => raw,
        "text/event-stream" => {
            let mut selected = None;
            let mut started = false;
            let mut done = false;
            for line in raw.split(|&b| b == b'\n') {
                let line = line.strip_suffix(b"\r").unwrap_or(line);
                if line.is_empty() {
                    done = started;
                    continue;
                }
                if done {
                    return Err(invalid());
                }
                started = true;
                if let Some(data) = line.strip_prefix(b"data: ") {
                    if selected.replace(data).is_some() {
                        return Err(invalid());
                    }
                }
            }
            selected.ok_or_else(invalid)?
        }
        _ => return Err(invalid()),
    };
    let decoded =
        py.import("json")?.call_method1("loads", (PyBytes::new(py, body),)).map_err(|_| invalid())?;
    if !decoded.is_instance_of::<PyDict>() {
        return Err(bad(py, "response is not an object"));
    }
    let id = get(&decoded, "id")?;
    if val(&decoded, "jsonrpc")? != "2.0"
        || !id.is_exact_instance_of::<PyInt>()
        || !id.eq(get(request, "id")?)?
    {
        return Err(bad(py, "response is not request-bound"));
    }
    let result = get(&decoded, "result")?;
    if decoded.contains("error")? || !result.is_instance_of::<PyDict>() {
        return Err(bad(py, "request was rejected"));
    }
    Ok(result.cast_into::<PyDict>()?)
}
#[pyfunction]
fn ha_mcp_discover<'p>(client: &Obj<'p>, deadline: f64) -> PyResult<Obj<'p>> {
    let py = client.py();
    let module = py.import("eva.adapters.connectors.home_assistant_mcp")?;
    let token: String = client.getattr("_token")?.extract()?;
    let headers = row!(py,"Accept"=>"application/json, text/event-stream","Authorization"=>format!("Bearer {token}"),"Content-Type"=>"application/json");
    let post = |name: &str, params: Option<Map<'p>>| -> PyResult<Obj<'p>> {
        let body = row!(py,"jsonrpc"=>"2.0","method"=>name);
        let kwargs = row!(py,"headers"=>&headers,"deadline"=>deadline);
        if let Some(value) = params {
            body.set_item("id", client.call_method0("_next_id")?)?;
            body.set_item("params", value)?;
        } else {
            kwargs.set_item("status", 202)?;
        }
        client.call_method("_post", (body,), Some(&kwargs))
    };
    let init = post(
        "initialize",
        Some(row!(py,"protocolVersion"=>PROTOCOL,"capabilities"=>PyDict::new(py),
        "clientInfo"=>row!(py,"name"=>"eva2-home-assistant","version"=>"1"))),
    )?;
    let initialized = init.get_item(0)?;
    let session = init.get_item(1)?;
    if val(&initialized, "protocolVersion")? != PROTOCOL
        || !field(&get(&initialized, "capabilities")?, "tools")?.is_instance_of::<PyDict>()
    {
        return Err(bad(py, "initialization differs"));
    }
    headers.set_item("MCP-Protocol-Version", PROTOCOL)?;
    if session.is_truthy()? {
        headers.set_item("Mcp-Session-Id", session)?
    }
    post("notifications/initialized", None)?;
    let listed = post("tools/list", Some(PyDict::new(py)))?.get_item(0)?;
    let tools = get(&listed, "tools")?;
    if !tools.is_instance_of::<PyList>() || get(&listed, "nextCursor")?.is_truthy()? {
        return Err(bad(py, "catalog is incomplete"));
    }
    let payload = row!(py,"protocol_version"=>PROTOCOL,"server_info"=>initialized.call_method1("get",("serverInfo",PyDict::new(py)))?,
        "tools"=>&tools,"catalog_sha256"=>digest(&tools)?,"binding_sha256"=>client.getattr("_binding")?);
    let bytes = module.call_method1("canonical_json_bytes", (payload,))?;
    let expires = module.getattr("time")?.call_method0("monotonic")?.extract::<f64>()?
        + client.getattr("_ttl")?.extract::<f64>()?;
    module.call_method1("_Catalog", (bytes, expires, headers))
}
fn ha_effect_schema(schema: &Obj<'_>) -> PyResult<Option<String>> {
    // Only the order of device-class values is non-semantic. Copy just the
    // path to the array so the decoded catalog stays immutable.
    let mut node = schema.clone();
    let mut path = Vec::new();
    for key in ["properties", "device_class", "items"] {
        if !node.is_instance_of::<PyDict>() {
            return Ok(None);
        }
        path.push((copy(&node)?, key));
        node = get(&node, key)?;
    }
    let values = field(&node, "enum")?;
    let Ok(values) = values.extract::<Vec<String>>() else { return Ok(None) };
    if !field(&node, "enum")?.is_instance_of::<PyList>() || values.is_empty() {
        return Ok(None);
    }
    let mut ordered = values;
    ordered.sort_unstable();
    if ordered.windows(2).any(|p| p[0] == p[1]) {
        return Ok(None);
    }
    let mut normalized = copy(&node)?;
    normalized.set_item("enum", ordered)?;
    for (parent, key) in path.into_iter().rev() {
        parent.set_item(key, normalized)?;
        normalized = parent;
    }
    Ok(Some(digest(normalized.as_any())?.extract()?))
}
#[pyfunction]
fn ha_mcp_select(catalog: &Obj<'_>, tool: &str, expected: &Obj<'_>) -> PyResult<String> {
    let py = catalog.py();
    if !expected.is_none() && !catalog.get_item("catalog_sha256")?.eq(expected)? {
        return Err(bad(py, "catalog binding changed"));
    }
    let drift = || bad(py, "effect schema drifted");
    let prefix = format!("intent__{tool}");
    let mut chosen = None;
    for item in catalog.get_item("tools")?.try_iter()? {
        let item = item?;
        let name = val(&item, "name")?;
        if name != tool && name != prefix {
            continue;
        }
        if chosen.is_some() || ha_effect_schema(&get(&item, "inputSchema")?)?.as_deref() != Some(EFFECT) {
            return Err(drift());
        }
        chosen = Some(name)
    }
    chosen.ok_or_else(drift)
}
#[pyfunction]
fn ha_mcp_receipt<'p>(called: &Obj<'p>, id: &str, tool: &str) -> PyResult<Map<'p>> {
    let py = called.py();
    let content = field(called, "content")?;
    if flag(called, "isError")?
        || !content.is_instance_of::<PyList>()
        || content.len()? != 1
        || val(&content.get_item(0)?, "type")? != "text"
    {
        return Err(bad(py, "effect result differs"));
    }
    let result = py
        .import("json")?
        .call_method1("loads", (get(&content.get_item(0)?, "text")?,))
        .map_err(|_| bad(py, "effect result is invalid"))?;
    let data = field(&result, "data")?;
    let success = field(&data, "success")?;
    if val(&result, "response_type")? != "action_done"
        || !field(&data, "failed")?.eq(PyList::empty(py))?
        || !success.is_instance_of::<PyList>()
        || success.len()? != 1
        || !field(&success.get_item(0)?, "id")?.eq(id)?
    {
        return Err(bad(py, "effect was not exact"));
    }
    Ok(row!(py,"entity_id"=>id,"response_sha256"=>digest(&result)?,"tool_name"=>tool))
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    exports!(m, ha_profile, ha_profile_catalog, ha_mcp_select, ha_mcp_discover, ha_mcp_result, ha_mcp_receipt)
}

/// Discovery uses the same pinned schema as effect admission, but never
/// grants permission or changes a transport when an endpoint is missing.
#[pyfunction]
fn ha_profile_catalog<'p>(catalog: &Obj<'p>, hash: &Obj<'p>) -> PyResult<Map<'p>> {
    let py = catalog.py();
    let mut effects: [Vec<Obj>; 2] = [Vec::new(), Vec::new()];
    let intents = ["HassTurnOn", "HassTurnOff"];
    let tools = PyList::empty(py);
    for item in catalog.get_item("tools")?.try_iter()? {
        let item = item?;
        let name = field(&item, "name")?;
        let schema = field(&item, "inputSchema")?;
        if !name.is_instance_of::<PyString>() || !schema.is_instance_of::<PyDict>() {
            let exc = py
                .import("eva.adapters.connectors.home_assistant_mcp")?
                .call_method1("HomeAssistantMcpError", ("HA MCP tool metadata is malformed",))?;
            return Err(PyErr::from_value(exc));
        }
        let raw = name.extract::<&str>()?;
        let short = raw.strip_prefix("intent__").unwrap_or(raw);
        if let Some(i) = intents.iter().position(|&s| s == short) {
            effects[i].push(schema.clone())
        }
        tools.append(row!(py,"name"=>name,"schema_sha256"=>hash.call1((schema,))?))?;
    }
    let mut accepted = Vec::new();
    for (name, items) in intents.into_iter().zip(effects) {
        if items.len() == 1 && ha_effect_schema(&items[0])?.as_deref() == Some(EFFECT) {
            accepted.push(name)
        }
    }
    Ok(row!(py,"available"=>true,"catalog_sha256"=>catalog.get_item("catalog_sha256")?,
        "tools"=>tools,"protocol_version"=>catalog.get_item("protocol_version")?,"admitted_effect_tools"=>accepted))
}
#[pyfunction]
fn ha_profile<'p>(
    owner: &Obj<'p>,
    config: &Obj<'p>,
    ws: &Obj<'p>,
    mcp: &Obj<'p>,
    exposure: &Obj<'p>,
    envelope: &Obj<'p>,
    observed_at: &Obj<'p>,
    hash: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = owner.py();
    let routes = PyDict::new(py);
    let route = |key: &str,
                 transport: &str,
                 endpoint: &str,
                 available: bool,
                 access: &str,
                 schema: &str,
                 verification: &str|
     -> PyResult<()> {
        routes.set_item(key,row!(py,"transport"=>transport,"endpoint"=>endpoint,"available"=>available,"access"=>access,"schema"=>schema,"verification"=>verification))
    };
    let components = config.call_method1("get", ("components", PyList::empty(py)))?;
    let api = owner.getattr("_settings")?.getattr("api_enabled")?.is_truthy()?;
    route(
        "on_off",
        "mcp",
        "/api/mcp/assist",
        mcp.get_item("admitted_effect_tools")?.len()? == 2,
        "existing exact effect/principal allowlists AND HA Assist exposure",
        "pinned HassTurnOn/HassTurnOff",
        "exact MCP target plus existing independent state readback",
    )?;
    route(
        "states",
        "rest",
        "/api/states/<entity_id>",
        true,
        "existing bound read grant",
        "HA entity state; installed version bound",
        "fresh entity-bound observation; MCP context is not an exact state receipt",
    )?;
    route(
        "changes",
        "websocket",
        "/api/websocket",
        flag(ws, "available")?,
        "existing admitted event domains",
        "state_changed subscription",
        "existing source revalidation",
    )?;
    route(
        "history",
        "rest",
        "/api/history/period",
        components.contains("recorder")?,
        "existing bound read grant",
        "entity/time-filtered history",
        "historical observation never presented as current",
    )?;
    route(
        "general_api",
        "rest/websocket",
        "/api/",
        api,
        "existing authorized audience and durable execution grant; not Assist scope",
        envelope.extract()?,
        "persist response; independently read changes back",
    )?;
    route(
        "automation_management",
        "rest/websocket",
        "/api/config/automation/config/<id>",
        api && val(ws, "access")? == "admin" && components.contains("automation")?,
        "existing authorized management route, never inferred from MCP absence",
        "installed HA automation configuration plus live service schemas",
        "existing pre-read, preserve unrelated fields, readback; no write during discovery",
    )?;
    let profile = row!(py,"version"=>config.get_item("version")?,"rest"=>row!(py,"available"=>true,"schema_sha256"=>envelope),
        "websocket"=>ws,"mcp"=>mcp,"routes"=>routes,"scope_sha256"=>owner.getattr("_scope")?,
        "exposure_sha256"=>hash.call1((exposure,))?,"freshness_seconds"=>owner.getattr("_ttl")?,
        "automatic_transport_fallback"=>false,"observed_at"=>observed_at);
    profile.set_item("profile_sha256", hash.call1((&profile,))?)?;
    Ok(profile)
}

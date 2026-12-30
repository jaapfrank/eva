//! Registration and legacy filesystem admission are separate from discovery.
//! Never promote a newly advertised operation to an existing grant.
use super::*;

fn registration(ok: bool, err: &Obj<'_>, msg: &str) -> PyResult<()> {
    if ok {
        Ok(())
    } else {
        Err(PyErr::from_value(err.call1((msg,))?))
    }
}
#[pyfunction]
fn mcp_registration(config: &Obj<'_>) -> PyResult<()> {
    let url = config.py().import("urllib.parse")?.call_method1("urlsplit", (config.getattr("base_url")?,))?;
    let scheme = url.getattr("scheme")?;
    let token = config.getattr("registration_token")?;
    let timeout = config.getattr("timeout_seconds")?;
    let limit = config.getattr("maximum_response_bytes")?;
    let visibility = config.getattr("visibility")?;
    valid(
        (scheme.eq("https")? || (scheme.eq("http")? && config.getattr("allow_plain_http")?.is_truthy()?))
            && url.getattr("hostname")?.is_truthy()?
            && !url.getattr("username")?.is_truthy()?
            && !url.getattr("password")?.is_truthy()?
            && !url.getattr("query")?.is_truthy()?
            && !url.getattr("fragment")?.is_truthy()?
            && url.getattr("path")?.extract::<&str>()?.trim_end_matches('/').is_empty()
            && token.is_truthy()?
            && token.len()? <= 8192
            && timeout.ge(2)?
            && timeout.le(60)?
            && limit.ge(65536)?
            && limit.le(4 * 1024 * 1024)?
            && (visibility.eq("private")?
                || (visibility.eq("public")? && config.getattr("exclusive_owner_gateway")?.is_truthy()?)),
        "MCP registration configuration is invalid",
    )
}

#[pyfunction]
fn mcp_endpoint(raw: &Obj<'_>) -> PyResult<String> {
    const BAD: &str = "MCP endpoint is invalid";
    let s = raw.extract::<&str>().map_err(|_| PyValueError::new_err(BAD))?;
    valid(s.len() <= 2048, BAD)?;
    let url = raw.py().import("urllib.parse")?.call_method1("urlsplit", (raw,))?;
    let scheme = url.getattr("scheme")?;
    let host = url.getattr("hostname")?;
    valid(
        matches!(scheme.extract::<&str>()?, "http" | "https")
            && host.is_truthy()?
            && url.getattr("username")?.is_none()
            && url.getattr("password")?.is_none()
            && !url.getattr("query")?.is_truthy()?
            && !url.getattr("fragment")?.is_truthy()?
            && !s.bytes().any(|b| b < 33),
        BAD,
    )?;
    let port = url.getattr("port").map_err(|e| {
        let error = PyValueError::new_err("MCP endpoint port is invalid");
        error.set_cause(raw.py(), Some(e));
        error
    })?;
    let mut host = host.call_method0("lower")?.extract::<String>()?;
    if host.contains(':') {
        host = format!("[{host}]");
    }
    if !port.is_none() {
        host.push_str(&format!(":{}", port.extract::<u16>()?));
    }
    let path = url.getattr("path")?.extract::<String>()?;
    Ok(format!("{}://{host}{}", scheme.extract::<&str>()?, if path.is_empty() { "/" } else { &path }))
}

#[pyfunction]
fn mcp_registration_rows<'p>(value: &Obj<'p>, gateway: &Obj<'p>, error: &Obj<'_>) -> PyResult<Obj<'p>> {
    let mut rows = value.clone();
    if value.is_instance_of::<PyDict>() {
        for alias in ["gateways", "tools", "data"] {
            if value.contains(alias)? {
                rows = value.get_item(alias)?;
                break;
            }
        }
    }
    const BAD: &str = "MCP discovery catalog is invalid";
    const TOOLS: &str = "MCP service tools are absent or ambiguous";
    registration(rows.is_instance_of::<PyList>() && rows.len()? <= 1024, error, BAD)?;
    let filtered = PyList::empty(value.py());
    let mut names = HashSet::new();
    for row in rows.try_iter()? {
        let row = row?;
        registration(row.is_instance_of::<PyDict>(), error, BAD)?;
        if !gateway.is_none()
            && row.call_method1("get", ("gatewayId", get(&row, "gateway_id")?))?.eq(gateway)?
        {
            let name = get(&row, "name")?;
            registration(
                name.is_instance_of::<PyString>()
                    && name.is_truthy()?
                    && names.insert(name.extract::<String>()?),
                error,
                TOOLS,
            )?;
            filtered.append(row)?;
        }
    }
    if gateway.is_none() {
        return Ok(rows);
    }
    registration(!filtered.is_empty(), error, TOOLS)?;
    Ok(filtered.into_any())
}

#[pyfunction]
fn mcp_registration_request<'p>(
    name: &str,
    endpoint: &str,
    visibility: &str,
    auth: &Obj<'p>,
    error: &Obj<'_>,
) -> PyResult<Map<'p>> {
    let payload = record!(auth.py(),"name"=>name,"url"=>endpoint,"transport"=>"STREAMABLEHTTP",
        "gateway_mode"=>"cache","visibility"=>visibility);
    if !auth.is_none() {
        const BAD: &str = "host-managed upstream authentication is invalid";
        registration(
            auth.is_instance_of::<PyDict>() && auth.len()? == 2 && get(auth, "auth_type")?.eq("bearer")?,
            error,
            BAD,
        )?;
        let token = get(auth, "auth_token")?;
        registration(
            token.is_instance_of::<PyString>()
                && (32..=256).contains(&token.len()?)
                && !token
                    .extract::<&str>()?
                    .chars()
                    .any(|c| c.is_whitespace() || ('\x1c'..='\x1f').contains(&c)),
            error,
            BAD,
        )?;
        payload.set_item("auth_type", "bearer")?;
        payload.set_item("auth_token", token)?;
    }
    Ok(payload)
}

fn alias<'p>(row: &Obj<'p>, primary: &str, other: &str) -> PyResult<Obj<'p>> {
    row.call_method1("get", (primary, get(row, other)?))
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn mcp_filesystem<'p>(
    row: &Obj<'p>,
    rows: &Obj<'p>,
    selected: &Obj<'p>,
    expected: &Obj<'p>,
    schema: &Obj<'p>,
    bindings: &Obj<'p>,
    legacy: &Obj<'p>,
    signatures: &Obj<'p>,
    current: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let py = row.py();
    let name = alias(row, "original_name", "originalName")?;
    let id = alias(row, "gateway_id", "gatewayId")?;
    if !name.is_instance_of::<PyString>()
        || !signatures.contains(&name)?
        || !id.is_instance_of::<PyString>()
        || !id.is_truthy()?
    {
        return Ok(None);
    }
    let mut group = Vec::new();
    let mut names = HashSet::new();
    let mut old = true;
    for item in rows.try_iter()? {
        let item = item?;
        if !item.is_instance_of::<PyDict>() || !alias(&item, "gateway_id", "gatewayId")?.eq(&id)? {
            continue;
        }
        let key = alias(&item, "original_name", "originalName")?;
        if !key.is_instance_of::<PyString>()
            || !current.contains(&key)?
            || !names.insert(key.extract::<String>()?)
        {
            return Ok(None);
        }
        old &= legacy.contains(&key)?;
        group.push((key, item));
    }
    if !(old && names.len() == legacy.len()?) && names.len() != current.len()? {
        return Ok(None);
    }
    for (key, item) in group {
        let annotations = get(&item, "annotations")?;
        let signature = record!(py,"annotations"=>if annotations.is_truthy()? {annotations}else{PyDict::new(py).into_any()},
             "input_schema"=>alias(&item,"input_schema","inputSchema")?,"output_schema"=>alias(&item,"output_schema","outputSchema")?);
        if !digest(signature.as_any())?.eq(current.get_item(key)?)? {
            return Ok(None);
        }
    }
    let properties = get(schema, "properties")?;
    if !properties.is_instance_of::<PyDict>() || !literal(&get(schema, "additionalProperties")?, false) {
        return Ok(None);
    }
    for item in bindings.try_iter()? {
        let item = item?;
        if !matches!(item.getattr("provider_name")?.extract::<&str>()?, "head" | "tail") {
            continue;
        }
        let domain = properties.call_method1("get", (item.getattr("argument_name")?,))?;
        if !domain.is_instance_of::<PyDict>() || !get(&domain, "type")?.eq("integer")? {
            return Ok(None);
        }
        let min = get(&domain, "minimum")?;
        let max = get(&domain, "maximum")?;
        if !min.is_instance_of::<PyInt>()
            || min.is_instance_of::<PyBool>()
            || min.lt(0)?
            || !max.is_instance_of::<PyInt>()
            || max.is_instance_of::<PyBool>()
            || max.gt(9_007_199_254_740_991u64)?
        {
            return Ok(None);
        }
    }
    let copy = py.import("copy")?.getattr("deepcopy")?;
    let admission = copy.call1((selected,))?;
    admission.call_method1("update", (copy.call1((signatures.get_item(name)?,))?,))?;
    Ok(digest(&admission)?.eq(expected)?.then_some(admission))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        mcp_registration,
        mcp_endpoint,
        mcp_registration_rows,
        mcp_registration_request,
        mcp_filesystem
    );
    Ok(())
}

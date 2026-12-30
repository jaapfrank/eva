//! Preserve the provider's pinned route, argument mapping, and independent proof.
use super::*;
const V1: &str = "EvaMcpGatewayProvider/v1";
const V2: &str = "EvaMcpGatewayProvider/v2";
const V3: &str = "EvaMcpGatewayProvider/v3";
const V4: &str = "EvaMcpGatewayProvider/v4";
const SPEC: &str = "MCP gateway tool specification is invalid";
const NAME_FIELDS: [&str; 4] =
    ["execute_tool_name", "observe_tool_name", "execute_catalog_name", "observe_catalog_name"];
const BINDINGS: [&str; 2] = ["execute_argument_bindings", "observe_argument_bindings"];
const HASH_FIELDS: [&str; 2] = ["execute_catalog_sha256", "observe_catalog_sha256"];

#[pyfunction]
fn mcp_config(config: &Obj<'_>) -> PyResult<()> {
    let url = config.py().import("urllib.parse")?.call_method1("urlsplit", (config.getattr("base_url")?,))?;
    let scheme = url.getattr("scheme")?;
    valid(
        url.getattr("hostname")?.is_truthy()?
            && url.getattr("username")?.is_none()
            && url.getattr("password")?.is_none()
            && !url.getattr("query")?.is_truthy()?
            && !url.getattr("fragment")?.is_truthy()?
            && url.getattr("path")?.extract::<&str>()?.trim_end_matches('/').is_empty()
            && (scheme.eq("https")?
                || (scheme.eq("http")? && config.getattr("allow_plain_http")?.is_truthy()?)),
        "MCP gateway URL is invalid",
    )?;
    let token = config.getattr("bearer_token")?;
    valid(token.is_truthy()? && token.len()? <= 8192, "MCP gateway token is invalid")?;
    let timeout = config.getattr("request_timeout_seconds")?;
    valid(timeout.ge(2)? && timeout.le(30)?, "MCP gateway timeout is invalid")?;
    let session = config.getattr("session_id")?;
    valid(session.is_none() || is_hash(&session), "MCP gateway session identity is invalid")
}

#[pyfunction]
fn mcp_binding(a: &Obj<'_>, b: &Obj<'_>, proof: bool) -> PyResult<()> {
    for name in [a, b] {
        valid(
            name.call_method0("isidentifier")?.is_truthy()? && name.len()? <= 80,
            if proof {
                "MCP gateway proof binding is invalid"
            } else {
                "MCP gateway argument binding is invalid"
            },
        )?;
    }
    Ok(())
}

#[pyfunction]
fn mcp_spec(spec: &Obj<'_>, constructor: &Obj<'_>) -> PyResult<()> {
    let py = spec.py();
    let contract = spec.getattr("contract")?;
    let version = contract.extract::<&str>()?;
    let set = py.import("builtins")?.getattr("object")?.getattr("__setattr__")?;
    let kind = spec.getattr("operation_kind")?;
    if !matches!(version, V3 | V4) {
        valid(kind.is_none() || kind.eq("effect")?, "MCP gateway legacy contract requires effect mode")?;
        set.call1((spec, "operation_kind", "effect"))?;
    }
    let kind = spec.getattr("operation_kind")?;
    let proof = spec.getattr("proof_bindings")?;
    valid(
        matches!(version, V1 | V2 | V3 | V4)
            && (kind.eq("read")? || kind.eq("effect")? || (version == V4 && kind.eq("invoke")?)),
        SPEC,
    )?;
    for attr in NAME_FIELDS {
        let value = spec.getattr(attr)?;
        let name = value.extract::<&str>()?;
        valid(
            (1..=240).contains(&name.len())
                && name.as_bytes()[0].is_ascii_alphanumeric()
                && name.bytes().all(|b| b.is_ascii_alphanumeric() || b"_.:-".contains(&b)),
            SPEC,
        )?;
    }
    for attr in HASH_FIELDS {
        valid(is_hash(&spec.getattr(attr)?), SPEC)?;
    }
    valid(!kind.eq("effect")? || proof.is_truthy()?, SPEC)?;
    let mut names = HashSet::new();
    for row in proof.try_iter()? {
        valid(names.insert(row?.getattr("observed_name")?.extract::<String>()?), SPEC)?;
    }
    if !kind.eq("effect")? {
        let msg = format!("MCP gateway {} requires one identical pinned route", kind.extract::<&str>()?);
        valid(!proof.is_truthy()?, &msg)?;
        for (a, b) in [
            (NAME_FIELDS[0], NAME_FIELDS[1]),
            (NAME_FIELDS[2], NAME_FIELDS[3]),
            (HASH_FIELDS[0], HASH_FIELDS[1]),
            (BINDINGS[0], BINDINGS[1]),
        ] {
            valid(spec.getattr(a)?.eq(spec.getattr(b)?)?, &msg)?;
        }
    }
    let schema = spec.getattr("descriptor")?.getattr("input_schema")?;
    let properties = schema.get_item("properties")?;
    let required = schema.get_item("required")?;
    valid(
        properties.is_instance_of::<PyDict>() && required.is_instance_of::<PyList>(),
        "MCP gateway input requires named fields",
    )?;
    if version == V1 {
        let mut items = Vec::new();
        for name in properties.try_iter()? {
            let name = name?;
            items.push(constructor.call1((&name, &name))?);
        }
        let identity = PyTuple::new(py, items)?;
        for attr in BINDINGS {
            let bindings = spec.getattr(attr)?;
            if !bindings.is_truthy()? {
                set.call1((spec, attr, &identity))?;
            } else {
                valid(bindings.eq(&identity)?, "MCP gateway v1 requires identity argument projection")?;
            }
        }
    }
    for attr in BINDINGS {
        let (mut args, mut projected) = (HashSet::new(), HashSet::new());
        for binding in spec.getattr(attr)?.try_iter()? {
            let b = binding?;
            let name = b.getattr("argument_name")?;
            valid(
                properties.contains(&name)?
                    && args.insert(name.extract::<String>()?)
                    && projected.insert(b.getattr("provider_name")?.extract::<String>()?),
                "MCP gateway argument projection is invalid",
            )?;
        }
    }
    for (fields, msg) in [
        (properties, "MCP gateway proof input is absent from the tool schema"),
        (required, "MCP gateway proof input must be required"),
    ] {
        for b in proof.try_iter()? {
            valid(fields.contains(b?.getattr("argument_name")?)?, msg)?;
        }
    }
    Ok(())
}

#[pyfunction]
fn mcp_configuration<'p>(spec: &Obj<'p>) -> PyResult<Obj<'p>> {
    let desc = spec.getattr("descriptor")?;
    let payload = attrs(&desc, &["completion_guidance", "description", "input_schema"])?;
    payload.set_item("eva_name", desc.getattr("name")?)?;
    for name in NAME_FIELDS.into_iter().chain(HASH_FIELDS) {
        payload.set_item(name, spec.getattr(name)?)?;
    }
    let version = spec.getattr("contract")?;
    if !version.eq(V1)? {
        payload.set_item("contract", &version)?;
    }
    if version.eq(V3)? || version.eq(V4)? {
        payload.set_item("operation_kind", spec.getattr("operation_kind")?)?;
    }
    for name in ["proof_bindings", BINDINGS[0], BINDINGS[1]] {
        if name != "proof_bindings" && version.eq(V1)? {
            continue;
        }
        let key = if name == "proof_bindings" { "observed_name" } else { "provider_name" };
        let rows = PyList::empty(spec.py());
        for item in spec.getattr(name)?.try_iter()? {
            rows.append(attrs(&item?, &["argument_name", key])?)?;
        }
        payload.set_item(name, rows)?;
    }
    digest(payload.as_any())
}

fn json(v: &Obj<'_>) -> PyResult<()> {
    v.py().import("eva.contracts.base")?.call_method1("validate_json_value", (v,))?;
    Ok(())
}

#[pyfunction]
pub(crate) fn mcp_arguments<'p>(args: &Obj<'p>, bindings: &Obj<'p>) -> PyResult<Map<'p>> {
    let projected = PyDict::new(args.py());
    for b in bindings.try_iter()? {
        let b = b?;
        let key = b.getattr("argument_name")?;
        if args.contains(&key)? {
            projected.set_item(b.getattr("provider_name")?, args.get_item(key)?)?;
        }
    }
    json(projected.as_any())?;
    Ok(projected)
}

fn projection(eva: &Obj<'_>, provider: &Obj<'_>, bindings: &Obj<'_>) -> PyResult<()> {
    const BAD: &str = "MCP gateway provider input schema is unsupported";
    const INCOMPLETE: &str = "MCP gateway argument projection is incomplete";
    let py = provider.py();
    let required = get(eva, "required")?;
    let inputs = provider.call_method1("get", ("properties", PyDict::new(py)))?;
    let needed = provider.call_method1("get", ("required", PyList::empty(py)))?;
    let extra = provider.call_method1("get", ("additionalProperties", true))?;
    ensure(
        get(eva, "properties")?.is_instance_of::<PyDict>()
            && required.is_instance_of::<PyList>()
            && inputs.is_instance_of::<PyDict>()
            && needed.is_instance_of::<PyList>()
            && get(provider, "type")?.eq("object")?
            && (extra.is_instance_of::<PyBool>() || extra.is_instance_of::<PyDict>()),
        BAD,
    )?;
    let mut names = HashSet::new();
    for key in needed.try_iter()? {
        let key = key?;
        ensure(
            key.is_instance_of::<PyString>()
                && inputs.contains(&key)?
                && names.insert(key.extract::<String>()?),
            BAD,
        )?;
    }
    for binding in bindings.try_iter()? {
        let binding = binding?;
        let key = binding.getattr("provider_name")?;
        ensure(inputs.contains(&key)?, INCOMPLETE)?;
        if names.remove(key.extract::<&str>()?) {
            ensure(required.contains(binding.getattr("argument_name")?)?, INCOMPLETE)?;
        }
    }
    ensure(names.is_empty(), INCOMPLETE)
}

#[pyfunction]
fn mcp_catalog_row<'p>(row: &Obj<'p>, contract: &str, unreachable: &Obj<'_>) -> PyResult<Map<'p>> {
    const UNSAFE: &str = "MCP gateway tool is not safely executable";
    ensure(matches!(contract, V1 | V2 | V3 | V4), "MCP gateway catalog contract is invalid")?;
    let py = row.py();
    let selected = PyDict::new(py);
    let annotations = get(row, "annotations")?;
    if annotations.is_truthy()? {
        selected.set_item("annotations", annotations)?;
    } else {
        selected.set_item("annotations", PyDict::new(py))?;
    }
    for key in ["name", "visibility"] {
        selected.set_item(key, get(row, key)?)?;
    }
    for key in ["deprecated", "enabled", "reachable"] {
        selected.set_item(key, literal(&get(row, key)?, true))?;
    }
    for (name, alias) in [
        ("input_schema", "inputSchema"),
        ("integration_type", "integrationType"),
        ("request_type", "requestType"),
        ("output_schema", "outputSchema"),
    ] {
        let v = row.call_method1("get", (name, get(row, alias)?))?;
        if name != "output_schema" || (contract != V1 && !v.is_none()) {
            selected.set_item(name, v)?;
        }
    }
    let out = selected.as_any();
    json(out)?;
    ensure(
        get(out, "integration_type")?.eq("MCP")?
            && literal(&get(out, "enabled")?, true)
            && literal(&get(out, "deprecated")?, false)
            && matches!(get(out, "visibility")?.extract::<&str>().ok(), Some("private" | "team" | "public"))
            && get(out, "input_schema")?.is_instance_of::<PyDict>(),
        UNSAFE,
    )?;
    if literal(&get(row, "reachable")?, false) {
        return Err(PyErr::from_value(
            unreachable.call1(("MCP gateway tool is not safely executable: unreachable",))?,
        ));
    }
    ensure(literal(&get(out, "reachable")?, true), UNSAFE)?;
    Ok(selected)
}

#[pyfunction]
fn mcp_catalog_page<'p>(page: &Obj<'p>, rows: &Bound<'p, PyList>, seen: &Obj<'p>) -> PyResult<Obj<'p>> {
    ensure(
        page.is_instance_of::<PyDict>()
            && page.contains("nextCursor")?
            && get(page, "tools")?.is_instance_of::<PyList>(),
        "MCP gateway catalog page is invalid",
    )?;
    let tools = page.get_item("tools")?;
    rows.call_method1("extend", (&tools,))?;
    ensure(rows.len() <= 1024, "MCP gateway catalog is invalid")?;
    let cursor = page.get_item("nextCursor")?;
    if !cursor.is_none() {
        ensure(
            cursor.is_instance_of::<PyString>()
                && (1..=4096).contains(&cursor.len()?)
                && !seen.contains(&cursor)?
                && tools.is_truthy()?
                && rows.len() < 1024,
            "MCP gateway catalog cursor is invalid",
        )?;
        seen.call_method1("add", (&cursor,))?;
    }
    Ok(cursor)
}

type Catalog<'p> = (Map<'p>, Map<'p>, Map<'p>, Option<Obj<'p>>);
#[pyfunction]
fn mcp_verify_catalog<'p>(rows: &Obj<'p>, specs: &Obj<'p>, unreachable: &Obj<'p>) -> PyResult<Catalog<'p>> {
    let py = rows.py();
    let by_name = PyDict::new(py);
    for row in rows.try_iter()? {
        let row = row?;
        ensure(
            row.is_instance_of::<PyDict>() && get(&row, "name")?.is_instance_of::<PyString>(),
            "MCP gateway catalog row is invalid",
        )?;
        let name = row.get_item("name")?;
        ensure(!by_name.contains(&name)?, "MCP gateway catalog contains duplicate tools")?;
        by_name.set_item(name, row)?;
    }
    let verified = PyDict::new(py);
    let inputs = PyDict::new(py);
    let outputs = PyDict::new(py);
    let mut failure = None;
    // Cache one canonical projection per version and row for this catalog
    // snapshot only. Both phases still need their own pinned argument check.
    let mut cache = std::collections::HashMap::new();
    for spec in specs.try_iter()? {
        let spec = spec?;
        let version = spec.getattr("contract")?.extract::<String>()?;
        let schema = spec.getattr("descriptor")?.getattr("input_schema")?;
        let mut routes = Vec::with_capacity(2);
        for (i, phase) in ["execute", "observe"].into_iter().enumerate() {
            let name = spec.getattr(NAME_FIELDS[i + 2])?.extract::<String>()?;
            let row = by_name
                .get_item(&name)?
                .ok_or_else(|| PyRuntimeError::new_err("MCP gateway required tool is absent"))?;
            let key = (version.clone(), name.clone());
            let (selected, actual) = match cache.entry(key) {
                std::collections::hash_map::Entry::Occupied(e) => e.into_mut(),
                std::collections::hash_map::Entry::Vacant(e) => {
                    match mcp_catalog_row(&row, &version, unreachable) {
                        Ok(d) => {
                            let hash = digest(d.as_any())?;
                            e.insert((d, hash))
                        }
                        Err(err) if err.is_instance(py, unreachable) => {
                            if failure.is_none() {
                                failure = Some(err.into_value(py).into_bound(py).into_any());
                            }
                            continue;
                        }
                        Err(err) => return Err(err),
                    }
                }
            };
            let expected = spec.getattr(HASH_FIELDS[i])?;
            let bindings = spec.getattr(BINDINGS[i])?;
            let hash = if actual.as_any().eq(&expected)? {
                actual.clone()
            } else {
                let kw = record!(py,"row"=>row,"rows"=>rows,"selected"=>&*selected,
                    "expected_sha256"=>expected,"admitted_schema"=>&schema,"bindings"=>&bindings);
                let admission = py
                    .import("eva.adapters.connectors.mcp_filesystem_contract")?
                    .getattr("compatible_filesystem_admission")?
                    .call((), Some(&kw))?;
                ensure(!admission.is_none(), "MCP gateway tool differs from the sealed catalog")?;
                digest(&admission)?
            };
            let input = selected.as_any().get_item("input_schema")?;
            projection(&schema, &input, &bindings)?;
            let output = get(selected.as_any(), "output_schema")?;
            ensure(
                output.is_none() || output.is_instance_of::<PyDict>(),
                "MCP gateway output schema is invalid",
            )?;
            routes.push((name, hash, spec.getattr(NAME_FIELDS[i])?, phase, input, output));
        }
        // Never publish one half of an unreachable execute/observe pair.
        if routes.len() == 2 {
            for (name, hash, tool, phase, input, output) in routes {
                verified.set_item(name, hash)?;
                inputs.set_item((&tool, phase), input)?;
                if !output.is_none() {
                    outputs.set_item(tool, output)?;
                }
            }
        }
    }
    Ok((verified, inputs, outputs, failure))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        mcp_config,
        mcp_binding,
        mcp_spec,
        mcp_configuration,
        mcp_arguments,
        mcp_catalog_row,
        mcp_catalog_page,
        mcp_verify_catalog,
        mcp_plan,
        mcp_request,
        mcp_request_hash,
        mcp_rpc_id,
        mcp_dispatch,
        mcp_invocation,
        mcp_observation,
        mcp_result
    );
    Ok(())
}

#[pyfunction]
pub(crate) fn mcp_plan<'p>(
    spec: &Obj<'p>,
    args: &Obj<'p>,
    execute: &Obj<'p>,
    observe: &Obj<'p>,
    planner: &Obj<'p>,
    constructor: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = spec.py();
    let proof = PyDict::new(py);
    for b in spec.getattr("proof_bindings")?.try_iter()? {
        let b = b?;
        proof.set_item(b.getattr("observed_name")?, args.get_item(b.getattr("argument_name")?)?)?;
    }
    let kind = spec.getattr("operation_kind")?;
    let hash = spec.getattr("configuration_sha256")?;
    let receipt = record!(py,"catalog_sha256"=>spec.getattr("execute_catalog_sha256")?,
        "tool_configuration_sha256"=>&hash,"transport"=>"mcp_gateway");
    if kind.eq("invoke")? {
        receipt.set_item("operation_kind", "invoke")?;
        receipt.set_item("external_state_verified", false)?;
        receipt.set_item("result_meaning", "Provider response; not independent external-state readback.")?;
    }
    let kw = record!(py,"tool_name"=>spec.getattr("execute_tool_name")?,"arguments"=>execute,"expected_proof"=>proof,
        "observation_tool_name"=>spec.getattr("observe_tool_name")?,"observation_arguments"=>observe,
        "tool_configuration_sha256"=>hash,"receipt_output"=>receipt,
        "observation_output_key"=>(!kind.eq("effect")?).then_some("result"),
        "execution_timeout_seconds"=>planner.getattr("_execution_timeout_seconds")?,
        "verification_timeout_seconds"=>planner.getattr("_verification_timeout_seconds")?);
    constructor.call((), Some(&kw))
}

#[pyfunction]
pub(crate) fn mcp_request(command: &Obj<'_>, spec: &Obj<'_>) -> PyResult<()> {
    const DIFFERENT: &str = "MCP gateway durable tool binding differs";
    ensure(
        command.getattr("tool_configuration_sha256")?.eq(spec.getattr("configuration_sha256")?)?,
        DIFFERENT,
    )?;
    let kind = spec.getattr("operation_kind")?;
    let name = command.getattr("observation_tool_name")?;
    let args = command.getattr("observation_arguments")?;
    if !kind.eq("effect")? {
        ensure(
            command.getattr("arguments")?.eq(&args)?
                && command.getattr("expected_proof")?.eq(PyDict::new(command.py()))?,
            &format!("MCP gateway durable {} binding differs", kind.extract::<&str>()?),
        )?;
    }
    if name.is_none() && args.is_none() && spec.getattr("contract")?.eq(V1)? {
        return Ok(());
    }
    ensure(name.eq(spec.getattr("observe_tool_name")?)? && !args.is_none(), DIFFERENT)
}

#[pyfunction]
pub(crate) fn mcp_rpc_id(command: &Obj<'_>, phase: &str, name: &Obj<'_>, args: &Obj<'_>) -> PyResult<String> {
    let d = attrs(command, &["operation_id", "tool_configuration_sha256"])?;
    d.set_item("arguments", args)?;
    d.set_item("phase", phase)?;
    d.set_item("tool_name", name)?;
    Ok(digest(d.as_any())?.extract::<&str>()?.chars().take(32).collect())
}

#[pyfunction]
fn mcp_request_hash<'p>(command: &Obj<'p>) -> PyResult<Obj<'p>> {
    digest(
        attrs(
            command,
            &[
                "thread_id",
                "operation_id",
                "tool_name",
                "arguments",
                "observation_tool_name",
                "observation_arguments",
                "expected_proof",
                "tool_configuration_sha256",
            ],
        )?
        .as_any(),
    )
}

fn bounded(value: &Obj<'_>, kind: &str) -> PyResult<()> {
    let py = value.py();
    let kw = record!(py,"ensure_ascii"=>false,"separators"=>(",",":"),"allow_nan"=>false);
    let s = py.import("json")?.getattr("dumps")?.call((value,), Some(&kw))?;
    if s.extract::<&str>()?.len() > 65536 {
        return Err(PyRuntimeError::new_err(format!(
            "MCP gateway {kind} result exceeds 65536 bytes; request a smaller result"
        )));
    }
    Ok(())
}

#[pyfunction]
fn mcp_dispatch<'p>(
    command: &Obj<'p>,
    spec: &Obj<'p>,
    output: &Obj<'p>,
    constructor: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = command.py();
    let kind = spec.getattr("operation_kind")?;
    if kind.eq("read")? {
        return constructor.call1((
            true,
            command.getattr("tool_configuration_sha256")?,
            record!(py,"operation_kind"=>"read","provider_call_deferred"=>true),
        ));
    }
    let invoke = kind.eq("invoke")?;
    if invoke {
        bounded(output, "invoke")?;
    }
    let hash = digest(output)?;
    let details = record!(py,"gateway_output_sha256"=>&hash);
    if invoke {
        details.set_item("operation_kind", "invoke")?;
        details.set_item("invocation_response", output)?;
        details.set_item("invocation_request_sha256", mcp_request_hash(command)?)?;
        details.set_item("tool_configuration_sha256", spec.getattr("configuration_sha256")?)?;
    }
    constructor.call1((true, hash, details))
}

#[pyfunction]
fn mcp_invocation<'p>(
    command: &Obj<'p>,
    spec: &Obj<'p>,
    dispatch: &Obj<'p>,
    constructor: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = spec.py();
    let facts = record!(py,"source"=>"mcp_gateway_invocation_response","external_state_verified"=>false);
    if dispatch.is_none() || !dispatch.getattr("details")?.contains("invocation_response")? {
        facts.set_item("reason", "Durable invocation response is missing; automatic replay is unsafe.")?;
        return constructor.call1(("pending", PyDict::new(py), facts));
    }
    let details = dispatch.getattr("details")?;
    let output = details.get_item("invocation_response")?;
    let config = spec.getattr("configuration_sha256")?;
    let req = get(&details, "invocation_request_sha256")?;
    ensure(
        dispatch.getattr("accepted")?.is_truthy()?
            && get(&details, "operation_kind")?.eq("invoke")?
            && get(&details, "tool_configuration_sha256")?.eq(&config)?
            && req.eq(mcp_request_hash(command)?)?
            && output.is_instance_of::<PyDict>(),
        "MCP gateway durable invocation binding differs",
    )?;
    bounded(&output, "invoke")?;
    let hash = digest(&output)?;
    ensure(
        get(&details, "gateway_output_sha256")?.eq(&hash)? && dispatch.getattr("provider_ref")?.eq(&hash)?,
        "MCP gateway durable invocation response differs",
    )?;
    facts.set_item("observation", output)?;
    facts.set_item("observation_sha256", hash)?;
    facts.set_item("invocation_request_sha256", req)?;
    facts.set_item("tool_configuration_sha256", config)?;
    constructor.call1(("verified", PyDict::new(py), facts))
}

#[pyfunction]
fn mcp_observation<'p>(spec: &Obj<'p>, output: &Obj<'p>, constructor: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = spec.py();
    let observed = PyDict::new(py);
    let facts = PyDict::new(py);
    if spec.getattr("operation_kind")?.eq("read")? {
        if output.contains("eva_mcp_read_error")? {
            let error = record!(py,"source"=>"mcp_gateway_read_error","operation_kind"=>"read","error"=>output.get_item("eva_mcp_read_error")?);
            return constructor.call1(("conflict", observed, error));
        }
        bounded(output, "read")?;
        facts.set_item("source", "mcp_gateway_read")?;
        facts.set_item("observation", output)?;
    } else {
        facts.set_item("source", "mcp_gateway_readback")?;
        for b in spec.getattr("proof_bindings")?.try_iter()? {
            let name = b?.getattr("observed_name")?;
            ensure(output.contains(&name)?, "MCP gateway readback omitted required proof")?;
            observed.set_item(&name, output.get_item(&name)?)?;
        }
    }
    facts.set_item("observation_sha256", digest(output)?)?;
    constructor.call1(("verified", observed, facts))
}

// Both transports treat provider text as untrusted. A read may return a
// bounded diagnostic; a failed write never becomes independent evidence.
#[pyfunction(signature=(response,rpc_id,read,rejected))]
fn mcp_result<'p>(
    response: &Obj<'p>,
    rpc_id: Option<&str>,
    read: bool,
    rejected: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    const INVALID: &str = "MCP gateway JSON tool output is invalid";
    const UNSUPPORTED: &str = "MCP gateway tool output is unsupported";
    const RESERVED: &str = "MCP gateway output uses a reserved key";
    let py = response.py();
    let sdk = rpc_id.is_none();
    let (result, error, content) = if let Some(id) = rpc_id {
        ensure(
            response.is_instance_of::<PyDict>()
                && get(response, "jsonrpc")?.eq("2.0")?
                && get(response, "id")?.eq(id)?,
            "MCP gateway returned an invalid RPC envelope",
        )?;
        if !get(response, "error")?.is_none() {
            return Err(PyErr::from_value(rejected.call1(("MCP gateway rejected the tool call",))?));
        }
        let result = get(response, "result")?;
        ensure(result.is_instance_of::<PyDict>(), "MCP gateway returned no tool result")?;
        let error = literal(&get(&result, "isError")?, true);
        let content = get(&result, "content")?;
        (result, error, content)
    } else {
        (
            response.clone(),
            response.getattr("is_error")?.is_truthy()?,
            if response.hasattr("content")? {
                response.getattr("content")?
            } else {
                py.None().into_bound(py)
            },
        )
    };
    if error {
        let messages = PyList::empty(py);
        if content.is_instance_of::<PyList>() || (sdk && content.is_truthy()?) {
            for item in content.try_iter()?.take(2) {
                let item = item?;
                let text = if sdk {
                    item.getattr("text").ok().filter(|v| v.is_truthy().unwrap_or(false))
                } else if item.is_instance_of::<PyDict>() && get(&item, "type")?.eq("text")? {
                    Some(get(&item, "text")?)
                } else {
                    None
                };
                if let Some(text) = text.filter(|s| s.is_instance_of::<PyString>()) {
                    messages.append(text.get_item(pyo3::types::PySlice::new(py, 0, 4096, 1))?)?;
                }
            }
        }
        if messages.is_empty() {
            messages.append(if read {
                "MCP read failed"
            } else {
                "MCP tool reported an error without a text message."
            })?;
        }
        if read {
            return Ok(record!(py,"eva_mcp_read_error"=>record!(py,"messages"=>messages)).into_any());
        }
        let diagnostic = record!(py,"source"=>"mcp_gateway_tool_error","untrusted"=>true,"messages"=>messages,"effect_outcome"=>"unknown");
        let kw = record!(py,"diagnostic"=>diagnostic);
        return Err(PyErr::from_value(rejected.call(("MCP tool rejected the operation",), Some(&kw))?));
    }
    let structured =
        if sdk { result.getattr("structured_content")? } else { get(&result, "structuredContent")? };
    let out = if structured.is_instance_of::<PyDict>() {
        structured
    } else {
        ensure(sdk || structured.is_none(), "MCP gateway structured output is invalid")?;
        let text = if sdk {
            if content.is_truthy()? {
                py.import("builtins")?.call_method1("getattr", (content.get_item(0)?, "text", ""))?
            } else {
                PyString::new(py, "{}").into_any()
            }
        } else {
            ensure(content.is_instance_of::<PyList>() && content.len()? == 1, UNSUPPORTED)?;
            let item = content.get_item(0)?;
            ensure(
                item.is_instance_of::<PyDict>()
                    && get(&item, "type")?.eq("text")?
                    && get(&item, "text")?.is_instance_of::<PyString>(),
                UNSUPPORTED,
            )?;
            let text = item.get_item("text")?;
            ensure(text.extract::<&str>()?.len() <= 1_048_576, "MCP gateway tool output is too large")?;
            text
        };
        let json = py.import("json")?;
        let decoded = match json.call_method1("loads", (&text,)) {
            Ok(data) => data,
            Err(e) if e.is_instance(py, &json.getattr("JSONDecodeError")?) => {
                record!(py,"text"=>text).into_any()
            }
            Err(e) => return Err(e),
        };
        if sdk {
            ensure(decoded.is_instance_of::<PyDict>() && !decoded.contains("eva_mcp_read_error")?, INVALID)?;
        } else {
            ensure(decoded.is_instance_of::<PyDict>(), "MCP gateway JSON tool output must be an object")?;
        }
        decoded
    };
    ensure(!out.contains("eva_mcp_read_error")?, RESERVED)?;
    json(&out)?;
    Ok(out)
}

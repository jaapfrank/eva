//! Gateway provider policy. The adapter owns I/O, cancellation and journal
//! capture. Route selection is shared by the direct browser and MCP calls.
use crate::Obj;
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};
use std::collections::{BTreeSet, HashSet};

mod capture;

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    capture::register(m)?;
    m.add_function(wrap_pyfunction!(gateway_settings, m)?)?;
    m.add_function(wrap_pyfunction!(gateway_catalog_policy, m)?)?;
    m.add_function(wrap_pyfunction!(gateway_authorize, m)?)?;
    m.add_function(wrap_pyfunction!(gateway_planner, m)?)?;
    m.add_function(wrap_pyfunction!(gateway_index, m)?)?;
    m.add_function(wrap_pyfunction!(gateway_project, m)?)?;
    m.add_function(wrap_pyfunction!(gateway_prepare, m)?)?;
    m.add_function(wrap_pyfunction!(gateway_route, m)?)?;
    m.add_function(wrap_pyfunction!(gateway_result, m)?)?;
    m.add_function(wrap_pyfunction!(gateway_rpc, m)?)?;
    m.add_function(wrap_pyfunction!(discovery_binding, m)?)?;
    m.add_function(wrap_pyfunction!(discovery_fields, m)?)?;
    m.add_function(wrap_pyfunction!(discovery_accepts, m)?)?;
    m.add_function(wrap_pyfunction!(discovery_plan, m)?)?;
    m.add_function(wrap_pyfunction!(discovery_route, m)?)?;
    m.add_function(wrap_pyfunction!(connector_owner, m)?)?;
    m.add_function(wrap_pyfunction!(connector_current, m)?)?;
    m.add_function(wrap_pyfunction!(connector_catalog, m)?)?;
    Ok(())
}
type Map<'p> = Bound<'p, PyDict>;
fn err(message: &'static str) -> PyErr {
    PyRuntimeError::new_err(message)
}
fn invalid(message: &'static str) -> PyErr {
    PyValueError::new_err(message)
}
fn denied(api: &Obj<'_>, message: &'static str) -> PyResult<PyErr> {
    Ok(PyErr::from_value(api.get_item("ConversationConflict")?.call1((message,))?))
}
fn valid_principal(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f'))
}
fn env_value(env: &Obj<'_>, name: &str) -> PyResult<String> {
    env.call_method1("get", (name, ""))?.call_method0("strip")?.extract()
}
type Settings<'p> = (String, String, String, String, bool, Bound<'p, PyTuple>);
#[pyfunction]
fn gateway_settings<'p>(env: &Obj<'p>) -> PyResult<Option<Settings<'p>>> {
    if env.contains("EVA_MCP_GATEWAY_TOKEN")? {
        return Err(err("EVA_MCP_GATEWAY_TOKEN is forbidden; use EVA_MCP_GATEWAY_TOKEN_FILE"));
    }
    let value = |key: &str| env_value(env, &format!("EVA_MCP_GATEWAY_{key}"));
    let base = value("URL")?;
    let token = value("TOKEN_FILE")?;
    let main = value("CATALOG_FILE")?;
    let extra = value("ADDITIONAL_CATALOG_FILE")?;
    if main.is_empty()
        && extra.is_empty()
        && ((base.is_empty() && token.is_empty())
            || (!env_value(env, "EVA_MCP_AUTONOMY_MANDATE_FILE")?.is_empty()
                && !env_value(env, "EVA_MCP_REGISTRATION_TOKEN_FILE")?.is_empty()))
    {
        return Ok(None);
    }
    if base.is_empty() || token.is_empty() || main.is_empty() {
        return Err(err("MCP gateway provider configuration is incomplete"));
    }
    let plain = match value("ALLOW_PLAIN_HTTP")?.to_ascii_lowercase().as_str() {
        "true" => true,
        "false" => false,
        _ => return Err(err("EVA_MCP_GATEWAY_ALLOW_PLAIN_HTTP is invalid")),
    };
    let raw = value("PRINCIPAL_SHA256_ALLOWLIST")?;
    let principals = raw.split(',').map(str::trim).filter(|s| !s.is_empty()).collect::<BTreeSet<_>>();
    if principals.is_empty() || principals.iter().any(|id| !valid_principal(id)) {
        return Err(err("MCP gateway principal allowlist is required and must contain SHA-256 values"));
    }
    Ok(Some((base, token, main, extra, plain, PyTuple::new(env.py(), principals)?)))
}

// Keep individual catalog contracts sealed. Older readback receipts must
// continue to bind when a second catalog adds invocation-only tools.
#[pyfunction]
fn gateway_catalog_policy(
    specs: &Obj<'_>,
    principals: &Obj<'_>,
    combined: bool,
    managed: bool,
) -> PyResult<bool> {
    let mut ids = HashSet::new();
    for id in principals.try_iter()? {
        let id = id?.extract::<String>()?;
        if !valid_principal(&id) || !ids.insert(id) {
            return Err(invalid("MCP gateway principal allowlist is invalid"));
        }
    }
    if ids.is_empty() {
        return Err(invalid("MCP gateway principal allowlist is invalid"));
    }
    let mut browser = ids.len() == 1 && specs.len()? > 0;
    let mut names = HashSet::new();
    let mut routes = HashSet::new();
    if combined || managed || browser {
        for spec in specs.try_iter()? {
            let spec = spec?;
            let name = spec.getattr("descriptor")?.getattr("name")?.extract::<String>()?;
            browser &= spec.getattr("operation_kind")?.eq("invoke")? && name.starts_with("browser_");
            if combined
                && (specs.len()? > 128
                    || !names.insert(name)
                    || !routes.insert(spec.getattr("execute_tool_name")?.extract::<String>()?))
            {
                return Err(err("MCP gateway combined catalog contains duplicate tools or exceeds limit"));
            }
            if !combined && !browser {
                break;
            }
        }
    }
    if managed && !browser {
        return Err(invalid("managed direct browser requires a dedicated single-owner catalog"));
    }
    Ok(browser)
}
#[pyfunction]
fn gateway_authorize(api: &Obj<'_>, settings: &Obj<'_>, turn: &Obj<'_>) -> PyResult<()> {
    let principal = turn.getattr("principal_id")?;
    if api.get_item("guest_turn")?.call1((turn,))?.is_truthy()? {
        return Err(denied(api, "MCP gateway is unavailable for this audience")?);
    }
    let audience = turn.getattr("audience")?;
    let hash = turn
        .py()
        .import("hashlib")?
        .call_method1("sha256", (principal.call_method0("encode")?,))?
        .call_method0("hexdigest")?;
    if !audience.getattr("kind")?.eq("private_person")?
        || !audience.getattr("principal_id")?.eq(principal)?
        || !settings.getattr("principal_sha256_allowlist")?.contains(hash)?
    {
        return Err(denied(api, "MCP gateway is unavailable for this audience")?);
    }
    Ok(())
}

#[pyfunction]
fn gateway_index<'p>(specs: &Obj<'p>) -> PyResult<Map<'p>> {
    if !specs.is_truthy()? {
        return Err(invalid("MCP gateway tool catalog cannot be empty"));
    }
    let index = PyDict::new(specs.py());
    for spec in specs.try_iter()? {
        let spec = spec?;
        index.set_item(spec.getattr("execute_tool_name")?, spec)?;
    }
    if index.len() != specs.len()? {
        return Err(invalid("MCP gateway execute route is duplicated"));
    }
    Ok(index)
}
#[pyfunction]
fn gateway_planner<'p>(
    specs: &Obj<'p>,
    schemas: &Obj<'p>,
    execute: &Obj<'p>,
    verify: &Obj<'p>,
) -> PyResult<(Map<'p>, Obj<'p>)> {
    let invalid_catalog = || invalid("MCP gateway action catalog is invalid");
    if !specs.is_truthy()? || !execute.ge(1)? || !execute.le(60)? || !verify.ge(1)? || !verify.le(60)? {
        return Err(invalid_catalog());
    }
    let index = PyDict::new(specs.py());
    for spec in specs.try_iter()? {
        let spec = spec?;
        index.set_item(spec.getattr("descriptor")?.getattr("name")?, spec)?;
    }
    if index.len() != specs.len()? {
        return Err(invalid_catalog());
    }
    if !schemas.is_none() {
        return Ok((index, schemas.clone()));
    }
    let fallback = PyDict::new(specs.py());
    for (_, spec) in index.iter() {
        if !spec.getattr("contract")?.eq("EvaMcpGatewayProvider/v1")? {
            return Err(invalid("MCP gateway v2/v3/v4 planner requires verified schemas"));
        }
        let schema = spec.getattr("descriptor")?.getattr("input_schema")?;
        for (attr, phase) in PHASES {
            fallback.set_item((spec.getattr(attr)?, phase), &schema)?;
        }
    }
    Ok((index, fallback.into_any()))
}
const PHASES: [(&str, &str); 2] = [("execute_tool_name", "execute"), ("observe_tool_name", "observe")];
fn schema<'p>(schemas: &Obj<'p>, spec: &Obj<'p>, phase: usize) -> PyResult<Obj<'p>> {
    let (attr, key) = PHASES[phase];
    schemas.call_method1("get", ((spec.getattr(attr)?, key),))
}
fn validate(api: &Obj<'_>, args: &Obj<'_>, schema: &Obj<'_>, path: &str, provider: bool) -> PyResult<()> {
    let kw = PyDict::new(api.py());
    kw.set_item("provider_schema", provider)?;
    api.get_item("validate_schema_value")?.call((args, schema, path), Some(&kw))?;
    Ok(())
}

use crate::extensions::mcp::{mcp_arguments, mcp_plan, mcp_request, mcp_rpc_id};
#[pyfunction]
fn gateway_project<'p>(
    api: &Obj<'p>,
    planner: &Obj<'p>,
    call: &Obj<'p>,
) -> PyResult<(Obj<'p>, Map<'p>, Map<'p>, bool)> {
    let spec = planner.getattr("_specs")?.call_method1("get", (call.getattr("name")?,))?;
    if spec.is_none() {
        return Err(denied(api, "MCP gateway action is unavailable")?);
    }
    let args = call.getattr("arguments")?;
    validate(api, &args, &spec.getattr("descriptor")?.getattr("input_schema")?, "arguments", false)?;
    let execute = mcp_arguments(&args, &spec.getattr("execute_argument_bindings")?)?;
    let observe = mcp_arguments(&args, &spec.getattr("observe_argument_bindings")?)?;
    let schemas = planner.getattr("_provider_input_schemas")?;
    let missing = schema(&schemas, &spec, 0)?.is_none() || schema(&schemas, &spec, 1)?.is_none();
    Ok((spec, execute, observe, missing))
}
#[pyfunction]
fn gateway_prepare<'p>(
    api: &Obj<'p>,
    planner: &Obj<'p>,
    turn: &Obj<'p>,
    args: &Obj<'p>,
    project: &Obj<'p>,
    cause: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let spec = project.get_item(0)?;
    let execute = project.get_item(1)?;
    let observe = project.get_item(2)?;
    // A verification await may have replaced the snapshot. Check both phases
    // against one snapshot before binding any action to it.
    let schemas = planner.getattr("_provider_input_schemas")?;
    let first = schema(&schemas, &spec, 0)?;
    let second = schema(&schemas, &spec, 1)?;
    if first.is_none() || second.is_none() {
        let error = denied(api, "MCP gateway catalog was not verified")?;
        if cause.is_instance(&api.get_item("McpGatewayUnavailable")?)?
            || cause.is_instance(&api.get_item("McpGatewayToolUnreachable")?)?
        {
            error.set_cause(api.py(), Some(PyErr::from_value(cause.clone())));
        }
        return Err(error);
    }
    validate(api, &execute, &first, "execute_arguments", true)?;
    validate(api, &observe, &second, "observe_arguments", true)?;
    if spec.getattr("execute_tool_name")?.eq("aide2_zelfontwikkeling_en_herstel")?
        && execute.call_method1("get", ("actie",))?.eq("stel_kern_pr_voor")?
        && !api
            .py()
            .import("eva.operations.aide2_practice")?
            .call_method1("bind_proposal", (turn, &execute))?
            .is_truthy()?
    {
        return Err(denied(api, "a matching failed private skill trial is required")?);
    }
    mcp_plan(&spec, args, &execute, &observe, planner, &api.get_item("ConversationToolPreparation")?)
}

// No I/O for the dispatch half of a read or the observation half of an
// invocation. In particular a missing invocation receipt never grants retry.
type Route<'p> = (Obj<'p>, Obj<'p>, String, Option<&'static str>);
#[pyfunction]
fn gateway_route<'p>(
    api: &Obj<'p>,
    adapter: &Obj<'p>,
    command: &Obj<'p>,
    observe: bool,
) -> PyResult<(Obj<'p>, Option<Route<'p>>)> {
    let spec =
        adapter.getattr("_by_execute_name")?.call_method1("get", (command.getattr("tool_name")?,))?;
    if spec.is_none() {
        return Err(invalid("MCP gateway command is unsupported"));
    }
    mcp_request(command, &spec)?;
    let kind = spec.getattr("operation_kind")?;
    let invocation = kind.eq("invoke")?;
    let read = kind.eq("read")?;
    if observe && invocation {
        return Ok((spec, None));
    }
    let phase = usize::from(observe);
    let mut name = spec.getattr(PHASES[phase].0)?;
    let mut args = command.getattr("arguments")?;
    if observe {
        let watch = command.getattr("observation_tool_name")?;
        let inputs = command.getattr("observation_arguments")?;
        if watch.is_truthy()? {
            name = watch;
        }
        if !inputs.is_none() {
            args = inputs;
        }
    }
    let input = schema(&adapter.getattr("_verified_input_schemas")?, &spec, phase)?;
    if input.is_none() {
        return Err(err(if observe {
            "MCP gateway observe catalog is not verified"
        } else {
            "MCP gateway execute catalog is not verified"
        }));
    }
    validate(api, &args, &input, if observe { "observe_arguments" } else { "execute_arguments" }, true)?;
    if !observe && read {
        return Ok((spec, None));
    }
    let rpc = mcp_rpc_id(command, PHASES[phase].1, &name, &args)?;
    let capture = if read {
        Some("read")
    } else if invocation {
        Some("invoke")
    } else {
        None
    };
    Ok((spec, Some((name, args, rpc, capture))))
}
#[pyfunction]
fn gateway_result(
    api: &Obj<'_>,
    adapter: &Obj<'_>,
    spec: &Obj<'_>,
    name: &Obj<'_>,
    output: &Obj<'_>,
    observe: bool,
) -> PyResult<bool> {
    let kind = spec.getattr("operation_kind")?;
    if observe && kind.eq("read")? && output.contains("eva_mcp_read_error")? {
        return Ok(false);
    }
    if observe || kind.eq("invoke")? {
        let schema = adapter.getattr("_verified_output_schemas")?.call_method1("get", (name,))?;
        if !schema.is_none() {
            let provider = !observe
                || matches!(
                    spec.getattr("contract")?.extract::<&str>()?,
                    "EvaMcpGatewayProvider/v3" | "EvaMcpGatewayProvider/v4"
                );
            validate(
                api,
                output,
                &schema,
                if observe { "observe_output" } else { "invoke_output" },
                provider,
            )?;
        }
    }
    Ok(true)
}
#[pyfunction]
fn gateway_rpc<'p>(rpc: &str, name: &str, args: &Obj<'p>) -> PyResult<Map<'p>> {
    let py = args.py();
    let binding = PyDict::new(py);
    binding.set_item("rpc_id", rpc)?;
    let key = py.import("eva.contracts.canonical_json")?.call_method1("canonical_sha256", (binding,))?;
    let meta = PyDict::new(py);
    meta.set_item("eva_effect_key", key)?;
    let params = PyDict::new(py);
    params.set_item("arguments", args)?;
    params.set_item("name", name)?;
    params.set_item("_meta", meta)?;
    let request = PyDict::new(py);
    request.set_item("id", rpc)?;
    request.set_item("jsonrpc", "2.0")?;
    request.set_item("method", "tools/call")?;
    request.set_item("params", params)?;
    Ok(request)
}

use pyo3::types::{PyBool, PyList, PySet, PyString};
fn managed(adapter: &Obj<'_>, binding: &Obj<'_>) -> PyResult<bool> {
    let browser = adapter.getattr("_browser_autostart")?;
    Ok(!browser.is_none()
        && browser.call_method1("matches", (binding.getattr("connector_id")?,))?.is_truthy()?)
}
#[pyfunction]
fn discovery_binding(api: &Obj<'_>, binding: &Obj<'_>) -> PyResult<()> {
    let bad = || invalid("MCP connector execution binding is invalid");
    if !binding.getattr("spec")?.is_instance(&api.get_item("McpGatewayToolSpec")?)?
        || !binding.getattr("config")?.is_instance(&api.get_item("McpGatewayConfig")?)?
    {
        return Err(bad());
    }
    for key in ["connector_id", "tool_id"] {
        let value = binding.getattr(key)?;
        if !value.is_instance_of::<PyString>()
            || value.len()? > 240
            || !value.call_method0("strip")?.is_truthy()?
        {
            return Err(bad());
        }
    }
    Ok(())
}
#[pyfunction]
fn discovery_fields(api: &Obj<'_>, binding: &Obj<'_>, args: &Obj<'_>) -> PyResult<()> {
    let py = args.py();
    let schema = binding.getattr("spec")?.getattr("descriptor")?.getattr("input_schema")?;
    let required = schema.call_method1("get", ("required",))?;
    let props = schema.call_method1("get", ("properties",))?;
    if !schema.call_method1("get", ("type",))?.eq("object")?
        || !schema.call_method1("get", ("additionalProperties",))?.is(PyBool::new(py, false))
        || !required.is_instance_of::<PyList>()
        || !props.is_instance_of::<PyDict>()
    {
        return Ok(());
    }
    let missing = PySet::empty(py)?;
    for item in required.try_iter()? {
        let key = item?;
        if !key.is_instance_of::<PyString>() || !props.contains(&key)? {
            return Ok(());
        }
        if !args.contains(&key)? {
            missing.add(key)?;
        }
    }
    let retained = PyDict::new(py);
    for (key, value) in args.cast::<PyDict>()?.iter() {
        if props.contains(&key)? {
            retained.set_item(key, value)?;
        }
    }
    if !missing.is_empty() || retained.len() != args.len()? {
        return Err(PyErr::from_value(api.get_item("McpArgumentFieldsRejected")?.call1((
            binding.getattr("tool_id")?,
            missing,
            retained,
        ))?));
    }
    Ok(())
}
#[pyfunction]
fn discovery_accepts(
    api: &Obj<'_>,
    rejection: &Obj<'_>,
    call: &Obj<'_>,
    history: &Obj<'_>,
) -> PyResult<bool> {
    let action = api.get_item("_USE_ACTION")?;
    let tool = rejection.getattr("tool_id")?;
    let same = |c: &Obj<'_>| -> PyResult<bool> {
        Ok(c.getattr("name")?.eq(&action)?
            && c.getattr("arguments")?.call_method1("get", ("tool_id",))?.eq(&tool)?)
    };
    if !same(call)? {
        return Ok(false);
    }
    let parse = api.get_item("_arguments")?;
    let corrected = parse.call1((call,))?.get_item(1)?;
    let expected = rejection.getattr("_expected")?;
    if corrected.len()? != expected.len()? {
        return Ok(false);
    }
    for key in expected.try_iter()? {
        if !corrected.contains(key?)? {
            return Ok(false);
        }
    }
    let keep = PyDict::new(api.py());
    for key in rejection.getattr("_retained")?.try_iter()? {
        let key = key?;
        keep.set_item(&key, corrected.get_item(&key)?)?;
    }
    if !rejection.getattr("_retained_sha256")?.eq(api.get_item("canonical_sha256")?.call1((keep,))?)? {
        return Ok(false);
    }
    for item in history.try_iter()? {
        let previous = item?.getattr("call")?;
        if same(&previous)? && parse.call1((previous,))?.get_item(1)?.eq(&corrected)? {
            return Ok(false);
        }
    }
    Ok(true)
}
#[pyfunction]
fn discovery_plan<'p>(
    api: &Obj<'p>,
    planner: &Obj<'p>,
    turn: &Obj<'p>,
    call: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let parsed = api.get_item("_arguments")?.call1((call,))?;
    let tool = parsed.get_item(0)?;
    let args = parsed.get_item(1)?;
    let binding = planner.getattr("_registry")?.call_method1("resolve_for_turn", (turn, &tool))?;
    if !binding.getattr("tool_id")?.eq(tool)? {
        return Err(denied(api, "connector registry returned another tool")?);
    }
    if !api.get_item("background_execution_namespace")?.call1((turn,))?.is_none() {
        discovery_fields(api, &binding, &args)?;
    }
    let descriptor = binding.getattr("spec")?.getattr("descriptor")?;
    if managed(&planner.getattr("_adapter")?, &binding)? {
        validate(api, &args, &descriptor.getattr("input_schema")?, "arguments", false)?;
    }
    let projected = api.get_item("ConversationActionCall")?.call1((
        call.getattr("call_id")?,
        descriptor.getattr("name")?,
        args,
    ))?;
    Ok((binding, projected))
}
#[pyfunction]
fn discovery_route<'p>(
    api: &Obj<'p>,
    adapter: &Obj<'p>,
    command: &Obj<'p>,
    phase: &str,
) -> PyResult<(Obj<'p>, bool, bool)> {
    let digest = command.getattr("tool_configuration_sha256")?;
    if digest.is_none() {
        return Err(err("connector durable configuration binding is missing"));
    }
    let kw = PyDict::new(api.py());
    kw.set_item("phase", phase)?;
    let binding =
        adapter.getattr("_registry")?.call_method("resolve_configuration", (&digest,), Some(&kw))?;
    let spec = binding.getattr("spec")?;
    if !spec.getattr("configuration_sha256")?.eq(digest)?
        || !spec.getattr("execute_tool_name")?.eq(command.getattr("tool_name")?)?
    {
        return Err(err("connector durable configuration binding differs"));
    }
    let kind = spec.getattr("operation_kind")?;
    let observe = phase == "observe";
    if observe && kind.eq("invoke")? {
        return Ok((binding, true, false));
    }
    if !managed(adapter, &binding)? {
        return Ok((binding, false, false));
    }
    mcp_request(command, &spec)?;
    let args = if observe {
        let value = command.getattr("observation_arguments")?;
        if value.is_truthy()? {
            value
        } else {
            PyDict::new(api.py()).into_any()
        }
    } else {
        command.getattr("arguments")?
    };
    let projection =
        spec.getattr(if observe { "observe_argument_bindings" } else { "execute_argument_bindings" })?;
    let schema = spec.getattr("descriptor")?.getattr("input_schema")?;
    let projected = schema.cast::<PyDict>()?.copy()?;
    let fields = PyDict::new(api.py());
    let required = PyList::empty(api.py());
    for item in projection.try_iter()? {
        let item = item?;
        let source = item.getattr("argument_name")?;
        let target = item.getattr("provider_name")?;
        fields.set_item(&target, schema.get_item("properties")?.get_item(&source)?)?;
        if schema.get_item("required")?.contains(source)? {
            required.append(target)?;
        }
    }
    projected.set_item("properties", fields)?;
    projected.set_item("required", required)?;
    validate(api, &args, projected.as_any(), "arguments", false)?;
    let mut launch = true;
    if kind.eq("read")? || kind.eq("invoke")? {
        launch = api
            .py()
            .import("eva.adapters.postgres.connector_results")?
            .call_method1("recovered_result", (command, kind))?
            .is_none();
    }
    Ok((binding, false, launch))
}

#[pyfunction]
fn connector_owner<'p>(api: &Obj<'p>, host: &Obj<'p>, turn: &Obj<'p>) -> PyResult<Obj<'p>> {
    if api.get_item("guest_turn")?.call1((turn,))?.is_truthy()? {
        return Err(denied(api, "connector mandate is unavailable for guests")?);
    }
    let resolve = host.getattr("_private_owner_resolver")?;
    let principal =
        if resolve.is_none() { turn.getattr("principal_id")? } else { resolve.call1((turn,))? };
    let owner = host.getattr("owner_principal_id")?;
    let audience = turn.getattr("audience")?;
    if !principal.eq(&owner)?
        || !audience.getattr("kind")?.eq("private_person")?
        || !audience.getattr("principal_id")?.eq(turn.getattr("principal_id")?)?
        || !api
            .get_item("external_timeline_scope")?
            .call1((
                turn.getattr("tenant_id")?,
                turn.getattr("installation_id")?,
                "connector scope is required",
            ))?
            .eq(host.getattr("scope")?)?
    {
        return Err(denied(api, "connector mandate belongs to another owner or installation")?);
    }
    Ok(owner)
}
#[pyfunction]
fn connector_current(api: &Obj<'_>, host: &Obj<'_>, phase: &str, kind: &str) -> PyResult<()> {
    if !matches!(phase, "execute" | "observe") || !matches!(kind, "read" | "effect" | "invoke") {
        return Err(denied(api, "connector mandate operation is invalid")?);
    }
    let state = host.call_method0("_state")?;
    // A stopped grant still permits readback of a past effect and local
    // receipt recovery. Neither operation grants another external effect.
    if phase == "observe" && kind != "read" {
        return Ok(());
    }
    let current = host.call_method0("_read")?;
    let identity = host.call_method1("_identity", (&current,))?;
    if !api.get_item("canonical_sha256")?.call1((identity,))?.eq(host.getattr("configuration_sha256")?)?
        || !current.get_item("enabled")?.is_truthy()?
        || !state.getattr("phase")?.eq("active")?
    {
        return Err(denied(api, "connector owner mandate is stopped or changed")?);
    }
    Ok(())
}
#[pyfunction]
fn connector_catalog<'p>(
    api: &Obj<'p>,
    endpoint: &str,
    rows: &Obj<'p>,
    provenance: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = api.py();
    if !provenance.is_instance_of::<PyDict>()
        || !provenance.call_method1("get", ("documentation_url",))?.is_instance_of::<PyString>()
        || !rows.is_instance_of::<PyList>()
        || !(1..=128).contains(&rows.len()?)
    {
        return Err(denied(api, "connector documentation or discovered catalog is missing")?);
    }
    let contract = PyDict::new(py);
    contract.set_item("contract", "EvaMcpGatewayProvider/v4")?;
    let catalog = contract.copy()?;
    let tools = PyList::empty(py);
    catalog.set_item("tools", &tools)?;
    let hash = py.import("hashlib")?.getattr("sha256")?;
    let clone_schema = py.import("copy")?.getattr("deepcopy")?;
    let unsupported = || denied(api, "connector input schema is unsupported");
    for row in rows.try_iter()? {
        let row = row?;
        let binding = api.get_item("mcp_gateway_catalog_binding")?.call((&row,), Some(&contract))?;
        let raw = binding.get_item("input_schema")?;
        if !raw.call_method1("get", ("type",))?.eq("object")? {
            return Err(unsupported()?);
        }
        // Keep the installed projection independent of mutable provider rows.
        let schema = clone_schema.call1((raw,))?;
        let properties = schema.call_method1("setdefault", ("properties", PyDict::new(py)))?;
        if !properties.is_instance_of::<PyDict>() {
            return Err(unsupported()?);
        }
        schema.call_method1("setdefault", ("required", PyList::empty(py)))?;
        schema.set_item("additionalProperties", false)?;
        let name = binding.get_item("name")?;
        let digest = api.get_item("canonical_sha256")?.call1((binding,))?;
        let description = row.call_method1("get", ("description",))?;
        let mut description =
            if description.is_truthy()? { description.str()?.to_string() } else { name.str()?.to_string() };
        if description.len() > 3500 {
            let mut end = 3500;
            while !description.is_char_boundary(end) {
                end -= 1;
            }
            description.truncate(end);
        }
        let args = PyList::empty(py);
        for key in properties.try_iter()? {
            let key = key?;
            let pair = PyDict::new(py);
            pair.set_item("argument_name", &key)?;
            pair.set_item("provider_name", key)?;
            args.append(pair)?;
        }
        let id = format!("{endpoint}\0{}", name.extract::<&str>()?);
        let suffix = hash
            .call1((pyo3::types::PyBytes::new(py, id.as_bytes()),))?
            .call_method0("hexdigest")?
            .extract::<String>()?;
        let tool = PyDict::new(py);
        tool.set_item("eva_name", format!("connector_{}", &suffix[..32]))?;
        tool.set_item("description", description)?;
        tool.set_item("completion_guidance", api.get_item("_POLICY")?)?;
        tool.set_item("input_schema", schema)?;
        for phase in ["execute", "observe"] {
            tool.set_item(format!("{phase}_tool_name"), &name)?;
            tool.set_item(format!("{phase}_catalog_name"), &name)?;
            tool.set_item(format!("{phase}_catalog_sha256"), &digest)?;
            tool.set_item(format!("{phase}_argument_bindings"), &args)?;
        }
        tool.set_item("proof_bindings", PyList::empty(py))?;
        tool.set_item("operation_kind", "invoke")?;
        tools.append(tool)?;
    }
    api.get_item("parse_mcp_gateway_catalog")?
        .call1((api.get_item("json")?.call_method1("dumps", (&catalog,))?,))?;
    Ok(catalog)
}

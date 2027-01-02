//! A search hit supplies an ID only. Both designation and reuse require a
//! verified save, the exact current bytes, and authority before and after I/O.
use super::*;

const API: &str = "eva.application.procedure_references";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(procedure_save_arguments, m)?)?;
    m.add_function(wrap_pyfunction!(procedure_saved_artifact, m)?)?;
    m.add_function(wrap_pyfunction!(procedure_designate, m)?)?;
    m.add_function(wrap_pyfunction!(procedure_resolve, m)?)?;
    m.add_function(wrap_pyfunction!(procedure_thread_id, m)?)
}

fn nonempty(v: &Obj<'_>) -> PyResult<bool> {
    Ok(v.is_instance_of::<PyString>() && v.is_truthy()?)
}

#[pyfunction]
pub(super) fn procedure_thread_id(identity: &Obj<'_>) -> PyResult<String> {
    let py = identity.py();
    let invalid = "procedure action identity differs";
    check(py, identity.is_instance_of::<PyDict>(), invalid)?;
    let step = get(identity, "step_index")?;
    let bound = identity.contains("execution_namespace")?;
    check(
        py,
        identity.len()? == 4 + usize::from(bound) && step.is_exact_instance_of::<PyInt>() && step.ge(0)?,
        invalid,
    )?;
    for key in ["principal_id", "conversation_id", "message_id"] {
        check(py, nonempty(&get(identity, key)?)?, invalid)?;
    }
    if bound {
        let ns = identity.get_item("execution_namespace")?;
        check(
            py,
            ns.extract::<&str>()
                .ok()
                .and_then(|v| v.strip_prefix("background-work:"))
                .is_some_and(crate::valid_sha256),
            "procedure execution namespace differs",
        )?;
    }
    Ok(format!("procedure-action:{}", digest(identity)?.extract::<&str>()?))
}

#[pyfunction]
fn procedure_save_arguments<'p>(a: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = a.py();
    let args = a.call_method1("get", ("action_arguments", PyDict::new(py)))?;
    check(py, args.is_instance_of::<PyDict>(), "invalid connector save arguments")?;
    if !get(a, "action_name")?.eq("use_connector_tool")? {
        return Ok(args);
    }
    let raw = get(&args, "arguments_json")?;
    let parsed = py.import("json")?.call_method1("loads", (raw,));
    let decoded = match parsed {
        Err(err) if err.is_instance_of::<PyValueError>(py) || err.is_instance_of::<PyTypeError>(py) => {
            let kind = py.import(API)?.getattr("ProcedureReferenceRejected")?;
            let failure = PyErr::from_value(kind.call1(("invalid connector save arguments",))?);
            failure.set_cause(py, Some(err));
            return Err(failure);
        }
        other => other?,
    };
    let tool = get(&args, "tool_id")?;
    let output = get(a, "receipt_output")?;
    check(
        py,
        decoded.is_instance_of::<PyDict>()
            && decoded.eq(get(a, "request_arguments")?)?
            && tool.is_instance_of::<PyString>()
            && output.is_instance_of::<PyDict>()
            && tool.eq(get(&output, "tool_id")?)?,
        "connector save binding differs",
    )?;
    Ok(decoded)
}

fn sha<'p>(bytes: &Obj<'p>) -> PyResult<Obj<'p>> {
    bytes.py().import("hashlib")?.call_method1("sha256", (bytes,))?.call_method0("hexdigest")
}

type Artifact<'p> = (Obj<'p>, Obj<'p>, Obj<'p>, Obj<'p>, Obj<'p>, Obj<'p>);

#[pyfunction]
fn procedure_saved_artifact<'p>(scope: &Obj<'p>, call: &Obj<'p>, source: &Obj<'p>) -> PyResult<Artifact<'p>> {
    let py = scope.py();
    let a = source.getattr("admission")?;
    let proof = source.getattr("proof")?;
    let invalid = "not a bound verified save";
    check(
        py,
        source.getattr("scope")?.eq(scope)?
            && source.getattr("terminal_event_type")?.eq("STATE_VERIFIED")?
            && a.is_instance_of::<PyDict>()
            && proof.is_instance_of::<PyDict>()
            && get(&a, "principal_id")?.eq(scope.getattr("principal_id")?)?
            && get(&a, "action_call_id")?.eq(call)?,
        invalid,
    )?;
    let args = procedure_save_arguments(&a)?;
    let content = get(&args, "content")?;
    let path = get(&args, "path")?;
    let output = get(&a, "receipt_output")?;
    check(py, output.is_instance_of::<PyDict>(), invalid)?;
    let kind = get(&output, "operation_kind")?;
    let evidence = get(&proof, "evidence")?;
    let observed = get(&proof, "observed")?;
    check(
        py,
        get(&output, "transport")?.eq("mcp_gateway")?
            // Legacy gateway receipts omit the effect kind entirely.
            && (!output.contains("operation_kind")? || matches!(kind.extract::<&str>(), Ok("effect" | "write")))
            && !flag(&get(&output, "external_state_verified")?, false)
            && evidence.is_instance_of::<PyDict>()
            && get(&evidence, "source")?.eq("mcp_gateway_readback")?
            && observed.is_instance_of::<PyDict>()
            && observed.eq(get(&proof, "expected")?)?
            && content.is_instance_of::<PyString>()
            && get(&observed, "content")?.eq(&content)?
            && nonempty(&path)?,
        invalid,
    )?;
    let config = get(&a, "request_tool_configuration_sha256")?;
    let request = get(&a, "request_arguments")?;
    let read = get(&a, "request_observation_arguments")?;
    check(
        py,
        config.extract::<&str>().is_ok_and(crate::valid_sha256)
            && get(&output, "tool_configuration_sha256")?.eq(&config)?
            && get(&a, "request_expected_proof")?.eq(&observed)?
            && read.is_instance_of::<PyDict>()
            && get(&read, "path")?.eq(&path)?
            && request.is_instance_of::<PyDict>()
            && get(&request, "path")?.eq(&path)?
            && get(&request, "content")?.eq(&content)?,
        "save proof binding differs",
    )?;
    let message = get(&a, "source_message_id")?;
    let conversation = get(&a, "conversation_id")?;
    check(py, nonempty(&message)? && nonempty(&conversation)?, "source identity missing")?;
    let receipt = digest(row!(py,"admission"=>a,"proof"=>proof).as_any())?;
    Ok((args, config, message, conversation, sha(&content.call_method0("encode")?)?, receipt))
}

fn document_id(scope: &Obj<'_>, receipt: &Obj<'_>) -> PyResult<String> {
    let key = row!(scope.py(),"scope"=>asdict(scope)?,"receipt"=>receipt);
    Ok(format!("procedure-reference:{}", digest(&key)?.extract::<&str>()?))
}

fn current<'p>(
    host: &Obj<'p>,
    scope: &Obj<'p>,
    reference: &Obj<'p>,
    conversation: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = host.py();
    let message = reference.getattr("source_message_id")?;
    let path = reference.getattr("path")?;
    let call = reference.getattr("source_call_id")?;
    let allowed = || -> PyResult<bool> {
        Ok(host.call_method1("source_active", (scope, &message))?.is_truthy()?
            && host.call_method1("permits", (scope, &path))?.is_truthy()?)
    };
    let instant = py.import(API)?.getattr("_instant")?;
    check(
        py,
        instant.call1((now,))?.lt(instant.call1((reference.getattr("retention_until")?,))?)? && allowed()?,
        "source expired, revoked or not permitted",
    )?;
    let source = host.call_method1("load_save", (scope, &call))?;
    let (args, config, saved_message, saved_chat, hash, receipt) =
        procedure_saved_artifact(scope, &call, &source)?;
    check(
        py,
        saved_message.eq(&message)?
            && saved_chat.eq(conversation)?
            && args.get_item("path")?.eq(&path)?
            && config.eq(reference.getattr("tool_configuration_sha256")?)?
            && hash.eq(reference.getattr("content_sha256")?)?
            && receipt.eq(reference.getattr("receipt_sha256")?)?,
        "durable save source changed",
    )?;
    let bytes = host.call_method1("read_current", (scope, &path))?;
    check(py, bytes.is_instance_of::<PyBytes>() && sha(&bytes)?.eq(hash)?, "artifact changed")?;
    check(py, allowed()?, "source revoked during read")?;
    Ok(bytes)
}

#[pyfunction]
fn procedure_designate<'p>(
    host: &Obj<'p>,
    scope: &Obj<'p>,
    call: &Obj<'p>,
    when: &Obj<'p>,
    now: &Obj<'p>,
    until: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let py = host.py();
    let api = py.import(API)?;
    check(
        py,
        when.is_instance_of::<PyString>() && when.len()? <= 1000 && when.call_method0("strip")?.is_truthy()?,
        "invalid applicability description",
    )?;
    let instant = api.getattr("_instant")?;
    check(py, instant.call1((until,))?.gt(instant.call1((now,))?)?, "expired reference")?;
    let source = host.call_method1("load_save", (scope, call))?;
    let (args, config, message, chat, hash, receipt) = procedure_saved_artifact(scope, call, &source)?;
    let id = document_id(scope, &receipt)?;
    let reference = api.call_method1(
        "ProcedureReference",
        (id, when.call_method0("strip")?, args.get_item("path")?, hash, call, message, config, receipt, until),
    )?;
    current(host, scope, &reference, &chat, now)?;
    Ok((reference, chat))
}

#[pyfunction]
fn procedure_resolve<'p>(
    service: &Obj<'p>,
    scope: &Obj<'p>,
    ids: &Obj<'p>,
    now: &Obj<'p>,
    audience: &Obj<'p>,
) -> PyResult<Bound<'p, PyTuple>> {
    let py = scope.py();
    check(
        py,
        ids.len()? <= 8 && py.get_type::<pyo3::types::PySet>().call1((ids,))?.len()? == ids.len()?,
        "candidate bound exceeded",
    )?;
    let host = service.getattr("_host")?;
    let lookup = service.getattr("_sources")?.getattr("resolve_source")?;
    let kwargs = attrs(scope, &["principal_id", "project_id"])?;
    let api = py.import(API)?;
    let mut remaining = api.getattr("MAX_RESOLVED_CONTENT_BYTES")?.extract::<usize>()?;
    let mut results = Vec::new();
    let mut selected = Vec::new();
    for id in ids.try_iter()? {
        let id = id?;
        let doc = lookup.call((&id,), Some(&kwargs))?;
        if doc.is_none() {
            continue;
        }
        for field in ["tenant_id", "installation_id", "principal_id", "project_id"] {
            check(py, doc.getattr(field)?.eq(scope.getattr(field)?)?, "source scope differs")?;
        }
        check(
            py,
            doc.getattr("audience")?.eq(audience)?
                && doc.getattr("trust")?.eq("model_inference_unconfirmed")?,
            "source scope differs",
        )?;
        let reference = service.call_method1("_decode", (doc.getattr("content")?,))?;
        let receipt = reference.getattr("receipt_sha256")?;
        check(
            py,
            id.eq(doc.getattr("document_id")?)?
                && id.eq(reference.getattr("document_id")?)?
                && receipt.extract::<&str>().is_ok_and(crate::valid_sha256)
                && id.eq(document_id(scope, &receipt)?)?
                && doc.getattr("retention_until")?.eq(reference.getattr("retention_until")?)?
                && doc.getattr("source_ref")?.eq(reference.getattr("source_message_id")?)?
                && doc.getattr("evidence_ref")?.eq(format!("verified-save:{}", receipt.extract::<&str>()?))?,
            "invalid source reference",
        )?;
        let bytes = current(&host, scope, &reference, &doc.getattr("conversation_id")?, now)?;
        let (projected, package, envelope): (Obj, Obj, Obj) =
            service.call_method1("_project", (&reference, bytes))?.extract()?;
        let raw = projected.cast::<PyBytes>()?.as_bytes();
        check(py, raw.len() <= remaining, "resolved content bound exceeded")?;
        remaining -= raw.len();
        let Ok(text) = std::str::from_utf8(raw) else {
            return Err(PyErr::from_value(
                api.call_method1("ProcedureReferenceRejected", ("procedure is not UTF-8 text",))?,
            ));
        };
        results.push(api.call_method1("ResolvedProcedure", (reference, text, package, envelope))?);
        selected.push((id, doc));
    }
    // A reference can be erased independently of its source conversation,
    // including while a later candidate is being read back.
    for (id, original) in selected {
        let fresh = lookup.call((id,), Some(&kwargs))?;
        check(py, !fresh.is_none() && fresh.eq(original)?, "procedure reference changed during read")?;
    }
    PyTuple::new(py, results)
}

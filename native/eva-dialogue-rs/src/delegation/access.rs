//! Household reads and recovery share a stored origin. A new request must
//! additionally present an open session on a currently admitted device.
use super::runner::default_attr;
use super::*;

const STORE: &str = "eva.adapters.postgres.delegated_work";
fn absent<T>(py: Python<'_>, msg: &str) -> PyResult<T> {
    failure(py, STORE, "DelegatedWorkNotFound", msg)
}
fn denied<T>(py: Python<'_>, msg: &str) -> PyResult<T> {
    failure(py, STORE, "DelegatedWorkConflict", msg)
}
fn household(spec: &Obj<'_>) -> PyResult<bool> {
    spec.is_instance(&spec.py().import(STORE)?.getattr("_HOUSEHOLD_WORK_TYPES")?)
}
fn expired(store: &Obj<'_>, work: &Obj<'_>) -> PyResult<bool> {
    store.call_method0("_household_clock")?.ge(work.getattr("retention_until")?)
}
fn validate(store: &Obj<'_>, spec: &Obj<'_>, conn: &Obj<'_>) -> PyResult<()> {
    store.call_method("_authorize_household", (spec, conn), Some(&dict!(store.py(),"read_only"=>true)))?;
    Ok(())
}
fn verify<'p>(store: &Obj<'p>, conn: &Obj<'p>, origin: &Obj<'p>, open: bool) -> PyResult<Obj<'p>> {
    let py = store.py();
    py.import("eva.adapters.postgres.household_work_sessions")?.call_method(
        "verify_origin",
        (conn, store.getattr("scope")?, origin),
        Some(&dict!(py,"require_open"=>open,"now"=>store.call_method0("_household_clock")?)),
    )
}
#[pyfunction]
fn delegation_request<'p>(
    store: &Obj<'p>,
    work: &Obj<'p>,
    conn: &Obj<'p>,
    origin: &Obj<'p>,
    request: &Obj<'p>,
    read_only: bool,
) -> PyResult<()> {
    let py = store.py();
    let spec = work.getattr("spec")?;
    if !household(&spec)? || origin.is_none() || spec.getattr("origin")?.ne(origin)? || expired(store, work)?
    {
        return absent(py, "retained household work is absent");
    }
    let original = spec.getattr("origin")?;
    validate(store, &spec, conn)?;
    verify(store, conn, &original, false)?;
    verify(store, conn, request, true)?;
    let owner = default_attr(&store.getattr("_household_authorizer")?, "__self__")?;
    let permits = default_attr(&owner, "permits_retained_read")?;
    let retained = permits.is_callable()
        && permits.call1((&spec,))?.is_truthy()?
        && request.getattr("research_policy_sha256")?.eq(owner.getattr("sha256")?)?;
    let validate_device = default_attr(&owner, "validate_device")?;
    if !validate_device.is_callable() {
        return absent(py, "household device authority is unavailable");
    }
    for device in [&original, request] {
        let id = device.getattr("device_id")?;
        validate_device.call1((device.getattr("satellite_id")?, &id))?;
        if device.getattr("actor_id")?.ne(format!("household-device:{}", id.extract::<String>()?))? {
            return absent(py, "household actor differs from its admitted device");
        }
    }
    for key in [
        "tenant_id",
        "installation_id",
        "household_id",
        "consent_operation_id",
        "household_policy_sha256",
        "research_policy_sha256",
    ] {
        if key == "research_policy_sha256" && !read_only && retained {
            continue;
        }
        if original.getattr(key)?.ne(request.getattr(key)?)? {
            return absent(py, "retained household request differs from its device authority");
        }
    }
    Ok(())
}

#[pyfunction]
fn delegation_continuation(
    store: &Obj<'_>,
    work: &Obj<'_>,
    conn: &Obj<'_>,
    origin: &Obj<'_>,
    execution: &Obj<'_>,
) -> PyResult<()> {
    let py = store.py();
    let spec = work.getattr("spec")?;
    if !spec.is_instance(&py.import(CONTRACT)?.getattr("DelegatedHouseholdDigitalWorkSpec")?)?
        || origin.is_none()
        || spec.getattr("origin")?.ne(origin)?
        || spec.getattr("execution_id")?.ne(execution)?
        || expired(store, work)?
    {
        return denied(py, "household continuation differs from its admitted execution");
    }
    validate(store, &spec, conn)
}
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn delegation_access<'p>(
    store: &Obj<'p>,
    work: &Obj<'p>,
    conn: &Obj<'p>,
    origin: &Obj<'p>,
    execution: &Obj<'p>,
    request: &Obj<'p>,
    binding: &Obj<'p>,
    explicit: bool,
) -> PyResult<()> {
    let py = store.py();
    if [execution, request, binding].iter().filter(|v| !v.is_none()).count() > 1 {
        return denied(py, "household access paths cannot be combined");
    }
    if !request.is_none() {
        return delegation_request(store, work, conn, origin, request, false);
    }
    if !execution.is_none() {
        return delegation_continuation(store, work, conn, origin, execution);
    }
    let spec = work.getattr("spec")?;
    if binding.is_none() {
        store.call_method1("_read_scope", (&spec, conn, origin))?;
        return Ok(());
    }
    if !household(&spec)?
        || origin.is_none()
        || binding.ne(spec.getattr("origin")?.call_method0("destination")?)?
        || origin.call_method0("destination")?.ne(binding)?
        || expired(store, work)?
        || py
            .import("eva.application.work_failure_notice")?
            .call_method1("delivery_outcome", (work,))?
            .is_none()
    {
        return absent(py, "retained household outcome is absent");
    }
    validate(store, &spec, conn)?;
    let original = verify(store, conn, &spec.getattr("origin")?, false)?;
    if explicit {
        let destination = py.import("eva.adapters.postgres.household_work_destination")?;
        let scope = store.getattr("scope")?;
        let owner = store.getattr("_household_authorizer")?.getattr("__self__")?;
        let data = destination.call_method1("read_destination", (conn, &scope, spec.getattr("work_id")?))?;
        destination.call_method1("validate_destination", (conn, scope, owner, spec, data))?;
    } else if get(&original, "native_conversation_key")?.is_none() {
        return absent(py, "retained household outcome requires its native destination");
    }
    Ok(())
}

#[pyfunction]
fn delegation_failure<'p>(work: &Obj<'p>, row: &Obj<'p>) -> PyResult<Obj<'p>> {
    if row.is_none() {
        return Ok(row.clone());
    }
    let py = work.py();
    let spec = work.getattr("spec")?;
    let data = row.get_item("payload")?.call_method1("get", ("data", PyDict::new(py)))?;
    let report = get(&data, "report")?;
    if !spec.is_instance(&py.import(CONTRACT)?.getattr("DelegatedDigitalWorkSpec")?)?
        || row.get_item("occurred_at")?.ne(work.getattr("completed_at")?)?
        || row.get_item("event_type")?.ne("WORK_FAILURE_REPORT_SAVED")?
        || !integrity(row)?
        || get(&data, "work_id")?.ne(spec.getattr("work_id")?)?
        || get(&data, "call_id")?.ne(work.getattr("call_id")?)?
        || get(&data, "spec_sha256")?.ne(spec.getattr("sha256")?)?
        || get(&data, "error_code")?.ne(work.getattr("error_code")?)?
        || !nonempty(&report)?
        || report.cast::<PyString>()?.to_str()?.len() > 65536
        || get(&data, "report_sha256")?.ne(digest(&report)?)?
    {
        return failure(py, STORE, "DelegatedWorkStoreError", "stored failure report binding differs");
    }
    Ok(report)
}
register!(delegation_request, delegation_access, delegation_continuation, delegation_failure);

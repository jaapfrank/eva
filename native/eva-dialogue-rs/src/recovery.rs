//! Decide on a single skill follow-up. Reuse the journal decoder and the
//! host's canonical identities, checks and public-source bindings.
use super::Obj;
use pyo3::prelude::*;
use pyo3::types::PyList;

const API: &str = "eva.application.skill_evidence";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(invalid_build_checks, m)?)?;
    m.add_function(wrap_pyfunction!(skill_followup_allowed, m)?)
}

fn get<'p>(args: &Obj<'p>, field: &str) -> PyResult<Obj<'p>> {
    args.call_method1("get", (field,))
}

#[pyfunction]
fn invalid_build_checks(py: Python<'_>, call: &Obj<'_>) -> PyResult<bool> {
    let api = py.import(API)?;
    let request = api.call_method1("_request", (call,))?;
    invalid_checks(&api, &request)
}

pub(crate) fn invalid_checks(api: &Bound<'_, PyModule>, request: &Obj<'_>) -> PyResult<bool> {
    if request.is_none() || !request.get_item(0)?.eq(api.getattr("_BUILD")?)? {
        return Ok(false);
    }
    let args = request.get_item(1)?;
    Ok(get(&args, "action")?.eq("create_or_update")?
        && !api
            .call_method1("_checks", (request.get_item(0)?, args))?
            .is_truthy()?)
}

#[pyfunction]
pub(crate) fn skill_followup_allowed<'p>(
    py: Python<'p>,
    receipts: &Obj<'p>,
    call: &Obj<'p>,
    recovering: bool,
) -> PyResult<bool> {
    followup(py, receipts, call, recovering, None)
}

pub(crate) fn followup<'p>(
    py: Python<'p>,
    receipts: &Obj<'p>,
    call: &Obj<'p>,
    recovering: bool,
    decoded: Option<Obj<'p>>,
) -> PyResult<bool> {
    let api = py.import(API)?;
    let attempts = PyList::empty(py);
    let state = api.call_method1("_pending", (receipts, &attempts))?;
    let pending = state.get_item(0)?;
    let sources = state.get_item(1)?;
    for item in pending.call_method0("values")?.try_iter()? {
        if !item?.getattr("gap")?.getattr("retry_safe")?.is_truthy()? {
            return Ok(false);
        }
    }

    let request = match decoded {
        Some(request) => request,
        None => api.call_method1("_request", (call,))?,
    };
    if !request.is_none() && !sources.call_method1("permits", (&request,))?.is_truthy()? {
        return Ok(false);
    }
    let tool = call.getattr("name")?;
    let save = tool.eq("save_work_progress")?;
    let discovery = save || tool.eq("discover_tools")? || tool.eq("discover_connector_tools")?;
    let vault = !request.is_none() && request.get_item(0)?.eq(api.getattr("_VAULT")?)?;
    if !sources.call_method0("gap")?.is_none() {
        return Ok(discovery || vault);
    }
    if !pending.is_truthy()? {
        return Ok(!recovering || save);
    }
    if vault {
        return Ok(!recovering);
    }
    if request.is_none() {
        let args = call.getattr("arguments")?;
        return Ok(!recovering
            || discovery
            || (tool.eq("manage_connected_services")?
                && args.len()? == 1
                && get(&args, "action")?.eq("status")?));
    }

    let name = request.get_item(0)?;
    let args = request.get_item(1)?;
    let connector = request.get_item(2)?;
    let action = get(&args, "action")?;
    let repair = name.eq(api.getattr("_REPAIR")?)?;
    if !repair && (action.eq("list")? || action.eq("inspect")?) {
        return Ok(true);
    }
    let id = api.call_method1("_identity", (&args, &name))?;
    let previous = pending.call_method1("get", ((&connector, &id),))?;
    let evolve = repair && get(&args, "actie")?.eq(api.getattr("_EVOLVE")?)?;
    let build = action.eq("create_or_update")?;
    // Check the whole retained test suite even when a proposed identity changed.
    if evolve || build {
        let checks = api.call_method1("_checks", (&name, &args))?;
        if !checks.is_truthy()?
            || (!previous.is_none() && !previous.getattr("required_checks")?.le(checks)?)
        {
            return Ok(false);
        }
    }
    if previous.is_none() {
        return Ok(!recovering);
    }

    let (source, field) = if repair {
        if !evolve {
            return Ok(false);
        }
        ("nieuwe_code_of_json", "test_cases_of_pytest")
    } else {
        let inputs = api.call_method1("_inputs", (&args,))?.get_item(0)?;
        let prior = previous.getattr("inputs")?;
        if get(&args, "service_id")?.is_truthy()?
            || !inputs.is_truthy()?
            || (prior.is_truthy()? && prior.ne(inputs)?)
        {
            return Ok(false);
        }
        if action.eq("run")? {
            return previous
                .getattr("gap")?
                .getattr("reason")?
                .eq("run_required");
        }
        if !build
            || !api
                .call_method1("_pure_code", (get(&args, "python_code")?,))?
                .is_truthy()?
        {
            return Ok(false);
        }
        ("python_code", "params_json")
    };

    // No second connector decode. Fingerprint the candidate once per decision.
    let fingerprint = |row: &Obj<'p>| {
        api.call_method1(
            "_fingerprint",
            (api.call_method1("_json", (get(row, field)?,))?,),
        )
    };
    let code = get(&args, source)?;
    let digest = fingerprint(&args)?;
    for entry in attempts.iter() {
        if entry.get_item(0)?.ne(&name)? || entry.get_item(2)?.ne(&connector)? {
            continue;
        }
        let old = entry.get_item(1)?;
        if code.eq(get(&old, source)?)?
            && id.eq(api.call_method1("_identity", (&old, &name))?)?
            && digest.eq(fingerprint(&old)?)?
        {
            return Ok(false);
        }
    }
    Ok(!repair
        || api
            .call_method1("_candidate_hashes", (code,))?
            .is_truthy()?)
}

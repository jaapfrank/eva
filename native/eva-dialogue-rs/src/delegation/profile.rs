//! An earlier release may permit reading its own result, never a larger grant.
use super::*;

fn grant_type(py: Python<'_>) -> PyResult<Obj<'_>> {
    py.import(CONTRACT)?.getattr("DelegatedDigitalWorkGrant")
}
#[pyfunction]
fn delegation_profile(p: &Obj<'_>) -> PyResult<()> {
    if !nonempty(&p.getattr("model_profile_id")?)?
        || !sha(&p.getattr("configuration_sha256")?)
        || !sha(&p.getattr("engine_release_sha256")?)
    {
        return invalid("digital profile requires explicit host model and engine releases");
    }
    let pins = p.getattr("execution_source_sha256")?;
    if !p.getattr("capability_ids")?.is_instance_of::<PyTuple>() || !pins.is_instance_of::<PyTuple>() {
        return invalid("digital profile collections must be immutable");
    }
    if pins.len()? == 0 {
        return invalid("digital profile must pin its execution implementation");
    }
    let mut names = HashSet::new();
    for pin in pins.try_iter()? {
        let pin = pin?;
        if pin.len()? != 2 {
            return invalid("digital execution source pin is invalid");
        }
        let name = pin.get_item(0)?.extract::<String>()?;
        if name.starts_with('/')
            || name.split('/').any(|s| s == "..")
            || name.contains('\\')
            || !name.ends_with(".py")
            || !sha(&pin.get_item(1)?)
        {
            return invalid("digital execution source pin is invalid");
        }
        names.insert(name);
    }
    if names.len() != pins.len()? {
        return invalid("digital execution source pins must be unique");
    }
    for k in ["input", "output"] {
        let response = p.getattr(format!("maximum_response_{k}_tokens"))?;
        if !response.is_none()
            && (!response.is_exact_instance_of::<PyInt>()
                || response.lt(1)?
                || p.getattr(format!("maximum_{k}_tokens"))?
                    .ne(response.mul(p.getattr("maximum_completed_model_responses")?)?)?)
        {
            return Err(PyValueError::new_err(format!(
                "digital {k} budget must bind response and attempt limits"
            )));
        }
    }
    let historical = p.getattr("historical_grants")?;
    let kind = grant_type(p.py())?;
    if !historical.is_instance_of::<PyTuple>() {
        return invalid("historical digital grants must be explicit immutable host grants");
    }
    for grant in historical.try_iter()? {
        if !grant?.is_instance(&kind)? {
            return invalid("historical digital grants must be explicit immutable host grants");
        }
    }
    delegation_grant(p)?;
    Ok(())
}
#[pyfunction]
fn delegation_grant<'p>(p: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = p.py();
    let caps = PyList::empty(py);
    let codex = py.import(CONTRACT)?.getattr("CODEX_SESSION")?;
    for value in p.getattr("capability_ids")?.try_iter()? {
        let v = value?;
        if v.ne(&codex)? {
            caps.append(v)?
        }
    }
    let limits = attrs(
        p,
        &[
            "maximum_model_runs",
            "maximum_completed_model_responses",
            "maximum_tool_calls",
            "maximum_input_tokens",
            "maximum_output_tokens",
            "maximum_cost_usd_micros",
            "timeout_seconds",
        ],
    )?;
    let args = dict!(py,"contract"=>"DelegatedDigitalWorkGrant/v4","schema_version"=>4,"context_refs"=>PyList::empty(py),
        "capability_ids"=>caps,"workspace_ref"=>py.None(),"child_network_access"=>false,
        "delegation_depth"=>1,"maximum_claims_before_call_start"=>2,
        "maximum_total_tokens"=>p.getattr("maximum_input_tokens")?.add(p.getattr("maximum_output_tokens")?)?);
    args.call_method1("update", (limits,))?;
    grant_type(py)?.call((), Some(&args))
}
#[pyfunction]
fn delegation_grants<'p>(p: &Obj<'p>) -> PyResult<Bound<'p, PyTuple>> {
    let py = p.py();
    let mut grant = p.call_method0("grant")?;
    let mut values = vec![grant.clone()];
    let historical = p.getattr("historical_grants")?;
    if historical.is_truthy()? {
        for v in historical.try_iter()? {
            values.push(v?)
        }
    } else {
        for (k, other) in [("input", "output"), ("output", "input")] {
            let limit = p.getattr(format!("maximum_response_{k}_tokens"))?;
            if !limit.is_none() {
                let update = dict!(py,format!("maximum_{k}_tokens")=>&limit,
                    "maximum_total_tokens"=>limit.add(grant.getattr(format!("maximum_{other}_tokens"))?)?);
                grant = grant.call_method("model_copy", (), Some(&dict!(py,"update"=>update)))?;
                values.push(grant.clone());
            }
        }
    }
    PyTuple::new(py, values)
}
#[pyfunction(signature=(p,grant,*,release=None))]
fn delegation_accepts(p: &Obj<'_>, grant: &Obj<'_>, release: Option<&Obj<'_>>) -> PyResult<bool> {
    let py = p.py();
    if !grant.is_instance(&grant_type(py)?)? {
        return Ok(false);
    }
    let requested = grant.call_method0("to_payload")?;
    let caps = requested.call_method1("pop", ("capability_ids",))?;
    let installed = p.getattr("capability_ids")?;
    let codex = py.import(CONTRACT)?.getattr("CODEX_SESSION")?;
    if !caps.is_instance_of::<PyList>() || (caps.contains(&codex)? && caps.len()? != 1) {
        return Ok(false);
    }
    for cap in caps.try_iter()? {
        if !installed.contains(cap?)? {
            return Ok(false);
        }
    }
    let candidates = p.call_method0("compatible_grants")?;
    for current in candidates.try_iter()? {
        let payload = current?.call_method0("to_payload")?;
        let names = payload.call_method1("pop", ("capability_ids",))?;
        if payload.ne(&requested)? {
            continue;
        }
        let Some(release) = release else { return Ok(true) };
        if names.ne(candidates.get_item(0)?.getattr("capability_ids")?)? {
            continue;
        }
        let mut variants = vec![names.extract::<Vec<String>>()?];
        for capability in [
            "save_private_draft",
            "research_current_options",
            "run_tool_program",
            "manage_own_runtime_repair",
        ] {
            if capability == "save_private_draft"
                && (!installed.contains(capability)? || caps.contains(capability)?)
            {
                continue;
            }
            for i in 0..variants.len() {
                if variants[i].iter().any(|v| v == capability) {
                    let mut subset = variants[i].clone();
                    subset.retain(|v| v != capability);
                    variants.push(subset);
                }
            }
        }
        let profile = py.import(PROFILE)?.getattr("DIGITAL_PROFILE_ID")?;
        for variant in variants {
            payload.set_item("capability_ids", variant)?;
            if release.eq(canonical(dict!(py,"profile"=>&profile,"grant"=>&payload).as_any())?)? {
                return Ok(true);
            }
        }
    }
    Ok(false)
}
#[pyfunction]
fn delegation_spec<'p>(
    p: &Obj<'p>,
    source: &Obj<'p>,
    ingress: &Obj<'p>,
    grant: &Obj<'p>,
    origin: &Obj<'p>,
    initiative: &Obj<'p>,
    identity: &Dict<'p>,
) -> PyResult<Obj<'p>> {
    let py = p.py();
    let module = py.import(CONTRACT)?;
    let profile = py.import(PROFILE)?;
    let mut selected = if grant.is_none() { p.call_method0("grant")? } else { grant.clone() };
    if !origin.is_none() && !initiative.is_none() {
        return invalid("digital work cannot combine initiative and household origins");
    }
    if grant.is_none()
        && (!origin.is_none() || selected.getattr("capability_ids")?.contains("save_private_draft")?)
    {
        let allowed = module.getattr("HOUSEHOLD_DIGITAL_CAPABILITIES")?;
        let payload = selected.call_method0("to_payload")?;
        let names = PyList::empty(py);
        for cap in selected.getattr("capability_ids")?.try_iter()? {
            let cap = cap?;
            if cap.ne("save_private_draft")? && (origin.is_none() || allowed.contains(&cap)?) {
                names.append(cap)?
            }
        }
        payload.set_item("capability_ids", names)?;
        selected = grant_type(py)?.call_method1("model_validate", (payload,))?;
    }
    if !p.call_method1("accepts_grant", (&selected,))?.is_truthy()? {
        return invalid("digital work grant is incompatible with the installed profile");
    }
    let args = identity.copy()?;
    let created = args.call_method1("pop", ("created_at",))?;
    let deadline = args.call_method1("pop", ("deadline",))?;
    let release = p.getattr("release")?;
    if !args.contains("execution_id")? {
        if get(&args, "generation")?.ne(1)? {
            return invalid("digital resume must retain the initial execution identity");
        }
        args.set_item("execution_id", args.as_any().get_item("work_id")?)?;
    }
    let (kind, contract, version, audience) = if !initiative.is_none() {
        args.set_item("origin", initiative)?;
        ("DelegatedInitiativeDigitalWorkSpec", "DelegatedInitiativeDigitalWork/v1", 1, "private")
    } else if !origin.is_none() {
        let value = py
            .import("eva.contracts.delegated_work")?
            .getattr("HouseholdWorkOrigin")?
            .call_method1("model_validate", (origin,))?;
        args.set_item("origin", value.call_method0("to_payload")?)?;
        let destination = value.call_method0("destination")?;
        let uuid = py.import("uuid")?;
        let label = format!("household-digital-work:{}", canonical(&destination)?);
        args.call_method1(
            "setdefault",
            ("episode_id", uuid.call_method1("uuid5", (uuid.getattr("NAMESPACE_URL")?, label))?.str()?),
        )?;
        let binding = dict!(py,"origin"=>destination,"work_id"=>args.as_any().get_item("work_id")?,"generation"=>args.as_any().get_item("generation")?);
        args.call_method1("setdefault", ("destination_sha256", canonical(&binding)?))?;
        ("DelegatedHouseholdDigitalWorkSpec", "DelegatedHouseholdDigitalWork/v1", 1, "household")
    } else {
        ("DelegatedDigitalWorkSpec", "DelegatedDigitalWork/v4", 4, "private")
    };
    for dt in [&created, &deadline] {
        if !aware(dt)? || dt.getattr("microsecond")?.is_truthy()? {
            return invalid("digital work timestamps require aware whole seconds");
        }
    }
    let host = dict!(py,"contract"=>contract,"schema_version"=>version,"audience"=>audience,
        "worker_name"=>"digital-worker","worker_profile_id"=>profile.getattr("DIGITAL_PROFILE_ID")?,
        "worker_profile_release_sha256"=>release.getattr("worker_profile_release_sha256")?,
        "model_profile_id"=>p.getattr("model_profile_id")?,"model_profile_release_sha256"=>p.getattr("configuration_sha256")?,
        "worker_program_sha256"=>release.getattr("worker_program_sha256")?,"engine_release_sha256"=>p.getattr("engine_release_sha256")?,
        "output_schema_sha256"=>profile.getattr("DIGITAL_OUTPUT_SHA256")?,"grant"=>selected.call_method0("to_payload")?,
        "source"=>source,"source_ingress_sha256"=>ingress,"created_at"=>stamp(&created)?,"deadline"=>stamp(&deadline)?);
    for (k, v) in args.iter() {
        if host.contains(&k)? {
            return Err(PyTypeError::new_err(format!("multiple values for keyword argument '{k}'")));
        }
        host.set_item(k, v)?;
    }
    module.getattr(kind)?.call((), Some(&host))
}
register!(delegation_profile, delegation_grant, delegation_grants, delegation_accepts, delegation_spec);

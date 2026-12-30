//! Admission and retained-read decisions use the same parent scope. A retained
//! grant never permits dispatch against a superseded executable.
use super::*;

const RESEARCH: &str = "eva.bootstrap.household_research_policy";
const SCOPE: &[&str] = &["tenant_id", "installation_id", "household_id", "consent_operation_id"];
const DENIED: &str = "household research authority changed or exceeds its parent";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        household_policy_current,
        household_research_spec,
        household_digital_spec,
        household_work_allowed,
        household_work_view,
        household_source
    );
    Ok(())
}

fn equal(a: &Obj<'_>, b: &Obj<'_>, fields: &[&str]) -> PyResult<bool> {
    for k in fields {
        if !a.getattr(*k)?.eq(b.getattr(*k)?)? {
            return Ok(false);
        }
    }
    Ok(true)
}
fn number(o: &Obj<'_>, k: &str) -> PyResult<i128> {
    o.getattr(k)?.extract()
}
fn digest(o: &Obj<'_>) -> PyResult<String> {
    o.py().import("eva.contracts.canonical_json")?.call_method1("canonical_sha256", (o,))?.extract()
}
fn model_hash(o: &Obj<'_>) -> PyResult<String> {
    let kw = PyDict::new(o.py());
    kw.set_item("mode", "json")?;
    digest(&o.call_method("model_dump", (), Some(&kw))?)
}

#[pyfunction]
fn household_policy_current(
    authority: &Obj<'_>,
    current: &Obj<'_>,
    budget: &Obj<'_>,
    voice_active: &Obj<'_>,
    now: &str,
    inactive: bool,
) -> PyResult<bool> {
    let api = current.py().import(RESEARCH)?;
    let policy = authority.getattr("policy")?;
    let voice = authority.getattr("voice")?.getattr("policy")?;
    let profile = authority.getattr("profile")?;
    if !voice.is_instance(&api.getattr("HouseholdVoicePolicy")?)?
        || !budget.is_instance(&api.getattr("RuntimeResourceBudget")?)?
        || !current.is_instance(&api.getattr("HouseholdResearchPolicy")?)?
        || !authority.getattr("sha256")?.eq(model_hash(current)?)?
        || !policy.getattr("household_policy_id")?.eq(voice.getattr("policy_id")?)?
        || !policy.getattr("household_policy_sha256")?.eq(model_hash(&voice)?)?
        || !equal(&policy, &voice, SCOPE)?
        || !equal(&policy, &voice, &["owner_principal_id", "principal_binding_id"])?
        || policy.getattr("effective_at")?.lt(voice.getattr("effective_at")?)?
        || policy.getattr("expires_at")?.gt(voice.getattr("expires_at")?)?
    {
        return Err(error(DENIED));
    }
    let devices = voice.getattr("devices")?;
    for (sat, dev) in policy.getattr("devices")?.cast::<PyDict>()?.iter() {
        if !devices.call_method1("get", (sat,))?.eq(dev)? {
            return Err(error(DENIED));
        }
    }
    let input = number(budget, "max_input_tokens")?;
    let output = number(budget, "max_output_tokens")?;
    let price =
        |n: i128, key: &str| -> PyResult<i128> { Ok((n * number(api.as_any(), key)? + 999_999) / 1_000_000) };
    if !equal(budget, &policy, &["tenant_id", "installation_id"])?
        || !policy.getattr("resource_budget_sha256")?.eq(digest(&budget.call_method0("to_payload")?)?)?
        || !policy.getattr("provider_configuration_sha256")?.eq(profile.getattr("configuration_sha256")?)?
        || number(&profile, "maximum_input_tokens")? > input
        || number(&profile, "maximum_output_tokens")? > output
        || number(&profile, "maximum_tool_calls")? > 3
        || number(&profile, "maximum_cost_usd_micros")?
            > price(input, "INPUT_PRICE_USD_MICROS_PER_MILLION")?
                + price(output, "OUTPUT_PRICE_USD_MICROS_PER_MILLION")?
        || !profile.getattr("timeout_seconds")?.eq(60)?
    {
        return Err(error(DENIED));
    }
    let active = voice_active.is_truthy()?
        && policy.getattr("state")?.eq("enabled")?
        && policy.getattr("effective_at")?.le(now)?
        && policy.getattr("expires_at")?.gt(now)?;
    if !active && !inactive {
        return Err(error(DENIED));
    }
    Ok(active)
}

fn scope_matches(authority: &Obj<'_>, spec: &Obj<'_>, retained: bool) -> PyResult<bool> {
    let p = authority.getattr("policy")?;
    let origin = spec.getattr("origin")?;
    Ok(spec.getattr("owner_principal_id")?.eq(p.getattr("owner_principal_id")?.str()?)?
        && spec.getattr("principal_binding_id")?.eq(p.getattr("principal_binding_id")?.str()?)?
        && origin.getattr("research_policy_id")?.eq(p.getattr("policy_id")?)?
        && (retained || origin.getattr("research_policy_sha256")?.eq(authority.getattr("sha256")?)?)
        && equal(&origin, &p, &["household_policy_id", "household_policy_sha256"])?
        && equal(&origin, &p, SCOPE)?
        && spec.getattr("deadline")?.le(p.getattr("expires_at")?)?
        && spec.getattr("created_at")?.ge(p.getattr("effective_at")?)?)
}

fn future(authority: &Obj<'_>, spec: &Obj<'_>) -> PyResult<bool> {
    spec.py()
        .import("eva.contracts.timestamps")?
        .call_method1("parse_utc_timestamp", (spec.getattr("created_at")?,))?
        .gt(authority.call_method0("clock")?)
}

#[pyfunction]
fn household_research_spec(
    authority: &Obj<'_>,
    spec: &Obj<'_>,
    release: &Obj<'_>,
    retained: bool,
) -> PyResult<()> {
    let profile = authority.getattr("profile")?;
    let grant = spec.getattr("grant")?;
    let is_future = future(authority, spec)?;
    if !retained
        && (!release.eq(authority.getattr("_release")?)?
            || !spec.getattr("worker_profile_id")?.eq(profile.getattr("profile_id")?)?
            || !equal(spec, &profile, &["model_profile_id"])?
            || !equal(
                &grant,
                &profile,
                &[
                    "maximum_input_tokens",
                    "maximum_output_tokens",
                    "maximum_tool_calls",
                    "maximum_cost_usd_micros",
                    "timeout_seconds",
                ],
            )?
            || number(&grant, "maximum_total_tokens")?
                != number(&profile, "maximum_input_tokens")? + number(&profile, "maximum_output_tokens")?
            || !grant.getattr("maximum_claims_before_call_start")?.eq(2)?
            || is_future)
    {
        return Err(error("household release or resource grant differs"));
    }
    if is_future {
        return Err(error("household work creation time is in the future"));
    }
    let origin = spec.getattr("origin")?;
    authority
        .call_method1("validate_device", (origin.getattr("satellite_id")?, origin.getattr("device_id")?))?;
    if !scope_matches(authority, spec, retained)?
        || (!retained
            && !spec.getattr("model_profile_release_sha256")?.eq(profile.getattr("configuration_sha256")?)?)
    {
        return Err(error("household work differs from current authority"));
    }
    Ok(())
}

#[pyfunction]
fn household_digital_spec(
    authority: &Obj<'_>,
    spec: &Obj<'_>,
    actual: &Obj<'_>,
    dispatch: bool,
    capabilities: &Obj<'_>,
) -> PyResult<()> {
    let profile = authority.getattr("digital_profile")?;
    let release = profile.getattr("release")?;
    let grant = spec.getattr("grant")?;
    let profile_hash = actual.getattr("worker_profile_release_sha256")?;
    let legacy =
        !dispatch && profile.call_method1("accepts_prior_profile", (&grant, &profile_hash))?.is_truthy()?;
    let allowed = grant
        .getattr("capability_ids")?
        .try_iter()?
        .try_fold(true, |ok, k| -> PyResult<bool> { Ok(ok && capabilities.contains(k?)?) })?;
    if (!legacy && !profile_hash.eq(release.getattr("worker_profile_release_sha256")?)?)
        || !equal(actual, &release, &["engine_release_sha256", "output_schema_sha256"])?
        || (dispatch && !equal(actual, &release, &["model_profile_release_sha256", "worker_program_sha256"])?)
        || !profile.call_method1("accepts_grant", (&grant,))?.is_truthy()?
        || !equal(spec, &profile, &["model_profile_id"])?
        || !spec.getattr("worker_profile_id")?.eq("worker:digital-work:v4")?
        || !allowed
        || !scope_matches(authority, spec, false)?
        || future(authority, spec)?
    {
        return Err(error("household digital work differs from current authority"));
    }
    Ok(())
}

#[pyfunction]
fn household_work_allowed(turn: &Obj<'_>, binding: &Obj<'_>) -> PyResult<bool> {
    let audience = turn.getattr("audience")?;
    for k in ["tenant_id", "installation_id", "conversation_id"] {
        if !turn.getattr(k)?.eq(binding.get_item(k)?)? {
            return Ok(false);
        }
    }
    Ok(turn.getattr("principal_id")?.eq(binding.get_item("actor_id")?)?
        && audience.getattr("kind")?.eq("household")?
        && audience.getattr("household_id")?.eq(binding.get_item("household_id")?)?
        && audience
            .getattr("household_consent_ref")?
            .getattr("operation_id")?
            .eq(binding.get_item("consent_operation_id")?)?
        && turn
            .getattr("message_id")?
            .extract::<String>()?
            .starts_with(&format!("{}:request:", binding.get_item("conversation_id")?))
        && turn.getattr("project_id")?.is_none()
        && turn.getattr("observation_binding")?.is_none())
}

#[pyfunction]
fn household_source<'p>(turn: &Obj<'p>) -> PyResult<Obj<'p>> {
    let a = turn.getattr("audience")?;
    let audience = map!(turn.py(),"kind"=>"household","principal_id"=>turn.getattr("principal_id")?,
        "household_id"=>a.getattr("household_id")?,"consent_operation_id"=>a.getattr("household_consent_ref")?.getattr("operation_id")?);
    let out = map!(turn.py(),"audience"=>audience);
    for k in ["tenant_id", "installation_id", "principal_id", "conversation_id", "message_id"] {
        out.set_item(k, turn.getattr(k)?)?;
    }
    Ok(out)
}

#[pyfunction]
fn household_work_view<'p>(work: &Obj<'p>, destination: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = work.py();
    let spec = work.getattr("spec")?;
    let parent = spec.getattr("parent_task_id")?.extract::<String>()?;
    let result = work.getattr("result")?;
    let usage = work.getattr("usage")?;
    let report = work.getattr_opt("failure_report")?;
    let failure = py
        .import("eva.application.work_result_presentation")?
        .call_method1("work_failure_description", (work.getattr("error_code")?, report))?;
    let out = map!(py,"delivery_destination"=>destination,"updated_at"=>work.getattr("updated_at")?.call_method0("isoformat")?,
        "question"=>spec.getattr("task")?,"parent_work_id"=>parent.starts_with("work:").then_some(parent.as_str()),
        "failure_description"=>failure,"stop_requested"=>!work.getattr("stop_requested_at")?.is_none(),
        "usage"=>if usage.is_none(){None}else{Some(usage.call_method0("to_payload")?)});
    for k in ["title", "state", "error_code"] {
        out.set_item(k, work.getattr(k)?)?;
    }
    for k in ["work_id", "created_at", "generation"] {
        out.set_item(k, spec.getattr(k)?)?;
    }
    for (k, key) in
        [("completed_at", "completed_at"), ("result", "output"), ("result_sha256", "output_sha256")]
    {
        out.set_item(k, if result.is_none() { None } else { Some(result.getattr(key)?) })?;
    }
    Ok(out)
}

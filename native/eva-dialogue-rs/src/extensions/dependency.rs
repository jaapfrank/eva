//! Existing dependency maintenance protocol. Every result is bound to the
//! original role pair, retained images and independent host evidence.
use super::{
    decisions::nonnegative,
    release::{matches, pins, same, without, ROLES},
    *,
};
use pyo3::{exceptions::PyTypeError, types::PySet};

const LEGS: [&str; 2] = ["baseline", "candidate"];
const BASE: &str = "3.3.4";
const NEW: &str = "3.3.6";
const RECOVERY: [&str; 7] =
    ["contract", "target", "build", "comparison", "review", "images", "helper_candidate"];
fn flags(d: &Obj<'_>, yes: &[&str], no: &[&str]) -> PyResult<bool> {
    for (keys, value) in [(yes, true), (no, false)] {
        for key in keys {
            if !literal(&get(d, key)?, value) {
                return Ok(false);
            }
        }
    }
    Ok(true)
}
fn sha<'p>(d: &Obj<'p>, name: &str) -> PyResult<Obj<'p>> {
    d.get_item(name)?.get_item("sha256")
}

fn version(raw: &str) -> Option<Vec<(usize, &str)>> {
    let mut parts = Vec::new();
    for part in raw.split('.') {
        if part.is_empty() || !part.bytes().all(|b| b.is_ascii_digit()) {
            return None;
        }
        let value = part.trim_start_matches('0');
        parts.push((value.len(), value));
    }
    while parts.len() > 1 && parts.last()?.0 == 0 {
        parts.pop();
    }
    Some(parts)
}

#[pyfunction]
fn dependency_versions(versions: &Obj<'_>, target: &Obj<'_>, packages: &Obj<'_>) -> PyResult<bool> {
    let Some(required) = target.extract::<&str>().ok().and_then(version) else {
        return Ok(false);
    };
    if packages.is_none() {
        return Ok(versions.extract::<&str>().ok().and_then(version).is_some_and(|v| v >= required));
    }
    if !exact(versions, &ROLES)? {
        return Ok(false);
    }
    for role in ROLES {
        let row = versions.get_item(role)?;
        if !row.is_instance_of::<PyDict>() || !same(&row, packages)? {
            return Ok(false);
        }
        for value in row.call_method0("values")?.try_iter()? {
            let value = value?;
            if !value.extract::<&str>().ok().and_then(version).is_some_and(|v| v >= required) {
                return Ok(false);
            }
        }
    }
    Ok(true)
}

#[pyfunction]
fn dependency_fixture(value: &Obj<'_>, protocol: bool) -> PyResult<()> {
    if protocol {
        return valid(
            get(value, "metadataPathInContainer")?.eq("/run/eva-dependency-review/fixture.json")?
                && get(value, "socketMountInContainer")?.eq("/run/eva-dependency-pg")?
                && get(value, "network")?.eq("none")?
                && flags(value, &["testOnly"], &["productionCredentialsOrData"])?,
            "independent isolated fixture protocol differs",
        );
    }
    let raw = get(value, "serverVersionNum")?;
    let number = if raw.is_exact_instance_of::<PyInt>() {
        raw.extract::<u32>().ok()
    } else {
        raw.extract::<&str>()
            .ok()
            .filter(|s| s.len() == 6 && s.bytes().all(|b| b.is_ascii_digit()))
            .and_then(|s| s.parse().ok())
    };
    let n = number
        .filter(|n| (100000..=999999).contains(n))
        .ok_or_else(|| PyValueError::new_err("invalid fixture server version"))?;
    let port = get(value, "port")?;
    valid(
        get(value, "contract")?.eq("EvaIndependentPgFixture/v1")?
            && literal(&get(value, "testOnly")?, true)
            && get(value, "socketDirectory")?.eq("/run/eva-dependency-pg")?
            && n / 10000 == 18
            && get(value, "database")?
                .extract::<&str>()
                .is_ok_and(|s| s.starts_with("eva2_4b_disposable_e419_"))
            && get(value, "user")?.is_instance_of::<PyString>()
            && port.is_exact_instance_of::<PyInt>()
            && port.ge(1)?
            && port.le(65535)?
            && get(value, "systemIdentifier")?.is_instance_of::<PyString>(),
        "test-only actual PostgreSQL fixture metadata invalid",
    )
}

#[pyfunction]
fn dependency_criteria(target: &Obj<'_>, data: &Obj<'_>, interface: bool) -> PyResult<()> {
    if !interface {
        return valid(
            get(data, "contract")?.eq("EvaIndependentDependencyCriteria/v1")?
                && get(data, "cases")?.is_instance_of::<PyList>()
                && (1..=16).contains(&data.get_item("cases")?.len()?),
            "closed independent original cases required",
        );
    }
    const BAD: &str = "closed original normal/restore interface criteria required";
    valid(
        get(data, "contract")?.eq("EvaIndependentDependencyInterfaces/v1")?
            && get(data, "criteria")?.eq(target.get_item("criteria")?)?
            && literal(&get(data, "expectations_host_only")?, true)
            && get(data, "network")?.eq("none")?,
        BAD,
    )?;
    let mut ids = HashSet::new();
    for row in data.get_item("cases")?.try_iter()? {
        ids.insert(row?.get_item("id")?.extract::<String>()?);
    }
    valid(ids.len() == 2 && ids.contains("normal_used_path") && ids.contains("restore"), BAD)
}

#[pyfunction]
fn dependency_case(case: &Obj<'_>, interface: bool, default: &Obj<'_>) -> PyResult<usize> {
    if interface {
        let cmd = PyList::new(case.py(), ["/usr/local/bin/python", "-I", "/review/driver.py"])?;
        valid(
            case.get_item("destination")?.eq("/review/driver.py")?
                && case.get_item("command")?.eq(cmd)?
                && case.get_item("deadline")?.eq(60)?
                && case.get_item("repeats")?.eq(1)?
                && literal(&get(case, "same_expected_baseline_candidate")?, true),
            "independent interface execution differs",
        )?;
        return Ok(60);
    }
    const BAD: &str = "invalid independent driver case";
    let required = ["id", "driver", "expected_baseline", "expected_candidate", "repeats"];
    for field in required {
        valid(case.contains(field)?, BAD)?;
    }
    for k in case.try_iter()? {
        let k = k?;
        let key = k.extract::<&str>()?;
        valid(
            required.contains(&key)
                || matches!(
                    key,
                    "reasonForRepeats" | "maxSecondsEach" | "protocolIdenticalBothRolesAndImages"
                ),
            BAD,
        )?;
    }
    let repeats = case.get_item("repeats")?;
    valid(
        case.get_item("id")?.is_instance_of::<PyString>()
            && repeats.is_exact_instance_of::<PyInt>()
            && repeats.ge(1)?
            && repeats.le(5)?,
        BAD,
    )?;
    let limit = case.call_method1("get", ("maxSecondsEach", default))?;
    valid(
        limit.is_exact_instance_of::<PyInt>() && limit.ge(1)? && limit.le(120)?,
        "independent case deadline invalid",
    )?;
    limit.extract()
}

#[pyfunction]
fn dependency_result<'p>(
    case: &Obj<'p>,
    output: &Obj<'p>,
    role: &str,
    leg: &str,
    attempt: &Obj<'p>,
    installed: bool,
) -> PyResult<Map<'p>> {
    let py = case.py();
    let interface = attempt.is_none();
    let mut complete = output.get_item("exit_code")?.eq(0)?;
    for key in ["timed_out", "stdout_truncated", "stderr_truncated"] {
        complete &= !get(output, key)?.is_truthy()?;
    }
    let mut parsed = complete;
    let actual = if complete {
        match py.import("json")?.call_method1("loads", (output.get_item("stdout")?,)) {
            Ok(data) => data,
            Err(e) if e.is_instance_of::<PyValueError>(py) || e.is_instance_of::<PyTypeError>(py) => {
                parsed = false;
                py.None().into_bound(py)
            }
            Err(e) => return Err(e),
        }
    } else {
        py.None().into_bound(py)
    };
    valid(!installed || parsed, "installed dependency interface observation incomplete")?;
    let expected = if interface {
        "expected_JSON"
    } else if leg == "candidate" {
        "expected_candidate"
    } else {
        "expected_baseline"
    };
    let passed = parsed && actual.eq(case.get_item(expected)?)?;
    let elapsed = get(output, "elapsed_ms")?;
    let seconds = if nonnegative(&elapsed)? {
        let s = elapsed.str()?.extract::<String>()?;
        let ms = format!("{s:0>4}");
        let (whole, frac) = ms.split_at(ms.len() - 3);
        Some(format!("{whole}.{frac}"))
    } else {
        None
    };
    let row = record!(py,"id"=>case.get_item("id")?,"role"=>role,"leg"=>leg,"passed"=>passed,
        "actual"=>actual,"elapsed_ms"=>elapsed,"elapsed_seconds_decimal"=>seconds);
    if interface {
        row.set_item("driver_sha256", case.get_item("sha256")?)?;
        row.set_item("input_manifest_sha256", sha(case, "input_manifest")?)?;
    } else {
        row.set_item("attempt", attempt)?;
        row.set_item("exit_code", output.get_item("exit_code")?)?;
    }
    Ok(row)
}

#[pyfunction]
fn dependency_report<'p>(
    target: &Obj<'p>,
    build: &Obj<'p>,
    rows: &Obj<'p>,
    gains: &Obj<'p>,
    interfaces: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let mut passed = true;
    for row in rows.try_iter()? {
        passed &= row?.get_item("passed")?.is_truthy()?;
    }
    let report = record!(target.py(),"target_id"=>target.get_item("target_id")?,"candidate_sha256"=>build.get_item("candidate_sha256")?,
        "cases"=>rows);
    if gains.is_none() {
        report.set_item("contract", "EvaDependencyOriginalInterfaces/v1")?;
        report.set_item("interfaces_sha256", sha(target, "interfaces")?)?;
    } else {
        if !interfaces.is_none() {
            passed &= interfaces.get_item("all_conditions_passed")?.is_truthy()?;
        }
        report.set_item("contract", "EvaDependencyComparison/v1")?;
        report.set_item("interfaces", interfaces)?;
        report.set_item("criteria_sha256", sha(target, "criteria")?)?;
        report.set_item("before_images", pins(&build.get_item("before")?)?)?;
        report.set_item("candidate_images", pins(&build.get_item("candidate")?)?)?;
        report.set_item(
            "state",
            if passed && gains.is_truthy()? { "awaiting_independent_review" } else { "baseline_retained" },
        )?;
        report.set_item("independent_expected_outside_candidate", true)?;
        report.set_item("applicable_gain_cases", gains)?;
    }
    report.set_item("all_conditions_passed", passed)?;
    Ok(report)
}

#[pyfunction]
fn dependency_interface(data: &Obj<'_>) -> PyResult<()> {
    valid(
        get(data, "contract")?.eq("EvaIndependentHeldImageRecoveryInterface/v1")?
            && get(data, "inputContract")?.eq("EvaIndependentImageRecoveryInput/v1")?
            && !get(data, "requiredInputKeys")?.is_none()
            && same(&get(data, "requiredInputKeys")?, PyList::new(data.py(), RECOVERY)?.as_any())?
            && get(data, "receiptContract")?.eq("EvaIndependentHeldImageRecoveryReceipt/v1")?
            && flags(data, &["sameClosedCriteria"], &["changesToCriteria068d4f"])?,
        "fixed independent held-image recovery interface required",
    )
}

fn archive_images<'p>(before: &Map<'p>, after: &Map<'p>) -> PyResult<Bound<'p, PySet>> {
    let images = PySet::empty(before.py())?;
    for pins in [before, after] {
        for (_, value) in pins.iter() {
            images.add(value)?;
        }
    }
    Ok(images)
}

fn pinned(d: &Obj<'_>, target: &Obj<'_>, candidate: &Obj<'_>) -> PyResult<bool> {
    Ok(get(d, "target_id")?.eq(target)? && get(d, "candidate_sha256")?.eq(candidate)?)
}

#[pyfunction]
fn dependency_recovery<'p>(
    inputs: &Obj<'p>,
    interface: &Obj<'p>,
    receipt: &Obj<'p>,
    artifact: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    const INPUT: &str = "closed native recovery input references required";
    const CHECK: &str = "successful exact same-job image recovery receipt required";
    let py = inputs.py();
    valid(
        exact(inputs, &RECOVERY)? && inputs.get_item("contract")?.eq(interface.get_item("inputContract")?)?,
        INPUT,
    )?;
    for key in &RECOVERY[1..] {
        valid(exact(&inputs.get_item(*key)?, &["path", "sha256"])?, INPUT)?;
    }
    let read = |k: &str| artifact.call1((inputs.get_item(k)?,))?.get_item(1);
    let target = read("target")?;
    let build = read("build")?;
    let comparison = read("comparison")?;
    let review = read("review")?;
    let images = read("images")?;
    let helper = read("helper_candidate")?;
    let before = pins(&build.get_item("before")?)?;
    let after = pins(&build.get_item("candidate")?)?;
    let expected_images = archive_images(&before, &after)?;
    let id = target.get_item("target_id")?;
    let candidate = build.get_item("candidate_sha256")?;
    let report = digest(&comparison)?;
    let expected = record!(py,"contract"=>interface.get_item("receiptContract")?,"status"=>"passed",
        "harness_sha256"=>sha(interface,"harness")?,"origin_sha256"=>digest(&target.get_item("origin")?)?,
        "target_id"=>&id,"candidate_sha256"=>&candidate,"criteria_sha256"=>sha(&target,"criteria")?,
        "interfaces_sha256"=>sha(&target,"interfaces")?,"comparison_sha256"=>&report,
        "review_sha256"=>sha(inputs,"review")?,"archives_sha256"=>sha(inputs,"images")?,
        "helper_candidate_sha256"=>sha(inputs,"helper_candidate")?,"before_images"=>&before,"candidate_images"=>&after,
        "data_restore_proof_sha256"=>digest(&comparison.get_item("interfaces")?)?);
    valid(
        expected_images.len() == 4
            && get(&images, "before")?.eq(&before)?
            && get(&images, "after")?.eq(&after)?
            && images.contains("artifacts")?
            && same(&images.get_item("artifacts")?, expected_images.as_any())?
            && id.eq(digest(&without(&target, &["target_id"])?)?)?
            && candidate.eq(digest(&without(&build, &["candidate_sha256"])?)?)?
            && build.get_item("target_id")?.eq(&id)?
            && pinned(&review, &id, &candidate)?
            && pinned(&comparison, &id, &candidate)?
            && literal(&get(&comparison, "all_conditions_passed")?, true)
            && get(&review, "decision")?.eq("accept")?
            && get(&review, "comparison_sha256")?.eq(&report)?
            && receipt.is_instance_of::<PyDict>()
            && matches(receipt, &expected)?
            && nonnegative(&get(receipt, "elapsed_ms")?)?
            && flags(receipt, &["own_compose_stopped", "own_daemon_stopped"], &[])?,
        CHECK,
    )?;
    for key in ["models", "production_writes"] {
        let v = get(receipt, key)?;
        valid(v.is_exact_instance_of::<PyInt>() && v.eq(0)?, CHECK)?;
    }
    const BAD: &str = "held import, single isolated recovery and cleanup must all complete";
    let dict = |k: &str| receipt.call_method1("get", (k, PyDict::new(py)));
    let held = dict("held_load")?;
    let store = dict("isolated_store")?;
    let recovery = dict("recovery")?;
    let phases = receipt.call_method1("get", ("phases", PyList::empty(py)))?;
    valid(
        get(&held, "contract")?.eq("EvaHeldRuntimeImagesRestored/v1")?
            && held.contains("images")?
            && held.get_item("images")?.len()? == 4
            && same(&held.get_item("images")?, expected_images.as_any())?
            && flags(&held, &[], &["activated", "services_started"])?
            && flags(&store, &["initially_empty"], &["tcp_listener", "network_configuration_changes"])?
            && get(&store, "private_endpoint")?.str()?.extract::<&str>()?.starts_with("unix:///")
            && py
                .import("pathlib")?
                .call_method1("Path", (store.call_method1("get", ("private_data_root", ""))?,))?
                .call_method0("is_absolute")?
                .is_truthy()?
            && get(&recovery, "status")?.eq("baseline_recovered_with_retained_mounts")?
            && get(&recovery, "baseline_expected_version")?.eq(BASE)?
            && flags(
                &recovery,
                &[
                    "single_compensation",
                    "candidate_failure_injected_only_in_fixture",
                    "baseline_outcome_does_not_require_candidate_fix",
                ],
                &["production_rollback"],
            )?
            && phases.len()? == 3,
        BAD,
    )?;
    for (i, key) in [
        "held_exact_image_import",
        "single_isolated_update_controlled_failure",
        "single_isolated_baseline_recovery",
    ]
    .iter()
    .enumerate()
    {
        let phase = phases.get_item(i)?;
        valid(get(&phase, "phase")?.eq(*key)? && get(&phase, "status")?.eq("completed")?, BAD)?;
    }
    let checks = dict("actual_import_checks")?;
    const IMPORTS: &str = "both actual baseline and accepted role imports required";
    valid(checks.len()? == 4, IMPORTS)?;
    for (leg, version) in [("baseline", BASE), ("candidate", NEW)] {
        for role in ROLES {
            let key = format!("{leg}:{role}");
            valid(checks.contains(&key)?, IMPORTS)?;
            let info = checks.get_item(key)?;
            valid(
                get(&info, "pure")?.eq(version)?
                    && get(&info, "binary")?.eq(version)?
                    && get(&info, "implementation")?.eq("binary")?
                    && get(&info, "libpq")?.is_exact_instance_of::<PyInt>(),
                "actual held driver import differs",
            )?;
        }
    }
    helper.get_item("host")
}

#[pyfunction]
fn dependency_release<'p>(
    data: &Obj<'p>,
    release: &Obj<'p>,
    id: &Obj<'p>,
    changes: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = data.py();
    let target = data.get_item("target")?;
    let build = data.get_item("build")?;
    let comparison = data.get_item("comparison")?;
    let review = data.get_item("review")?;
    valid(
        id.eq(get(&build, "candidate_sha256")?)?
            && digest(&without(&build, &["candidate_sha256"])?)?.eq(id)?,
        "exact dependency build identity required",
    )?;
    let key = target.get_item("target_id")?;
    valid(
        get(&target, "contract")?.eq("EvaInstalledWheelUpdateTarget/v1")?
            && digest(&without(&target, &["target_id"])?)?.eq(&key)?,
        "maintenance target binding differs",
    )?;
    valid(
        get(&comparison, "contract")?.eq("EvaDependencyComparison/v1")?
            && pinned(&comparison, &key, id)?
            && get(&comparison, "criteria_sha256")?.eq(sha(&target, "criteria")?)?
            && get(&comparison, "state")?.eq("awaiting_independent_review")?
            && flags(&comparison, &["all_conditions_passed", "independent_expected_outside_candidate"], &[])?
            && get(&comparison, "applicable_gain_cases")?.is_truthy()?
            && release.get_item("behavior_verifier")?.eq(target.get_item("criteria")?)?,
        "independent applicable dependency gain not proven",
    )?;
    let interface = get(&comparison, "interfaces")?;
    const TESTS: &str = "same candidate normal/store/held restore checks not complete";
    valid(
        interface.is_instance_of::<PyDict>()
            && literal(&get(&interface, "all_conditions_passed")?, true)
            && get(&interface, "interfaces_sha256")?.eq(sha(&target, "interfaces")?)?
            && pinned(&interface, &key, id)?,
        TESTS,
    )?;
    let mut cases = HashSet::new();
    for row in interface.get_item("cases")?.try_iter()? {
        let row = row?;
        if literal(&get(&row, "passed")?, true) {
            let test = row.get_item("id")?.extract::<String>()?;
            let role = row.get_item("role")?.extract::<String>()?;
            let leg = row.get_item("leg")?.extract::<String>()?;
            valid(
                matches!(test.as_str(), "normal_used_path" | "restore")
                    && ROLES.contains(&role.as_str())
                    && LEGS.contains(&leg.as_str()),
                TESTS,
            )?;
            cases.insert((test, role, leg));
        }
    }
    valid(cases.len() == 8, TESTS)?;
    let comparison_hash = digest(&comparison)?;
    valid(
        exact(
            &review,
            &["target_id", "candidate_sha256", "comparison_sha256", "decision", "behavioral_reason"],
        )? && pinned(&review, &key, id)?
            && review.get_item("comparison_sha256")?.eq(&comparison_hash)?
            && review.get_item("decision")?.eq("accept")?
            && review.get_item("behavioral_reason")?.is_instance_of::<PyString>()
            && review.get_item("behavioral_reason")?.call_method0("strip")?.is_truthy()?,
        "independent dependency review differs",
    )?;
    let origin = target.get_item("origin")?;
    let oracle = data.get_item("oracle_work")?;
    let accepted = data.get_item("review_work")?;
    for (role, meta) in [("original_behavior_oracle", &oracle), ("independent_review", &accepted)] {
        valid(
            get(meta, "role")?.eq(role)?
                && get(meta, "target_id")?.eq(&key)?
                && get(meta, "work_succeeded")?.is_truthy()?
                && get(meta, "usage_measured")?.is_truthy()?
                && get(meta, "maintenance_origin")?.eq(&origin)?,
            "separate measured maintenance work missing",
        )?;
    }
    valid(
        get(&accepted, "candidate_sha256")?.eq(id)?
            && get(&accepted, "comparison_sha256")?.eq(comparison_hash)?,
        "review task bound to different candidate",
    )?;
    let original = origin.get_item("original_work_id")?;
    let a = oracle.get_item("task_id")?;
    let b = accepted.get_item("task_id")?;
    valid(
        !a.eq(&b)? && !a.eq(&original)? && !b.eq(original)?,
        "maintenance assessments are not separate work",
    )?;
    let installed = data.get_item("installed")?;
    let candidate = data.get_item("candidate")?;
    valid(
        same(&changes.call1((&installed, &candidate))?, PyList::new(py, ROLES)?.as_any())?
            && installed.eq(build.get_item("before")?)?
            && candidate.eq(build.get_item("candidate")?)?,
        "dependency update changes configuration or untested image",
    )?;
    let before = pins(&installed)?;
    let after = pins(&candidate)?;
    let images = data.get_item("images")?;
    valid(
        comparison.get_item("before_images")?.eq(&before)?
            && comparison.get_item("candidate_images")?.eq(&after)?
            && get(&images, "before")?.eq(&before)?
            && get(&images, "after")?.eq(&after)?,
        "tested/retained image bindings differ",
    )?;
    valid(
        same(&images.get_item("artifacts")?, archive_images(&before, &after)?.as_any())?,
        "last-good images not retained",
    )?;
    Ok(after)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        dependency_versions,
        dependency_fixture,
        dependency_criteria,
        dependency_case,
        dependency_result,
        dependency_report,
        dependency_interface,
        dependency_recovery,
        dependency_release
    );
    Ok(())
}

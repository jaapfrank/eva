//! A release is valid only for the reviewed candidate, configuration and
//! retained baseline. Image operations and archive reads remain with the host.
use super::*;
use pyo3::types::PySet;

pub(super) const ROLES: [&str; 2] = ["core", "delegated-work-worker"];
pub(super) fn without<'p>(d: &Obj<'p>, keys: &[&str]) -> PyResult<Obj<'p>> {
    let out = d.call_method0("copy")?;
    for name in keys {
        out.call_method1("pop", (*name, d.py().None()))?;
    }
    Ok(out)
}
pub(super) fn matches(d: &Obj<'_>, fields: &Map<'_>) -> PyResult<bool> {
    for (key, value) in fields.iter() {
        if !d.call_method1("get", (key,))?.eq(value)? {
            return Ok(false);
        }
    }
    Ok(true)
}
pub(super) fn same(a: &Obj<'_>, b: &Obj<'_>) -> PyResult<bool> {
    let set = a.py().get_type::<PySet>();
    set.call1((a,))?.eq(set.call1((b,))?)
}
pub(super) fn pins<'p>(deployment: &Obj<'p>) -> PyResult<Map<'p>> {
    let services = deployment.get_item("services")?;
    let result = PyDict::new(deployment.py());
    for role in ROLES {
        result.set_item(role, services.get_item(role)?.get_item("image")?)?;
    }
    Ok(result)
}
fn config<'p>(deployment: &Obj<'p>, role: &str) -> PyResult<Obj<'p>> {
    let top = without(deployment, &["services"])?;
    let spec = without(&deployment.get_item("services")?.get_item(role)?, &["image"])?;
    digest(record!(deployment.py(),"top"=>top,"service"=>spec).as_any())
}

#[pyfunction]
fn release_artifacts<'p>(release: &Obj<'p>, repair: bool, artifact: &Obj<'p>) -> PyResult<Map<'p>> {
    let (keys, documents, kind, reason): (&[&str], &[&str], _, _) = if repair {
        (
            &[
                "kind",
                "target",
                "repair_candidate",
                "comparison",
                "review",
                "review_work",
                "build",
                "installed",
                "candidate",
                "project",
                "update_receipt",
                "behavior_verifier",
            ],
            &[
                "target",
                "repair_candidate",
                "comparison",
                "review",
                "review_work",
                "build",
                "installed",
                "candidate",
            ],
            "runtime_repair",
            "exact managed runtime repair release required",
        )
    } else {
        (
            &[
                "kind",
                "target",
                "build",
                "comparison",
                "review",
                "oracle_work",
                "review_work",
                "images",
                "installed",
                "candidate",
                "project",
                "update_receipt",
                "behavior_verifier",
                "fixture_socket",
                "image_recovery",
                "image_recovery_interface",
                "helper_candidate",
            ],
            &[
                "target",
                "build",
                "comparison",
                "review",
                "oracle_work",
                "review_work",
                "images",
                "installed",
                "candidate",
                "image_recovery",
            ],
            "dependency_update",
            "exact dependency update release required",
        )
    };
    valid(exact(release, keys)? && release.get_item("kind")?.eq(kind)?, reason)?;
    let result = PyDict::new(release.py());
    for key in documents {
        result.set_item(*key, artifact.call1((release.get_item(*key)?,))?.get_item(1)?)?;
    }
    Ok(result)
}

#[pyfunction]
fn repair_accept(release: &Obj<'_>, data: &Obj<'_>, id: &Obj<'_>) -> PyResult<()> {
    let target = data.get_item("target")?;
    let comparison = data.get_item("comparison")?;
    let criteria = target.get_item("criteria")?;
    valid(
        data.get_item("review")?.get_item("decision")?.eq("accept")?
            && comparison.get_item("target_id")?.eq(target.get_item("target_id")?)?
            && comparison.get_item("candidate_sha256")?.eq(id)?
            && comparison.get_item("criteria_sha256")?.eq(criteria.get_item("sha256")?)?
            && comparison.get_item("state")?.eq("awaiting_independent_review")?
            && literal(&comparison.get_item("expected_outcomes_outside_candidate")?, true)
            && release.get_item("behavior_verifier")?.eq(criteria)?,
        "independent repair approval is not exact",
    )
}

#[pyfunction]
fn repair_images<'p>(
    release: &Obj<'p>,
    data: &Obj<'p>,
    candidate: &Obj<'p>,
    id: &Obj<'p>,
    changes: &Obj<'p>,
    identifier: &Obj<'p>,
) -> PyResult<(Map<'p>, Obj<'p>)> {
    let py = data.py();
    let target = data.get_item("target")?;
    let comparison = data.get_item("comparison")?;
    let work = data.get_item("review_work")?;
    let meta = work.call_method1("get", ("work", PyDict::new(py)))?;
    let target_id = target.get_item("target_id")?;
    let binding =
        record!(py,"target_id"=>&target_id,"candidate_sha256"=>id,"comparison_sha256"=>digest(&comparison)?);
    valid(
        get(&work, "contract")?.eq("EvaIndependentRepairReviewWorkReceipt/v1")?
            && matches(&work, &binding)?
            && get(&work, "review_sha256")?.eq(release.get_item("review")?.get_item("sha256")?)?
            && get(&meta, "role")?.eq("independent_review")?
            && literal(&get(&meta, "work_succeeded")?, true)
            && literal(&get(&meta, "usage_measured")?, true)
            && matches(&meta, &binding)?,
        "separate exact review work evidence required",
    )?;
    let selected = super::repair::repair_roles(&target)?;
    let installed = data.get_item("installed")?;
    let proposed = data.get_item("candidate")?;
    let changed = changes.call1((&installed, &proposed))?;
    let installation = target.get_item("installation")?;
    valid(exact(&installation, &ROLES)?, "both repair runtime installation pins are required")?;
    let before = pins(&installed)?;
    let after = pins(&proposed)?;
    let expected = PyDict::new(py);
    for f in candidate.get_item("files")?.try_iter()? {
        let f = f?;
        expected.set_item(f.get_item("path")?, f.get_item("candidate_sha256")?)?;
    }
    let build = data.get_item("build")?;
    const BAD: &str = "repair build and retained configuration differ";
    for role in ROLES {
        valid(before.as_any().get_item(role)?.eq(installation.get_item(role)?.get_item("image")?)?, BAD)?;
    }
    valid(
        same(&changed, selected.as_any())?
            && literal(&get(&build, "installed")?, false)
            && matches(
                &build,
                &record!(py,"contract"=>"EvaRuntimeRepairBuild/v1","target_id"=>&target_id,
            "candidate_sha256"=>id,"before"=>&before,"images"=>&after,"sourceHashes"=>expected),
            )?,
        BAD,
    )?;
    if selected.len() == 1 {
        let scope = without(&target, &["criteria", "target_id", "installed"])?;
        valid(
            literal(&target.get_item("installed")?, false)
                && digest(&scope)?.eq(target_id)?
                && same(&comparison.call_method1("get", ("services", PyDict::new(py)))?, selected.as_any())?,
            "single-role repair target and comparison differ",
        )?;
        for role in ROLES {
            valid(
                config(&installed, role)?
                    .eq(installation.get_item(role)?.get_item("configuration_sha256")?)?,
                "single-role repair configuration pin differs",
            )?;
        }
    }
    for values in [&before, &after] {
        for (_, image) in values.iter() {
            let s = image
                .extract::<&str>()
                .ok()
                .and_then(|v| v.strip_prefix("sha256:"))
                .ok_or_else(|| PyValueError::new_err("immutable repair image required"))?;
            identifier.call1((s,))?;
        }
    }
    valid(
        release.get_item("project")?.is_instance_of::<PyString>()
            && release.get_item("project")?.is_truthy()?,
        "existing application project required",
    )?;
    let images = PyDict::new(py);
    for role in selected.iter() {
        images.set_item(&role, after.as_any().get_item(&role)?)?;
    }
    Ok((images, meta))
}

#[pyfunction]
fn repair_dispatch<'p>(
    release: &Obj<'p>,
    receipt: &Obj<'p>,
    role: &str,
    initial: bool,
    recovery: bool,
) -> PyResult<(Obj<'p>, Obj<'p>, Obj<'p>)> {
    const BAD: &str = "single-role dispatch receipt differs";
    let services = get(receipt, "services")?;
    let baseline =
        release.get_item("repair_target")?.get_item("installation")?.get_item(role)?.get_item("image")?;
    let candidate = release.get_item("candidate_images")?.get_item(role)?;
    valid(
        get(receipt, "contract")?.eq("EvaImageUpdate/v1")?
            && get(receipt, "project")?.eq(release.get_item("project")?)?
            && exact(&services, &[role])?,
        BAD,
    )?;
    let entry = services.get_item(role)?;
    valid(
        get(&entry, "previous_image")?.eq(&baseline)?
            && get(&entry, "candidate_image")?.eq(&candidate)?
            && (if initial {
                get(receipt, "status")?.eq("dispatched_result_unknown")?
            } else {
                literal(&get(receipt, "dispatch_callback_returned")?, true)
            })
            && (!recovery
                || (get(receipt, "status")?.eq("recovery_result_unknown")?
                    && get(receipt, "recovery")?.is_instance_of::<PyDict>()
                    && literal(&get(&receipt.get_item("recovery")?, "dispatch_attempted")?, true))),
        BAD,
    )?;
    Ok((baseline, candidate, entry))
}

#[pyfunction]
fn repair_generation(
    current: &Obj<'_>,
    id: &Obj<'_>,
    image: &Obj<'_>,
    entry: &Obj<'_>,
    initial: bool,
    mounts: &Obj<'_>,
) -> PyResult<()> {
    let state = current.get_item("State")?;
    valid(
        current.get_item("Id")?.call_method1("startswith", (id,))?.is_truthy()?
            && current.get_item("Image")?.eq(image)?
            && (if initial {
                state.get_item("Running")?.is_truthy()?
                    && state.get_item("Pid")?.gt(0)?
                    && id.eq(get(entry, "previous_container")?)?
            } else {
                entry.call_method1("get", ("current_container", id))?.eq(id)?
            })
            && mounts.call1((current.get_item("Mounts")?, entry.get_item("mounts")?))?.is_truthy()?,
        "selected repair generation or storage differs",
    )
}

#[pyfunction]
fn repair_completed<'p>(
    release: &Obj<'p>,
    receipt: &Obj<'p>,
    configuration: &Obj<'p>,
    images: &Obj<'p>,
    confirms: &Obj<'p>,
) -> PyResult<()> {
    const BAD: &str = "exact applied repair behavior has not been confirmed";
    let py = receipt.py();
    let services = receipt.call_method1("get", ("services", PyDict::new(py)))?;
    valid(
        get(receipt, "contract")?.eq("EvaImageUpdate/v1")?
            && get(receipt, "project")?.eq(release.get_item("project")?)?
            && get(receipt, "status")?.eq("behavior_verified_with_retained_mounts")?
            && same(&services, images)?,
        BAD,
    )?;
    let containers = PyDict::new(py);
    for role in images.try_iter()? {
        let role = role?;
        let entry = services.get_item(&role)?;
        valid(get(&entry, "candidate_image")?.eq(images.get_item(&role)?)?, BAD)?;
        containers.set_item(role, get(&entry, "current_container")?)?;
    }
    let kw = record!(py,"release"=>release,"configuration"=>configuration,"images"=>images,"containers"=>containers,"target"=>"candidate");
    valid(confirms.call((get(receipt, "behavior_verification")?,), Some(&kw))?.is_truthy()?, BAD)
}

#[pyfunction]
fn repair_peer(
    peer: &Obj<'_>,
    receipt: &Obj<'_>,
    target: &Obj<'_>,
    images: &Obj<'_>,
    job: &Obj<'_>,
) -> PyResult<()> {
    valid(
        peer.is_instance_of::<PyDict>()
            && get(peer, "contract")?.eq("EvaRuntimeRepairPeerPreservation/v1")?
            && get(peer, "target_id")?.eq(job.get_item("target_id")?)?
            && get(peer, "candidate_sha256")?.eq(job.get_item("candidate_sha256")?)?
            && target.get_item("installation")?.contains(get(peer, "service")?)?
            && !images.contains(get(peer, "service")?)?
            && get(&receipt.get_item("behavior_verification")?.get_item("evidence")?, "unchanged_peer")?
                .eq(peer)?,
        "single-role repair peer preservation is unconfirmed",
    )
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        release_artifacts,
        repair_accept,
        repair_images,
        repair_dispatch,
        repair_generation,
        repair_completed,
        repair_peer
    );
    Ok(())
}

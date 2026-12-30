//! Admission and recovery must refer to the same turn, project and check.
use super::*;

#[pyfunction]
pub(crate) fn conversation_plan<'p>(kind: &str, turn: &Obj<'p>, event: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = turn.py();
    let (expected, scope, codec) = match kind {
        "repository" => ("REPOSITORY_SNAPSHOT_RECORDED", "repository improvement scope differs", "snapshot"),
        "edit" => ("VALIDATED_FILE_EDIT_PREPARED", "validated file edit scope differs", "edit_plan"),
        "batch" => ("FILE_BATCH_ADMITTED", "bestandsbatchscope verschilt", "batch"),
        _ => return fail(py, "unknown conversation plan"),
    };
    let d = conversation_event(event)?;
    require(
        event.getattr("event_type")?.eq(expected)?
            && same(&d, turn, SCOPE)?
            && get(&d, "source_message_id")?.eq(turn.getattr("message_id")?)?,
        py,
        scope,
    )?;
    if kind == "repository" {
        conversation_record(codec, &get(&d, "snapshot")?, true)
    } else {
        conversation_record(codec, &d, true)
    }
}

#[pyfunction]
pub(crate) fn conversation_choice<'p>(
    snapshot: &Obj<'p>,
    proposal: &Obj<'p>,
    prepared: &Obj<'p>,
    turn: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = turn.py();
    for check in snapshot.getattr("failed_checks")?.try_iter()? {
        let check = check?;
        if check.getattr("check_id")?.ne(proposal.getattr("check_id")?)?
            || check.getattr("target_path")?.ne(proposal.getattr("target_path")?)?
        {
            continue;
        }
        if !prepared.is_none() {
            require(
                same(prepared, snapshot, &["repository_sha256"])?
                    && get(prepared, "source_message_id")?.eq(turn.getattr("message_id")?)?
                    && get(prepared, "problem_evidence_sha256")?.eq(check.getattr("evidence_sha256")?)?,
                py,
                "repository improvement snapshot binding differs",
            )?;
        }
        return Ok(check);
    }
    fail(py, "repository improvement choice is ungrounded")
}

pub(super) fn batch_state<'p>(result: &Obj<'p>) -> PyResult<(&'static str, &'static str, Obj<'p>, Obj<'p>)> {
    let success = get(result, "successes")?;
    let failed = get(result, "failures")?;
    require(
        success.is_instance_of::<PyList>() && failed.is_instance_of::<PyList>(),
        result.py(),
        "bestandsbatchpoging is ongeldig",
    )?;
    let (state, event) = if !success.is_truthy()? {
        ("failed", "FILE_BATCH_FAILED")
    } else if failed.is_truthy()? {
        ("partial", "FILE_BATCH_PARTIALLY_COMPLETED")
    } else {
        ("completed", "FILE_BATCH_COMPLETED")
    };
    Ok((state, event, success, failed))
}

#[pyfunction]
pub(crate) fn conversation_batch<'p>(mode: &str, value: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = value.py();
    if mode == "retry" {
        let failed = get(value, "failures")?;
        require(failed.is_instance_of::<PyList>(), py, "bestandsbatchpoging is ongeldig")?;
        let mut retry = failed.is_truthy()?;
        for file in failed.try_iter()? {
            let file = file?;
            if !file.is_instance_of::<PyDict>() || !get(&file, "retryable")?.is(PyBool::new(py, true)) {
                retry = false;
                break;
            }
        }
        return Ok(PyBool::new(py, retry).to_owned().into_any());
    }
    if mode == "finish" {
        let (_, event, _, _) = batch_state(value)?;
        return Ok(PyString::new(py, event).into_any());
    }
    require(mode == "attempt", py, "unknown file batch mode")?;
    let out = PyDict::new(py);
    let ok = PyList::empty(py);
    let failed = PyList::empty(py);
    let pair = |item: &Obj<'p>| -> PyResult<(String, String)> {
        Ok((item.getattr("source_path")?.extract()?, item.getattr("destination_path")?.extract()?))
    };
    let mut retry = std::collections::HashSet::new();
    for item in value.getattr("retryable_failed")?.try_iter()? {
        retry.insert(pair(&item?)?);
    }
    for (attr, rows) in [("successful", &ok), ("failed", &failed)] {
        for item in value.getattr(attr)?.try_iter()? {
            let item = item?;
            let d = PyDict::new(py);
            attrs(&d, &item, &["source_path", "destination_path"])?;
            if attr == "successful" {
                attrs(&d, &item, &["output_sha256", "status"])?;
            } else {
                d.set_item("error_code", item.getattr("error_code")?)?;
                d.set_item("retryable", retry.contains(&pair(&item)?))?;
            }
            rows.append(d)?;
        }
    }
    out.set_item("successes", ok)?;
    out.set_item("failures", failed)?;
    Ok(out.into_any())
}

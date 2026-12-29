//! Single wire schema in both directions. Reconstruct the existing domain
//! objects so their invariants are checked exactly as on initial admission.
use super::*;

struct Schema {
    class: &'static str,
    error: &'static str,
    fields: &'static [&'static str],
    lists: &'static [(&'static str, &'static str)],
}
fn schema(kind: &str) -> Option<Schema> {
    let (class, error, fields, lists): (&str, &str, &[&str], &[(&str, &str)]) = match kind {
        "check" => (
            "RepositoryCheck",
            "repository check data is malformed",
            &["check_id", "evidence_sha256", "kind", "passed", "target_path", "value"],
            &[],
        ),
        "file" => ("RepositoryFile", "repository snapshot data is malformed", &["content", "path", "sha256"], &[]),
        "snapshot" => (
            "RepositorySnapshot",
            "repository snapshot data is malformed",
            &["captured_at", "checks_manifest_sha256", "project_directory", "repository_sha256"],
            &[("files", "file"), ("checks", "check")],
        ),
        "proposal" => (
            "RepositoryImprovementProposal",
            "repository proposal data is malformed",
            &["check_id", "evidence", "new_text", "old_text", "problem", "target_path"],
            &[],
        ),
        "result" => (
            "RepositoryImprovementResult",
            "repository result data is malformed",
            &[
                "final_sha256",
                "original_sha256",
                "patch_sha256",
                "proposed_sha256",
                "repository_after_sha256",
                "repository_before_sha256",
                "selected_check_id",
                "status",
                "target_path",
                "unrelated_after_sha256",
                "unrelated_before_sha256",
            ],
            &[("checks_before", "check"), ("checks_after", "check")],
        ),
        "assertion" => (
            "FocusedAssertionResult",
            "focused validation data is malformed",
            &["kind", "passed", "value_sha256"],
            &[],
        ),
        "validation" => (
            "FocusedValidationResult",
            "focused validation data is malformed",
            &["manifest_path", "manifest_sha256", "passed"],
            &[("assertions", "assertion")],
        ),
        "edit_plan" => (
            "ValidatedTextEditPlan",
            "validated file edit plan is malformed",
            &[
                "target_path",
                "test_manifest_path",
                "original_content",
                "proposed_content",
                "manifest_sha256",
                "worktree_before_sha256",
                "unrelated_before_sha256",
                "baseline_validation",
            ],
            &[],
        ),
        "edit_result" => (
            "ValidatedTextEditResult",
            "validated file edit result is malformed",
            &[
                "final_sha256",
                "original_sha256",
                "patch_sha256",
                "proposed_sha256",
                "status",
                "target_path",
                "unrelated_after_sha256",
                "unrelated_before_sha256",
                "validation_after_edit",
                "validation_after_repair",
                "worktree_after_sha256",
                "worktree_before_sha256",
            ],
            &[],
        ),
        "batch" => ("TextBatchPlan", "bestandsbatchplan is ongeldig", BATCH, &[("files", "batch_file")]),
        "batch_file" => (
            "BatchFilePlan",
            "bestandsbatchplan is ongeldig",
            &["source_path", "source_sha256", "destination_path", "output"],
            &[],
        ),
        _ => return None,
    };
    Some(Schema { class, error, fields, lists })
}

#[pyfunction]
pub(super) fn conversation_record<'p>(kind: &str, item: &Obj<'p>, decode: bool) -> PyResult<Obj<'p>> {
    let py = item.py();
    let Some(spec) = schema(kind) else { return fail(py, "unknown conversation record") };
    let d = PyDict::new(py);
    if decode {
        require(item.is_instance_of::<PyDict>(), py, spec.error)?;
    }
    let read = |k: &str| if decode { item.get_item(k) } else { item.getattr(k) };
    let convert = || -> PyResult<Obj<'p>> {
        for &k in spec.fields {
            let v = read(k)?;
            match k {
                "baseline_validation" | "validation_after_edit" | "validation_after_repair"
                    if !v.is_none() || k != "validation_after_repair" =>
                {
                    d.set_item(k, conversation_record("validation", &v, decode)?)?;
                }
                "captured_at" if decode => d.set_item(
                    k,
                    py.import("datetime")?.getattr("datetime")?.call_method1("fromisoformat", (v.str()?,))?,
                )?,
                "captured_at" => d.set_item(k, v.call_method0("isoformat")?)?,
                "passed" if decode => d.set_item(k, v.is(PyBool::new(py, true)))?,
                _ if decode && k != "validation_after_repair" => d.set_item(k, v.str()?)?,
                _ => d.set_item(k, v)?,
            }
        }
        for &(k, sub) in spec.lists {
            let values = read(k)?;
            if decode {
                require(values.is_instance_of::<PyList>(), py, spec.error)?;
            }
            let list = PyList::empty(py);
            for v in values.try_iter()? {
                let v = v?;
                if decode && !v.is_instance_of::<PyDict>() {
                    if matches!(sub, "file" | "assertion") {
                        continue;
                    }
                    if sub == "batch_file" {
                        return fail(py, "bestandsbatchplan bevat ongeldige files");
                    }
                }
                list.append(conversation_record(sub, &v, decode)?)?;
            }
            if decode {
                d.set_item(k, list.to_tuple())?;
            } else {
                d.set_item(k, list)?;
            }
        }
        if !decode {
            if kind == "edit_plan" {
                attrs(&d, item, &["original_sha256", "proposed_sha256"])?;
            }
            if kind == "batch_file" {
                attrs(&d, item, &["output_sha256"])?;
            }
            return Ok(d.into_any());
        }
        let api = match kind {
            "batch" | "batch_file" => "eva.application.file_batches",
            "assertion" | "validation" | "edit_plan" | "edit_result" => "eva.application.validated_edits",
            _ => "eva.application.repository_improvements",
        };
        let result = py.import(api)?.getattr(spec.class)?.call((), Some(&d))?;
        if kind == "edit_plan" {
            require(
                same(item, &result, &["original_sha256", "proposed_sha256"])?,
                py,
                "validated file edit plan hashes differ",
            )?;
        }
        Ok(result)
    };
    checked(py, convert(), spec.error)
}

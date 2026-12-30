//! Build receipts only from durable events. No tool dispatch or writes here.
use super::*;

fn output(py: Python<'_>) -> PyResult<Dict<'_>> {
    let out = PyDict::new(py);
    out.set_item("contract", "EvaConversationActionReceipt/v1")?;
    out.set_item("durable", true)?;
    Ok(out)
}

fn receipt<'p>(d: &Obj<'p>, key: &str, args: &Dict<'p>, out: &Dict<'p>) -> PyResult<Obj<'p>> {
    let api = d.py().import(API)?;
    let call =
        api.call_method1("ConversationActionCall", (d.get_item("action_call_id")?, api.getattr(key)?, args))?;
    api.call_method1("ConversationActionReceipt", (call, out))
}

fn doc_status(event: &Obj<'_>) -> PyResult<Option<&'static str>> {
    Ok(match event.getattr("event_type")?.extract::<&str>()? {
        "DOCUMENT_TASK_STARTED" => Some("started"),
        "DOCUMENT_TASK_CHECKPOINTED" => Some("continued"),
        "DOCUMENT_TASK_COMPLETED" => Some("completed"),
        "DOCUMENT_TASK_RESCOPED" => Some("rescoped"),
        _ => None,
    })
}

#[pyfunction]
pub(super) fn conversation_current_document<'p>(events: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = events.py();
    let mut focus = None;
    for event in events.try_iter()? {
        let event = event?;
        if doc_status(&event)?.is_some() {
            focus = Some(conversation_event(&event)?);
        }
    }
    if let Some(d) = focus {
        if get(&d, "status")?.eq("active")? {
            require(
                has(&d, &["content", "content_sha256", "filename", "status", "task_id", "title"])?,
                py,
                "actieve documenttaak is onvolledig",
            )?;
            return Ok(d);
        }
    }
    Ok(py.None().into_bound(py))
}

fn content_binding<'p>(content: &Obj<'p>) -> PyResult<(Obj<'p>, usize)> {
    let bytes = content.call_method0("encode")?;
    let hash = content.py().import("hashlib")?.call_method1("sha256", (&bytes,))?.call_method0("hexdigest")?;
    Ok((hash, bytes.len()?))
}

fn document<'p>(turn: &Obj<'p>, events: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = turn.py();
    for index in (0..events.len()?).rev() {
        let event = events.get_item(index)?;
        let Some(status) = doc_status(&event)? else { continue };
        let d = conversation_event(&event)?;
        if get(&d, "source_message_id")?.ne(turn.getattr("message_id")?)? {
            continue;
        }
        require(same(&d, turn, SCOPE)?, py, "documenttaakscope verschilt")?;
        require(get(&d, "action_call_id")?.is_instance_of::<PyString>(), py, "documenttaakcall ontbreekt")?;
        require(has(&d, DOCUMENT)?, py, "documenttaakvelden verschillen")?;
        let raw = PyDict::new(py);
        copy(&raw, &d, DOCUMENT)?;
        let args = conversation_arguments("document", &raw)?;
        let (hash, size) = content_binding(&d.get_item("content")?)?;
        require(
            get(&d, "content_sha256")?.eq(&hash)? && get(&d, "utf8_byte_length")?.eq(size)?,
            py,
            "documenttaakbytes verschillen",
        )?;
        let artifact = PyDict::new(py);
        copy(&artifact, &args, &["content", "filename", "title"])?;
        artifact.set_item("content_sha256", hash)?;
        artifact.set_item("utf8_byte_length", size)?;
        artifact.set_item("media_type", "text/markdown")?;
        let out = output(py)?;
        out.set_item("artifact", artifact)?;
        out.set_item("disposition", status)?;
        out.set_item("status", d.get_item("status")?)?;
        out.set_item("task_id", d.get_item("task_id")?.str()?)?;
        return receipt(&d, "_DOCUMENT_TASK_ACTION", &args, &out);
    }
    Ok(py.None().into_bound(py))
}

#[pyfunction]
pub(super) fn conversation_artifact<'p>(event: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = event.py();
    let d = conversation_event(event)?;
    let sources = get(&d, "sources")?;
    require(sources.is_instance_of::<PyList>(), py, "current research sources are malformed")?;
    let api = py.import("eva.application.research")?;
    let build = || -> PyResult<Obj<'p>> {
        let args = PyDict::new(py);
        for k in ["title", "question", "content", "researched_at", "provider"] {
            args.set_item(k, d.get_item(k)?.str()?)?;
        }
        let items = PyList::empty(py);
        for item in sources.try_iter()? {
            let item = item?;
            if item.is_instance_of::<PyDict>() {
                items.append(api.call_method1(
                    "ResearchSource",
                    (item.get_item("title")?.str()?, item.get_item("url")?.str()?),
                )?)?;
            }
        }
        args.set_item("sources", items.to_tuple())?;
        args.set_item("usage", wire(&d, "model_usage", "ConversationModelUsage")?)?;
        api.getattr("ResearchArtifact")?.call((), Some(&args))
    };
    let artifact = checked(py, build(), "current research artifact is malformed")?;
    require(
        artifact.getattr("content_sha256")?.eq(get(&d, "content_sha256")?)?
            && get(&d, "utf8_byte_length")?.eq(artifact.getattr("content")?.call_method0("encode")?.len()?)?
            && get(&d, "media_type")?.eq("text/markdown")?
            && artifact.getattr("sources")?.len()? == sources.len()?,
        py,
        "current research artifact binding differs",
    )?;
    Ok(artifact)
}

fn research<'p>(events: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = events.py();
    let n = events.len()?;
    require(
        n > 0 && events.get_item(0)?.getattr("event_type")?.eq("CURRENT_RESEARCH_ADMITTED")?,
        py,
        "current research event sequence differs",
    )?;
    let d = conversation_event(&events.get_item(0)?)?;
    let raw = get(&d, "arguments")?;
    require(
        raw.is_instance_of::<PyDict>() && get(&d, "action_call_id")?.is_instance_of::<PyString>(),
        py,
        "current research admission is malformed",
    )?;
    let args = conversation_arguments("research", &raw)?;
    let last = events.get_item(n - 1)?;
    let kind = last.getattr("event_type")?;
    let out = output(py)?;
    if kind.eq("RECOVERY_NEEDS_HELP")? {
        out.set_item("status", "needs_help")?;
    } else {
        require(kind.eq("CURRENT_RESEARCH_COMPLETED")?, py, "current research is not complete")?;
        let value = conversation_artifact(&last)?;
        let artifact = PyDict::new(py);
        attrs(
            &artifact,
            &value,
            &["content", "content_sha256", "provider", "question", "researched_at", "title"],
        )?;
        artifact.set_item("media_type", "text/markdown")?;
        artifact.set_item("model_usage", value.getattr("usage")?.call_method0("to_wire")?)?;
        artifact.set_item("sources", project(&value.getattr("sources")?, &["title", "url"])?)?;
        out.set_item("artifact", artifact)?;
        out.set_item("status", "verified")?;
        out.set_item("verification_scope", "research_artifact_only")?;
    }
    receipt(&d, "_CURRENT_RESEARCH_ACTION", &args, &out)
}

fn project<'p>(items: &Obj<'p>, keys: &[&str]) -> PyResult<Bound<'p, PyList>> {
    let rows = PyList::empty(items.py());
    for item in items.try_iter()? {
        let d = PyDict::new(items.py());
        attrs(&d, &item?, keys)?;
        rows.append(d)?;
    }
    Ok(rows)
}

fn correction<'p>(turn: &Obj<'p>, events: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = turn.py();
    require(
        events.len()? == 1 && events.get_item(0)?.getattr("event_type")?.eq("OBSERVATION_IDENTITY_CORRECTED")?,
        py,
        "observation identity correction is malformed",
    )?;
    let d = conversation_event(&events.get_item(0)?)?;
    let binding = turn.getattr("observation_binding")?;
    let key = "_OBSERVATION_IDENTITY_CORRECTION_ACTION";
    require(
        !binding.is_none()
            && get(&d, "action_name")?.eq(py.import(API)?.getattr(key)?)?
            && same(&d, turn, SCOPE)?
            && get(&d, "source_message_id")?.eq(turn.getattr("message_id")?)?,
        py,
        "observation identity correction scope differs",
    )?;
    require(same(&d, &binding, &["binding_sha256"])?, py, "observation identity binding differs")?;
    for k in ["action_call_id", "correction_id", "corrected_name"] {
        require(string(&get(&d, k)?)?, py, "observation identity correction fields differ")?;
    }
    let raw = PyDict::new(py);
    copy(&raw, &d, &["corrected_name"])?;
    let args = conversation_arguments("correction", &raw)?;
    let out = output(py)?;
    attrs(&out, &binding, &["binding_sha256", "observation_id", "subject_region_sha256"])?;
    copy(&out, &args, &["corrected_name"])?;
    copy(&out, &d, &["correction_id"])?;
    out.set_item("status", "recorded")?;
    receipt(&d, key, &args, &out)
}

#[pyfunction]
pub(super) fn conversation_intent<'p>(
    host: &Obj<'p>,
    turn: &Obj<'p>,
    event: &Obj<'p>,
    disposition: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = turn.py();
    require(
        event.getattr("event_type")?.eq("PERSONAL_INTENT_ADOPTED")?,
        py,
        "personal intent event type differs",
    )?;
    let d = conversation_event(event)?;
    let ordinary = get(&d, "adoption_source")?.eq("ordinary_conversation")?;
    let (principal, method) =
        if ordinary { ("source_principal_id", "_native_intent_id") } else { ("principal_id", "_intent_id") };
    require(
        get(&d, "action_name")?.eq(py.import(API)?.getattr("_ACTION")?)?
            && same(&d, turn, &["conversation_id"])?
            && get(&d, "intent_id")?.eq(host.call_method1(method, (turn,))?)?
            && get(&d, "kind")?.eq("personal_interest")?
            && get(&d, principal)?.eq(turn.getattr("principal_id")?)?
            && get(&d, "source_message_id")?.eq(turn.getattr("message_id")?)?,
        py,
        "personal intent replay scope differs",
    )?;
    if ordinary {
        let adopter = host.getattr("_initiative_adopter")?;
        require(!adopter.is_none(), py, "initiative replay authority unavailable")?;
        adopter.call_method1("validate", (turn,))?;
    }
    let raw = PyDict::new(py);
    copy(&raw, &d, PERSONAL)?;
    let args = conversation_arguments("personal", &raw)?;
    require(string(&get(&d, "action_call_id")?)?, py, "personal intent action call is invalid")?;
    let out = output(py)?;
    copy(&out, &args, PERSONAL)?;
    out.set_item("intent_id", d.get_item("intent_id")?.str()?)?;
    out.set_item("disposition", disposition)?;
    out.set_item("state", "active")?;
    receipt(&d, "_ACTION", &args, &out)
}

#[pyfunction]
pub(super) fn conversation_claim<'p>(
    tenant_id: &Obj<'p>,
    installation_id: &Obj<'p>,
    events: &Obj<'p>,
    revision: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = events.py();
    for e in events.try_iter()? {
        let e = e?;
        if e.getattr("event_type")?.ne("PERSONAL_INTENT_ADOPTED")? {
            continue;
        }
        let d = conversation_event(&e)?;
        let kw = PyDict::new(py);
        for k in [
            "conversation_id",
            "intent_id",
            "motivation",
            "next_exploration",
            "principal_id",
            "source_message_id",
            "title",
        ] {
            let v = get(&d, k)?;
            require(string(&v)?, py, "personal exploration intent is malformed")?;
            kw.set_item(if k == "next_exploration" { "question" } else { k }, v.str()?)?;
        }
        kw.set_item("tenant_id", tenant_id)?;
        kw.set_item("installation_id", installation_id)?;
        kw.set_item("thread_id", e.getattr("thread_id")?)?;
        kw.set_item("occurred_at", e.getattr("occurred_at")?.call_method1("strftime", ("%Y-%m-%dT%H:%M:%SZ",))?)?;
        kw.set_item("revision", revision)?;
        kw.set_item("execution_mode", d.call_method1("get", ("execution_mode", "private_prototype"))?.str()?)?;
        kw.set_item("followup_source", get(&d, "followup_source")?)?;
        return py.import(API)?.getattr("PersonalInterestClaim")?.call((), Some(&kw));
    }
    fail(py, "personal exploration lacks adopted intent")
}

fn file_receipt<'p>(kind: &str, turn: &Obj<'p>, events: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = turn.py();
    let n = events.len()?;
    let (action, terminal, msg, scope) = match kind {
        "batch" => (
            "_FILE_BATCH_ACTION",
            "_FILE_BATCH_TERMINAL_EVENTS",
            "bestandsbatchevents verschillen",
            "bestandsbatchresultaat is ongeldig",
        ),
        "edit" => (
            "_VALIDATED_FILE_EDIT_ACTION",
            "_VALIDATED_FILE_EDIT_TERMINAL_EVENTS",
            "validated file edit events differ",
            "validated file edit receipt scope differs",
        ),
        "repository" => (
            "_REPOSITORY_IMPROVEMENT_ACTION",
            "_REPOSITORY_IMPROVEMENT_TERMINAL_EVENTS",
            "repository improvement events differ",
            "repository improvement receipt scope differs",
        ),
        _ => return fail(py, "unknown conversation receipt"),
    };
    let valid = match kind {
        "batch" => n >= 3,
        "edit" => n == 2,
        _ => n == 3 && events.get_item(1)?.getattr("event_type")?.eq("REPOSITORY_IMPROVEMENT_PATCH_PREPARED")?,
    };
    require(valid, py, msg)?;
    let first = events.get_item(0)?;
    let last = events.get_item(n - 1)?;
    let terminal_type = last.getattr("event_type")?;
    require(py.import(API)?.getattr(terminal)?.contains(&terminal_type)?, py, msg)?;
    let d = conversation_event(&first)?;
    let end = conversation_event(&last)?;
    require(
        get(&d, "action_call_id")?.is_instance_of::<PyString>()
            && get(&end, "source_message_id")?.eq(turn.getattr("message_id")?)?,
        py,
        scope,
    )?;
    let out = output(py)?;
    let raw = PyDict::new(py);
    let args = match kind {
        "batch" => {
            require(first.getattr("event_type")?.eq("FILE_BATCH_ADMITTED")?, py, msg)?;
            copy(&raw, &d, BATCH)?;
            let args = conversation_arguments("batch", &raw)?;
            let (status, event, ok, failed) = batch_state(&end)?;
            require(terminal_type.eq(event)?, py, msg)?;
            out.set_item("status", status)?;
            out.set_item("attempt_count", get(&end, "attempt_count")?)?;
            out.set_item("successful_count", ok.len()?)?;
            out.set_item("successful", ok)?;
            out.set_item("failed_count", failed.len()?)?;
            out.set_item("failed", failed)?;
            args
        }
        "edit" => {
            require(first.getattr("event_type")?.eq("VALIDATED_FILE_EDIT_PREPARED")?, py, msg)?;
            let raw = get(&d, "arguments")?;
            require(raw.is_instance_of::<PyDict>(), py, "validated file edit arguments are missing")?;
            let args = conversation_arguments("edit", &raw)?;
            require(get(&end, "target_path")?.eq(raw.get_item("target_path")?)?, py, scope)?;
            let result = conversation_record("edit_result", &end, true)?;
            let committed = result.getattr("status")?.eq("committed")?;
            require(terminal_type.eq("VALIDATED_FILE_EDIT_COMMITTED")? == committed, py, msg)?;
            copy(
                &out,
                &end,
                &[
                    "final_sha256",
                    "original_sha256",
                    "patch_sha256",
                    "proposed_sha256",
                    "status",
                    "target_path",
                    "worktree_after_sha256",
                    "worktree_before_sha256",
                ],
            )?;
            out.set_item("focused_test_after_edit", get(&end, "validation_after_edit")?)?;
            out.set_item("focused_test_after_repair", get(&end, "validation_after_repair")?)?;
            out.set_item("test_manifest_path", raw.get_item("test_manifest_path")?)?;
            out.set_item(
                "unrelated_work_preserved",
                get(&end, "unrelated_before_sha256")?.eq(get(&end, "unrelated_after_sha256")?)?,
            )?;
            args
        }
        _ => {
            let snapshot = conversation_plan(kind, turn, &first)?;
            let prepared = conversation_event(&events.get_item(1)?)?;
            let proposal = conversation_record("proposal", &get(&prepared, "proposal")?, true)?;
            conversation_choice(&snapshot, &proposal, &prepared, turn)?;
            let result = conversation_record("result", &get(&end, "result")?, true)?;
            require(
                result.getattr("selected_check_id")?.eq(proposal.getattr("check_id")?)?
                    && result.getattr("target_path")?.eq(proposal.getattr("target_path")?)?
                    && result.getattr("repository_before_sha256")?.eq(snapshot.getattr("repository_sha256")?)?
                    && terminal_type.eq("REPOSITORY_IMPROVEMENT_COMMITTED")?
                        == result.getattr("status")?.eq("committed")?,
                py,
                scope,
            )?;
            attrs(&raw, &snapshot, &["project_directory"])?;
            attrs(&out, &snapshot, &["project_directory"])?;
            attrs(
                &out,
                &result,
                &[
                    "patch_sha256",
                    "repository_after_sha256",
                    "repository_before_sha256",
                    "selected_check_id",
                    "status",
                    "target_path",
                ],
            )?;
            copy(&out, &end, &["problem", "problem_evidence"])?;
            out.set_item("checks_after", project(&result.getattr("checks_after")?, &["check_id", "passed"])?)?;
            out.set_item(
                "unrelated_work_preserved",
                result.getattr("unrelated_before_sha256")?.eq(result.getattr("unrelated_after_sha256")?)?,
            )?;
            raw
        }
    };
    receipt(&d, action, &args, &out)
}

#[pyfunction]
pub(super) fn conversation_receipt<'p>(kind: &str, turn: &Obj<'p>, events: &Obj<'p>) -> PyResult<Obj<'p>> {
    match kind {
        "document" => document(turn, events),
        "research" => research(events),
        "correction" => correction(turn, events),
        _ => file_receipt(kind, turn, events),
    }
}

#[pyfunction]
pub(crate) fn conversation_checkpoint<'p>(
    host: &Obj<'p>,
    turn: &Obj<'p>,
    call: &Obj<'p>,
    args: &Obj<'p>,
    events: &Obj<'p>,
) -> PyResult<(Dict<'p>, &'static str)> {
    let py = turn.py();
    let current = conversation_current_document(events)?;
    let mode = args.get_item("mode")?;
    let continuing = mode.eq("continue_current")?;
    let replace = mode.eq("replace_current")?;
    require(
        !(continuing || replace) || !current.is_none(),
        py,
        "dit gesprek heeft geen direct actieve documenttaak",
    )?;
    let content = args.get_item("content")?;
    let (hash, size) = content_binding(&content)?;
    let d = PyDict::new(py);
    let id = if continuing {
        require(
            args.get_item("title")?.eq(current.get_item("title")?)?
                && args.get_item("filename")?.eq(current.get_item("filename")?)?,
            py,
            "documentvervolg wijkt af van de direct actieve taak",
        )?;
        require(
            hash.ne(current.get_item("content_sha256")?)?,
            py,
            "documentvervolg bevat geen aantoonbare voortgang",
        )?;
        current.get_item("task_id")?.str()?.into_any()
    } else {
        host.call_method1("_document_task_id", (turn,))?
    };
    let complete = args.get_item("status")?.eq("completed")?;
    if complete {
        conversation_document(&content)?;
    }
    copy(&d, args, DOCUMENT)?;
    attrs(&d, turn, SCOPE)?;
    d.set_item("action_call_id", call.getattr("call_id")?)?;
    d.set_item("action_name", call.getattr("name")?)?;
    d.set_item("content_sha256", hash)?;
    d.set_item("source_message_id", turn.getattr("message_id")?)?;
    d.set_item("task_id", id)?;
    d.set_item("utf8_byte_length", size)?;
    let event = if replace {
        d.set_item("replaces_task_id", current.get_item("task_id")?.str()?)?;
        "DOCUMENT_TASK_RESCOPED"
    } else if complete {
        "DOCUMENT_TASK_COMPLETED"
    } else if continuing {
        "DOCUMENT_TASK_CHECKPOINTED"
    } else {
        "DOCUMENT_TASK_STARTED"
    };
    Ok((d, event))
}

/// A competing adoption may have linked the same intent while this worker
/// waited for a revision. Only a single matching durable link is a replay.
#[pyfunction]
pub(super) fn conversation_link<'p>(
    turn: &Obj<'p>, receipt: &Obj<'p>, history: &Obj<'p>,
) -> PyResult<Option<Dict<'p>>> {
    let py = turn.py();
    let data = PyDict::new(py);
    attrs(&data, turn, &["conversation_id", "message_id", "principal_id"])?;
    data.set_item("action_name", receipt.getattr("call")?.getattr("name")?)?;
    data.set_item("intent_id", receipt.getattr("output")?.get_item("intent_id")?.str()?)?;
    data.set_item("kind", "conversation_action_link")?;
    let mut linked = false;
    for event in history.try_iter()? {
        let event = event?;
        if event.getattr("event_type")?.eq("PERSONAL_INTENT_LINKED")? {
            require(!linked && conversation_event(&event)?.eq(&data)?, py, "conversation action link differs")?;
            linked = true;
        }
    }
    Ok((!linked).then_some(data))
}

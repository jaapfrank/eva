//! Durable action progression. Each transition uses the adapter's own timeline
//! and checks the revision from which the work was started.
use super::super::actions::API;
use super::super::conversation_rules::{
    conversation_batch, conversation_checkpoint, conversation_choice, conversation_plan, conversation_record,
    copy,
};
use super::*;
use pyo3::exceptions::{PyException, PyRuntimeError};

struct Flow<'a, 'p> {
    host: &'a Obj<'p>,
    turn: &'a Obj<'p>,
    timeline: Obj<'p>,
    thread: String,
    operation: Obj<'p>,
}
impl<'a, 'p> Flow<'a, 'p> {
    fn new(host: &'a Obj<'p>, turn: &'a Obj<'p>, route: &str) -> PyResult<Self> {
        let timeline = host.call_method1("_timeline", (turn,))?;
        let thread = host.call_method1(format!("_{route}_thread_id"), (turn,))?.extract()?;
        let operation = host.call_method1(format!("_{route}_operation_id"), (turn,))?;
        Ok(Self { host, turn, timeline, thread, operation })
    }
    fn events(&self) -> PyResult<Obj<'p>> {
        self.timeline.call_method1("events", (&self.thread,))
    }
    fn state(&self) -> PyResult<Obj<'p>> {
        self.timeline.call_method1("load", (&self.thread,))
    }
    fn base(&self, revision: Option<&Obj<'p>>, suffix: &str, at_turn: bool) -> PyResult<Dict<'p>> {
        let py = self.turn.py();
        let k = PyDict::new(py);
        k.set_item("thread_id", &self.thread)?;
        k.set_item("operation_id", &self.operation)?;
        if let Some(state) = revision {
            k.set_item("expected_revision", state.getattr("revision")?)?;
        }
        k.set_item("checkpoint_id", format!("{}:{suffix}", self.thread))?;
        let stamp = if at_turn {
            self.host.call_method1("_timestamp", (self.turn,))?
        } else {
            let api = py.import(API)?;
            let kw = PyDict::new(py);
            kw.set_item("microsecond", 0)?;
            api.getattr("datetime")?.call_method1("now", (api.getattr("UTC")?,))?.call_method(
                "replace",
                (),
                Some(&kw),
            )?
        };
        k.set_item("occurred_at", stamp)?;
        Ok(k)
    }
    fn advance(
        &self,
        state: &Obj<'p>,
        suffix: &str,
        phase: &str,
        status: &str,
        event: &str,
        data: &Obj<'p>,
    ) -> PyResult<()> {
        let k = self.base(Some(state), suffix, false)?;
        k.set_item("phase", phase)?;
        k.set_item("status", status)?;
        k.set_item("event_type", event)?;
        k.set_item("data", data)?;
        self.timeline.call_method("transition", (), Some(&k))?;
        Ok(())
    }
    fn finish_edit(&self, proposal: Option<&Obj<'p>>, result: PyResult<Obj<'p>>) -> PyResult<()> {
        let py = self.turn.py();
        let result = match result {
            Err(e) if e.is_instance_of::<PyRuntimeError>(py) || e.is_instance_of::<PyValueError>(py) => {
                let err = PyErr::from_value(
                    py.import(API)?.call_method1("ConversationConflict", (e.value(py).str()?,))?,
                );
                err.set_cause(py, Some(e));
                return Err(err);
            }
            other => other?,
        };
        let status = result.getattr("status")?.extract::<String>()?;
        let outcome = if status == "committed" { "COMMITTED" } else { "ROLLED_BACK" };
        let (prefix, data) = if let Some(proposal) = proposal {
            let d = PyDict::new(py);
            d.set_item("problem", proposal.getattr("problem")?)?;
            d.set_item("problem_evidence", proposal.getattr("evidence")?)?;
            d.set_item("result", conversation_record("result", &result, false)?)?;
            ("repository_improvement", d)
        } else {
            (
                "validated_file_edit",
                conversation_record("edit_result", &result, false)?.cast_into::<PyDict>()?,
            )
        };
        data.set_item("source_message_id", self.turn.getattr("message_id")?)?;
        self.advance(
            &self.state()?,
            &status,
            &format!("{prefix}_{status}"),
            "completed",
            &format!("{}_{outcome}", prefix.to_uppercase()),
            &data,
        )
    }
    fn repository(&self, events: &Obj<'p>, provider: &Obj<'p>) -> PyResult<()> {
        let py = self.turn.py();
        let model = self.host.getattr("_repository_improvement_model")?;
        let first = events.get_item(0)?;
        require(
            !model.is_none() && first.getattr("event_type")?.eq("REPOSITORY_SNAPSHOT_RECORDED")?,
            py,
            "repository improvement cannot resume",
        )?;
        let snapshot = conversation_plan("repository", self.turn, &first)?;
        let mut events = events.clone();
        let prepared = "REPOSITORY_IMPROVEMENT_PATCH_PREPARED";
        if events.len()? == 1 {
            let proposal = model.call_method1("choose_repository_improvement", (&snapshot,))?;
            let selected = conversation_choice(&snapshot, &proposal, py.None().bind(py), self.turn)?;
            let d = PyDict::new(py);
            d.set_item("problem_evidence_sha256", selected.getattr("evidence_sha256")?)?;
            d.set_item("proposal", conversation_record("proposal", &proposal, false)?)?;
            d.set_item("repository_sha256", snapshot.getattr("repository_sha256")?)?;
            d.set_item("source_message_id", self.turn.getattr("message_id")?)?;
            self.advance(
                &self.state()?,
                "patch-prepared",
                "repository_patch_prepared",
                "active",
                prepared,
                &d,
            )?;
            events = self.events()?;
        }
        if events.len()? == 2 {
            let event = events.get_item(1)?;
            require(event.getattr("event_type")?.eq(prepared)?, py, "repository improvement events differ")?;
            let data = self.host.call_method1("_event_data", (event,))?;
            let proposal = conversation_record("proposal", &get(&data, "proposal")?, true)?;
            conversation_choice(&snapshot, &proposal, &data, self.turn)?;
            self.finish_edit(Some(&proposal), provider.call_method1("apply", (snapshot, &proposal)))?;
        }
        Ok(())
    }
    fn batch(&self, events: &Obj<'p>, provider: &Obj<'p>) -> PyResult<()> {
        let py = self.turn.py();
        let plan = conversation_plan("batch", self.turn, &events.get_item(0)?)?;
        let api = py.import(API)?;
        let max = api.getattr("_FILE_BATCH_MAX_ATTEMPTS")?.extract::<usize>()?;
        let tag = "FILE_BATCH_ATTEMPT_RECORDED";
        let mut count = 0;
        let mut recent = None;
        for event in events.try_iter()? {
            let event = event?;
            if event.getattr("event_type")?.eq(tag)? {
                count += 1;
                recent = Some(event);
            }
        }
        let mut last = recent.map(|e| self.host.call_method1("_event_data", (e,))).transpose()?;
        while count < max {
            if let Some(ref prev) = last {
                if !conversation_batch("retry", prev)?.is_truthy()? {
                    break;
                }
                api.getattr("time")?.call_method1("sleep", (api.getattr("_FILE_BATCH_RETRY_SECONDS")?,))?;
            }
            let data = conversation_batch("attempt", &provider.call_method1("execute", (&plan,))?)?;
            count += 1;
            data.set_item("attempt", count)?;
            data.set_item("source_message_id", self.turn.getattr("message_id")?)?;
            self.advance(
                &self.state()?,
                &format!("attempt:{count}"),
                "file_batch_attempted",
                "active",
                tag,
                &data,
            )?;
            last = Some(self.host.call_method1("_event_data", (self.events()?.get_item(-1)?,))?);
        }
        let Some(last) = last else {
            return fail(py, "bestandsbatch heeft geen uitvoeringspoging");
        };
        let event = conversation_batch("finish", &last)?.extract::<String>()?;
        let data = PyDict::new(py);
        data.set_item("attempt_count", count)?;
        data.set_item("source_message_id", self.turn.getattr("message_id")?)?;
        copy(&data, &last, &["failures", "successes"])?;
        self.advance(&self.state()?, "completed", "file_batch_completed", "completed", &event, &data)
    }
    fn research(&self, events: &Obj<'p>, provider: &Obj<'p>) -> PyResult<()> {
        let py = self.turn.py();
        let api = py.import(API)?;
        let d = self.host.call_method1("_event_data", (events.get_item(0)?,))?;
        require(
            get(&d, "action_name")?.eq(api.getattr("_CURRENT_RESEARCH_ACTION")?)?
                && get(&d, "conversation_id")?.eq(self.turn.getattr("conversation_id")?)?
                && get(&d, "principal_id")?.eq(self.turn.getattr("principal_id")?)?
                && get(&d, "source_message_id")?.eq(self.turn.getattr("message_id")?)?,
            py,
            "current research scope differs",
        )?;
        let raw = get(&d, "arguments")?;
        require(raw.is_instance_of::<PyDict>(), py, "current research admission is malformed")?;
        let args = self.host.call_method1("_validated_research_arguments", (raw,))?;
        let state = self.state()?;
        let status = state.getattr("status")?;
        if status.eq("completed")? || status.eq("needs_help")? {
            return Ok(());
        }
        let kw = PyDict::new(py);
        copy(&kw, &args, &["question", "title"])?;
        kw.set_item(
            "options",
            PyTuple::new(py, args.get_item("options")?.try_iter()?.collect::<PyResult<Vec<_>>>()?)?,
        )?;
        kw.set_item("researched_at", self.turn.getattr("occurred_at")?)?;
        if args.contains("research_mode")? {
            kw.set_item("research_mode", args.get_item("research_mode")?)?;
        }
        let art = match provider.call_method("research_current_options", (), Some(&kw)) {
            Err(e) if e.is_instance_of::<PyException>(py) => {
                let next = state.getattr("revision")?.extract::<u64>()? + 1;
                let k = self.base(Some(&state), &format!("failed:{next}"), false)?;
                k.set_item("error_text", e.value(py).get_type().name()?)?;
                if let Some(usage) = e.value(py).getattr_opt("model_usage")? {
                    if usage.is_instance(&api.getattr("ConversationModelUsage")?)? {
                        k.set_item("model_usage", usage)?;
                    }
                }
                let failed = self.timeline.call_method("record_recovery_failure", (), Some(&k))?;
                if failed.getattr("status")?.eq("needs_help")? {
                    return Ok(());
                }
                return Err(e);
            }
            other => other?,
        };
        let data = PyDict::new(py);
        attrs(&data, &art, &["content", "content_sha256", "provider", "question", "researched_at", "title"])?;
        data.set_item("media_type", "text/markdown")?;
        data.set_item("utf8_byte_length", art.getattr("content")?.call_method0("encode")?.len()?)?;
        data.set_item("model_usage", art.getattr("usage")?.call_method0("to_wire")?)?;
        let sources = PyList::empty(py);
        for source in art.getattr("sources")?.try_iter()? {
            let row = PyDict::new(py);
            attrs(&row, &source?, &["title", "url"])?;
            sources.append(row)?;
        }
        data.set_item("sources", sources)?;
        self.advance(
            &state,
            "completed",
            "research_completed",
            "completed",
            "CURRENT_RESEARCH_COMPLETED",
            &data,
        )
    }
}
#[pyfunction]
pub(super) fn journal_prepared<'p>(
    host: &Obj<'p>,
    turn: &Obj<'p>,
    call: &Obj<'p>,
    mode: &str,
    args: &Obj<'p>,
    record: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = turn.py();
    let (route, checkpoint, event, conflict) = match mode {
        "edit_plan" => ("validated_file_edit", "prepared", "VALIDATED_FILE_EDIT_PREPARED",
            "validated file edit replay differs"),
        "snapshot" => ("repository_improvement", "snapshot", "REPOSITORY_SNAPSHOT_RECORDED",
            "repository improvement replay differs"),
        "batch" => ("file_batch", "admitted", "FILE_BATCH_ADMITTED", "bestandsbatchreplay verschilt"),
        _ => return fail(py, "unknown prepared action"),
    };
    let data = journal_action_data(turn, call, mode, args, record)?;
    let flow = Flow::new(host, turn, route)?;
    let kw = PyDict::new(py);
    kw.set_item("checkpoint", checkpoint)?;
    kw.set_item("event_type", event)?;
    kw.set_item("phase", event.to_ascii_lowercase())?;
    kw.set_item("operation_id", &flow.operation)?;
    kw.set_item("conflict", conflict)?;
    let id = flow.thread.into_pyobject(py)?;
    let events = host.call_method("_admit_action", (&flow.timeline, turn, &id, data), Some(&kw))?;
    super::super::actions::finish_work(host, turn, &flow.timeline, id.as_any(), events, route, true)
}

#[pyfunction]
pub(super) fn journal_progress<'p>(
    host: &Obj<'p>,
    turn: &Obj<'p>,
    events: &Obj<'p>,
    route: &str,
) -> PyResult<()> {
    let py = turn.py();
    let msg = match route {
        "research" => "current research cannot resume",
        "file_batch" => "bestandsbatch kan niet hervatten",
        "validated_file_edit" => "validated file edit cannot resume",
        "repository_improvement" => "repository improvement cannot resume",
        _ => return fail(py, "unknown action route"),
    };
    let provider = host.getattr(format!("_{route}"))?;
    require(!provider.is_none() && events.is_truthy()?, py, msg)?;
    let flow = Flow::new(host, turn, route)?;
    match route {
        "research" => flow.research(events, &provider),
        "file_batch" => flow.batch(events, &provider),
        "validated_file_edit" => {
            let plan = conversation_plan("edit", turn, &events.get_item(0)?)?;
            flow.finish_edit(None, provider.call_method1("execute", (plan,)))
        }
        _ => flow.repository(events, &provider),
    }
}
#[pyfunction]
pub(super) fn journal_document<'p>(host: &Obj<'p>, turn: &Obj<'p>, call: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = turn.py();
    let args = host.call_method1("_validated_document_task_arguments", (call.getattr("arguments")?,))?;
    let flow = Flow::new(host, turn, "document_episode")?;
    let events = flow.events()?;
    let existing = host.call_method1("_document_receipt_for_turn", (turn, &events))?;
    if !existing.is_none() {
        return Ok(existing);
    }
    let (data, event) = conversation_checkpoint(host, turn, call, &args, &events)?;
    let (method, k) = if events.is_truthy()? {
        let state = flow.state()?;
        let next = state.getattr("revision")?.extract::<u64>()? + 1;
        ("transition", flow.base(Some(&state), &next.to_string(), true)?)
    } else {
        require(args.get_item("mode")?.eq("start_new")?, py, "documenttaak kan niet zonder begin hervatten")?;
        ("create_thread", flow.base(None, "1", true)?)
    };
    k.set_item("data", data)?;
    k.set_item("event_type", event)?;
    k.set_item("phase", "document_task_checkpointed")?;
    k.set_item("status", "active")?;
    flow.timeline.call_method(method, (), Some(&k))?;
    let receipt = host.call_method1("_document_receipt_for_turn", (turn, flow.events()?))?;
    require(!receipt.is_none(), py, "documenttaakcheckpoint ontbreekt")?;
    Ok(receipt)
}

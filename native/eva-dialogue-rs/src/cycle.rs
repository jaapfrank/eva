//! The foreground model/tool state machine. Mutable state has a lifetime of
//! one turn. Neither an exception nor a cancellation can switch engines.
use super::{Obj, CANCEL, CONVERSATION};
use super::preparation::{Preparation, actions::*, guidance::conversation_commentary, provider::conversation_generate};
use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyList, PyString, PyTuple};

mod effects;
mod lookup;
mod route;

pub(crate) use route::{timer_question, work_schedule};
use route::RecoveryKind;

struct Cycle<'py> {
    py: Python<'py>,
    ports: Obj<'py>,
    api: Obj<'py>,
    turn: Obj<'py>,
    actions: Obj<'py>,
    review: Obj<'py>,
    voice: Obj<'py>,
    voice_api: Obj<'py>,
    recovery: Obj<'py>,
    receipts: Bound<'py, PyList>,
    completed: Obj<'py>,
    rejected_timer: bool,
    read_candidate: Option<(Obj<'py>, Obj<'py>)>,
    names: Obj<'py>,
    memory: Obj<'py>,
    model_selected_memory: bool,
    search: Option<(usize, Obj<'py>)>,
    spoken_index: Option<usize>,
    repaired: bool,
    prompt: Obj<'py>,
    bridge: bool,
}

struct Decision<'py> {
    model: Obj<'py>,
    prior: Bound<'py, PyList>,
    advice: Obj<'py>,
    measurement: Obj<'py>,
    effort: Obj<'py>,
    contact: bool,
    promote_memory: bool,
    changed: bool,
    repairing: bool,
}

struct Attempt<'py> {
    generated: Obj<'py>,
    guard: Obj<'py>,
    factory: Obj<'py>,
    measurement: Obj<'py>,
    command_result: Obj<'py>,
    explicit: bool,
    alternative: RecoveryKind,
    repairing: bool,
    timer_question: bool,
}

type Step<'py> = PyResult<Option<Obj<'py>>>;

pub(super) fn run<'py>(mut preparation: Preparation<'py>) -> PyResult<Obj<'py>> {
    let py = preparation.py;
    let ports = preparation.ports.clone();
    let mut state = Cycle {
        py,
        api: py.import(CONVERSATION)?.into_any(),
        turn: ports.getattr("turn")?,
        actions: ports.getattr("actions")?,
        review: ports.getattr("review")?,
        voice: ports.getattr("voice")?,
        voice_api: py.import("eva.application.voice_context")?.into_any(),
        recovery: py.import("eva.application.turn_recovery")?.into_any(),
        receipts: ports.getattr("receipts")?.cast_into::<PyList>()?,
        completed: ports.getattr("completed")?,
        rejected_timer: false,
        read_candidate: preparation.read_candidate.take(),
        names: preparation.names.clone(),
        memory: py.None().into_bound(py),
        model_selected_memory: false,
        bridge: false,
        search: None,
        spoken_index: None,
        repaired: false,
        prompt: PyString::new(py, "").into_any(),
        ports,
    };
    state.rejected_timer = !state.completed.is_none() && state.rejected_timer()?;
    // Select the first model and the corresponding memory scope together.
    // The advisor and review run once, before either reader can start.
    let first = state.decide()?;
    let context;
    (state.memory, context) = preparation.prepare_memory(first.contact)?;
    preparation.names = state.names;
    state.bridge = preparation.apply_guidance(&context)?;
    state.names = preparation.names;
    let mut initial = Some(first);
    loop {
        if let Some(reply) = state.silent()? {
            return Ok(reply);
        }
        let reader = state.optional("direct_voice_reply")?;
        let factory = state.optional("reply_guard")?;
        if let Some(reply) = state.preflight(&reader, &factory)? {
            return Ok(reply);
        }
        let decision = match initial.take() {
            Some(first) => first,
            None => state.decide()?,
        };
        let attempt = state.route(factory, decision)?;
        if state.completed.is_none() && state.receipts.is_empty() && state.deferred()? {
            state.model_selected_memory |= attempt.generated
                .getattr_opt("model_selected_memory")?
                .is_some_and(|marker| marker.is(PyBool::new(py, true)));
        }
        let call = attempt.generated.getattr("action_call")?;
        let reply = if attempt.timer_question {
            Some(state.finish(&attempt.generated, &attempt.guard)?)
        } else if call.is_none() {
            state.assess(attempt)?
        } else {
            state.check()?;
            let seen = state.ports.getattr("seen")?;
            let id = call.getattr("call_id")?;
            if seen.contains(&id)? {
                return state.conflict("conversation model reused a completed call ID");
            }
            seen.call_method1("add", (id,))?;
            // A new call supersedes the last receipt, including ephemeral voice and memory calls.
            state.rejected_timer = false;
            if call
                .getattr("name")?
                .eq(state.api.getattr("MEMORY_SEARCH_ACTION")?)?
            {
                state.lookup(&attempt.generated, &call)?;
                None
            } else if state.spoken(&call)? {
                None
            } else {
                state.effect(attempt, &call)?
            }
        };
        if let Some(result) = reply {
            return Ok(result);
        }
    }
}

impl<'py> Cycle<'py> {
    fn none(&self) -> Obj<'py> {
        self.py.None().into_bound(self.py)
    }
    fn optional(&self, key: &str) -> PyResult<Obj<'py>> {
        Ok(self
            .actions
            .getattr_opt(key)?
            .unwrap_or_else(|| self.none()))
    }
    fn conflict<T>(&self, reason: &str) -> PyResult<T> {
        Err(PyErr::from_value(
            self.api.call_method1("ConversationConflict", (reason,))?,
        ))
    }
    fn check(&self) -> PyResult<()> {
        self.ports.call_method0("checkpoint")?;
        self.py.import(CANCEL)?.call_method0("check_cancellation")?;
        Ok(())
    }
    fn tuple(&self) -> PyResult<Bound<'py, PyTuple>> {
        PyTuple::new(self.py, self.receipts.iter())
    }
    // Keep an interim utterance in model history, but never let it substitute
    // for an action or hide the last result from review. Only exclude the
    // actual event this cycle offered to the voice adapter.
    fn review_inputs(&self) -> PyResult<(Obj<'py>, Bound<'py, PyList>)> {
        let Some(index) = self.spoken_index else {
            return Ok((self.completed.clone(), self.receipts.clone()));
        };
        let rows = self.receipts.get_slice(0, self.receipts.len());
        let spoken = rows.get_item(index)?;
        rows.del_item(index)?;
        let completed = if !self.completed.is(&spoken) {
            self.completed.clone()
        } else if let Some((_, search)) = &self.search {
            search.clone()
        } else if !rows.is_empty() {
            rows.get_item(rows.len() - 1)?
        } else {
            self.none()
        };
        Ok((completed, rows))
    }
    fn max_words(&self) -> PyResult<usize> {
        self.ports
            .getattr("runtime")?
            .getattr("_identity")?
            .getattr("maximum_reply_words")?
            .extract()
    }
    fn commentary(&mut self, generated: &Obj<'py>) -> PyResult<()> {
        (self.names, self.bridge) = conversation_commentary(
            &self.ports, generated, self.names.clone(), self.bridge,
        )?;
        Ok(())
    }
    fn silent(&self) -> Step<'py> {
        let silent = self.optional("silent_completion_allowed")?;
        if self
            .api
            .getattr("_SILENT_COMPLETION_SUPPORTED")?
            .call_method0("get")?
            .is_truthy()?
            && self.receipts.len() == 1
            && status(&self.receipts.get_item(0)?)?.eq("verified")?
            && silent.is_callable()
        {
            self.check()?;
            let allowed = silent.call1((&self.turn, self.tuple()?))?;
            if allowed.is_instance_of::<PyBool>() && allowed.is_truthy()? {
                self.check()?;
                return self
                    .ports
                    .call_method1(
                        "emit",
                        (
                            "Opdracht uitgevoerd.",
                            "eva:verified-action",
                            &self.memory,
                            "silent",
                        ),
                    )
                    .map(Some);
            }
        }
        Ok(None)
    }
    fn preflight(&self, reader: &Obj<'py>, factory: &Obj<'py>) -> Step<'py> {
        if self.voice.is_none()
            && !self.receipts.is_empty()
            && name(&self.receipts.get_item(0)?)?.eq("start_digital_work")?
            && self
                .receipts
                .get_item(0)?
                .getattr("output")?
                .contains("independent_slot")?
        {
            let text = super::jobs::continue_group(
                &self.turn,
                &self.receipts,
                &self.actions,
                &self.ports.getattr("checkpoint")?,
            )?;
            let guard = if factory.is_callable() {
                factory.call1((&self.turn, self.tuple()?))?
            } else {
                self.none()
            };
            if guard.is_none() {
                return self.conflict("independent admissions require a publication guard");
            }
            let generated = self.api.call_method1(
                "ConversationModelResult",
                (text, "eva:independent-admissions"),
            )?;
            return self.finish(&generated, &guard).map(Some);
        }
        if !self.voice.is_none() && reader.is_callable() && factory.is_callable() {
            self.ports.call_method0("checkpoint")?;
            let text = reader.call1((&self.turn, self.tuple()?))?;
            if nonempty(&text)? && text.call_method0("split")?.len()? <= self.max_words()? {
                let guard = factory.call1((&self.turn, self.tuple()?))?;
                if !guard.is_none() {
                    let generated = self.api.call_method1(
                        "ConversationModelResult",
                        (text, "eva:verified-public-lookup"),
                    )?;
                    self.api
                        .getattr("_INITIAL_MEMORY_TIMING_LOG")?
                        .call_method1(
                            "info",
                            (
                                "conversation_direct_voice_reply receipt_count=%d",
                                self.receipts.len(),
                            ),
                        )?;
                    return self.finish(&generated, &guard).map(Some);
                }
            }
        }
        Ok(None)
    }
    fn assess(&mut self, attempt: Attempt<'py>) -> Step<'py> {
        let args = PyDict::new(self.py);
        args.set_item(
            "published",
            self.api.call_method0("published_conversation_text_count")?,
        )?;
        let (completed, rows) = self.review_inputs()?;
        let mut assessed = self.review.call_method(
            "assess",
            (
                &attempt.generated,
                &completed,
                &rows,
                &self.names,
            ),
            Some(&args),
        )?;
        if assessed.is_none() {
            self.check()?;
            if self.review.getattr("before_action")?.is_truthy()?
                || (self.review.getattr("promised")?.is_truthy()?
                    && self.review.getattr("promise_source")?.is(&completed))
            {
                let current = if !rows.is_empty() {
                    conversation_continuations(&self.ports, &completed, &mut self.read_candidate)?
                } else {
                    self.none()
                };
                self.names = self.review.call_method1(
                    "revalidated",
                    (&self.names, current, &self.actions, &self.turn),
                )?;
                if !self.names.is_truthy()? {
                    let generated = self
                        .review
                        .call_method1("unavailable", (attempt.generated,))?;
                    return self.finish(&generated, &attempt.guard).map(Some);
                }
            } else {
                self.names = conversation_continuations(&self.ports, &self.completed, &mut self.read_candidate)?;
            }
            return Ok(None);
        }
        if attempt.repairing && !self.completed.is_none() {
            let text = self.api.call_method1(
                "_human_input_rejection_text",
                (
                    self.completed.getattr("call")?,
                    self.completed
                        .getattr("output")?
                        .call_method1("get", ("invalid_fields",))?,
                    &self.prompt,
                    &self.receipts,
                ),
            )?;
            args.clear();
            args.set_item("text", text)?;
            assessed = self.api.call_method("replace", (assessed,), Some(&args))?;
        }
        self.finish(&assessed, &attempt.guard).map(Some)
    }
    fn finish(&self, generated: &Obj<'py>, guard: &Obj<'py>) -> PyResult<Obj<'py>> {
        let text = generated.getattr("text")?;
        if text.is_none() || !text.call_method0("strip")?.is_truthy()? {
            return Err(PyRuntimeError::new_err(
                "conversation model returned an empty reply",
            ));
        }
        let mut out = self.api.call_method1(
            "_bounded_reply_text",
            (text.call_method0("strip")?, self.max_words()?),
        )?;
        if !guard.is_none() {
            if !guard.is_callable() {
                return self.conflict("invalid final action guard");
            }
            out = guard.call1((out,))?;
            if !nonempty(&out)? {
                return self.conflict("invalid final action confirmation");
            }
        }
        self.ports
            .call_method1("emit", (out, generated.getattr("provider")?, &self.memory))
    }
}

fn name<'py>(item: &Obj<'py>) -> PyResult<Obj<'py>> {
    item.getattr("call")?.getattr("name")
}
fn status<'py>(item: &Obj<'py>) -> PyResult<Obj<'py>> {
    item.getattr("output")?.call_method1("get", ("status",))
}
fn nonempty(item: &Obj<'_>) -> PyResult<bool> {
    Ok(item.is_instance_of::<PyString>() && item.call_method0("strip")?.is_truthy()?)
}

//! Admission through the model cycle, with exactly one backend for the turn.
//! The Python adapter owns the context managers and storage/model boundaries.
use super::{Obj, CANCEL, CONVERSATION, INITIATIVE};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyList, PySet, PyTuple};

pub(crate) mod actions;
pub(crate) mod guidance;
pub(crate) mod memory;
pub(crate) mod provider;

const VOICE: &str = "eva.application.voice_context";
const READ: &str = "eva.application.read_alternative";

struct Preparation<'py> {
    py: Python<'py>,
    ports: Obj<'py>,
    runtime: Obj<'py>,
    api: Obj<'py>,
    turn: Obj<'py>,
    guest: bool,
    actions: Obj<'py>,
    initiative: Obj<'py>,
    contact: Obj<'py>,
    voice: Obj<'py>,
    completed: Obj<'py>,
    receipts: Bound<'py, PyList>,
    seen: Bound<'py, PySet>,
    direct: bool,
    names: Obj<'py>,
}

fn conflict<T>(api: &Obj<'_>, message: &str) -> PyResult<T> {
    Err(PyErr::from_value(
        api.call_method1("ConversationConflict", (message,))?,
    ))
}
fn optional<'py>(object: &Obj<'py>, key: &str) -> PyResult<Obj<'py>> {
    Ok(object
        .getattr_opt(key)?
        .unwrap_or_else(|| object.py().None().into_bound(object.py())))
}
fn granted(value: &Obj<'_>) -> PyResult<bool> {
    Ok(value.is_instance_of::<PyBool>() && value.is_truthy()?)
}
fn name<'py>(receipt: &Obj<'py>) -> PyResult<Obj<'py>> {
    receipt.getattr("call")?.getattr("name")
}
fn verified(receipt: &Obj<'_>) -> PyResult<bool> {
    receipt
        .getattr("output")?
        .call_method1("get", ("status",))?
        .eq("verified")
}

#[pyfunction]
pub(crate) fn prepare_conversation<'py>(py: Python<'py>, ports: Obj<'py>) -> PyResult<Obj<'py>> {
    let mut state = Preparation::new(py, ports)?;
    state.recover()?;
    if !state.guest {
        state.voice = py.import(VOICE)?.call_method0("current_voice_context")?;
    }
    if let Some(reply) = state.recovered_reply()? {
        return Ok(reply);
    }
    let preference = optional(&state.contact, "prefers_tool_free_contact")?;
    state.direct = state.receipts.is_empty()
        && state.completed.is_none()
        && state.voice.is_none()
        && preference.is_callable()
        && granted(&preference.call1((&state.turn,))?)?;
    if let Some(reply) = state.reuse()? {
        return Ok(reply);
    }
    state.select_actions()?;
    let context = state.prepare_memory()?;
    state.apply_guidance(&context)?;
    let args = PyDict::new(py);
    args.set_item("private", state.initiative.is_none() && !state.guest)?;
    args.set_item("voice", &state.voice)?;
    let review = py
        .import("eva.application.tool_followthrough")?
        .getattr("ToolReview")?
        .call_method("for_turn", (&state.turn,), Some(&args))?;
    state.ports.setattr("review", review)?;
    state.ports.setattr("voice", &state.voice)?;
    state.ports.setattr("direct", state.direct)?;
    state.ports.setattr("completed", &state.completed)?;
    state.ports.setattr("names", &state.names)?;
    state.ports.setattr("seen", &state.seen)?;
    py.import("eva.application.conversation_cycle")?
        .call_method1("run_model_cycle", (state.ports,))
}

impl<'py> Preparation<'py> {
    fn new(py: Python<'py>, ports: Obj<'py>) -> PyResult<Self> {
        let api = py.import(CONVERSATION)?.into_any();
        let runtime = ports.getattr("runtime")?;
        let turn = ports.getattr("turn")?;
        let guest = api.call_method1("guest_turn", (&turn,))?.is_truthy()?;
        let none = py.None().into_bound(py);
        let empty = PyTuple::empty(py).into_any();
        // Isolate guests before even asking for optional retrieval hints.
        let actions = if guest {
            ports.setattr("recent", &empty)?;
            none.clone()
        } else {
            runtime.getattr("_actions")?
        };
        let hints = optional(&actions, "memory_query_hints")?;
        let hints = if hints.is_callable() {
            api.call_method1("_text_items", (hints.call1((&turn,))?,))?
        } else {
            empty.clone()
        };
        let initiative = py
            .import(INITIATIVE)?
            .call_method1("require_initiative_context", (&turn,))?;
        let contact = if initiative.is_none() {
            runtime.getattr("_contact_model")?
        } else {
            none.clone()
        };
        ports.setattr("guest", guest)?;
        ports.setattr("hints", hints)?;
        ports.setattr("initiative", &initiative)?;
        ports.setattr("contact", &contact)?;
        ports.setattr("actions", &actions)?;
        let receipts = ports.getattr("receipts")?.cast_into::<PyList>()?;
        Ok(Self {
            py,
            ports,
            runtime,
            api,
            turn,
            guest,
            actions,
            initiative,
            contact,
            voice: none.clone(),
            completed: none,
            receipts,
            seen: PySet::empty(py)?,
            direct: false,
            names: empty,
        })
    }
    fn checkpoint(&self) -> PyResult<()> {
        self.ports.call_method0("checkpoint")?;
        self.py.import(CANCEL)?.call_method0("check_cancellation")?;
        Ok(())
    }
    fn recovered_reply(&self) -> PyResult<Option<Obj<'py>>> {
        if !self.voice.is_none() || !self.initiative.is_none() {
            return Ok(None);
        }
        let text = self
            .py
            .import("eva.application.turn_recovery")?
            .call_method1(
                "recovered_admission",
                (
                    &self.turn,
                    &self.receipts,
                    &self.actions,
                    self.runtime
                        .getattr("_identity")?
                        .getattr("maximum_reply_words")?,
                    self.ports.getattr("checkpoint")?,
                ),
            )?;
        if !text.is_truthy()? {
            return Ok(None);
        }
        self.api
            .call_method1(
                "GroundedReply",
                (
                    self.turn.getattr("conversation_id")?,
                    self.turn.getattr("message_id")?,
                    text,
                    PyTuple::empty(self.py),
                    self.turn.getattr("occurred_at")?,
                    "eva:recovered-admission",
                    self.ports.call_method0("total_usage")?,
                ),
            )
            .map(Some)
    }
    fn reuse(&mut self) -> PyResult<Option<Obj<'py>>> {
        let reuse = optional(&self.actions, "reuse_verified_action")?;
        if !self
            .api
            .getattr("_SILENT_COMPLETION_SUPPORTED")?
            .call_method0("get")?
            .is_truthy()?
            || !self.receipts.is_empty()
            || self.direct
            || !reuse.is_callable()
            || !self.initiative.is_none()
            || !self
                .ports
                .call_method0("total_usage")?
                .getattr("measurement")?
                .eq("unmeasured")?
        {
            return Ok(None);
        }
        self.checkpoint()?;
        let start = self.api.call_method0("monotonic")?.extract::<f64>()?;
        let reused = reuse.call1((&self.turn,))?;
        let elapsed = ((self.api.call_method0("monotonic")?.extract::<f64>()? - start) * 1000.0)
            .round_ties_even() as u64;
        self.checkpoint()?;
        if reused.is_none() {
            return Ok(None);
        }
        self.accept(reused, "reused action returned an invalid receipt")?;
        if !self.voice.is_none() {
            let event = PyDict::new(self.py);
            event.set_item("type", "action_finished")?;
            event.set_item("name", name(&self.completed)?)?;
            event.set_item(
                "status",
                self.completed
                    .getattr("output")?
                    .call_method1("get", ("status", "unknown"))?,
            )?;
            self.voice.call_method1("event", (event,))?;
        }
        self.api.getattr("action_timing")?.call_method1(
            "completed",
            (
                self.api.getattr("_INITIAL_MEMORY_TIMING_LOG")?,
                &self.turn,
                &self.completed,
                1,
                elapsed,
            ),
        )?;
        let eligible = optional(&self.actions, "silent_completion_allowed")?;
        if !verified(&self.completed)?
            || !eligible.is_callable()
            || !granted(
                &eligible.call1((&self.turn, PyTuple::new(self.py, self.receipts.iter())?))?,
            )?
        {
            return Ok(None);
        }
        self.checkpoint()?;
        let args = PyDict::new(self.py);
        for key in [
            "model_attempts",
            "tool_calls",
            "input_tokens",
            "output_tokens",
        ] {
            args.set_item(key, 0)?;
        }
        let usage =
            self.api
                .getattr("ConversationModelUsage")?
                .call_method("measured", (), Some(&args))?;
        args.clear();
        args.set_item("response_mode", "silent")?;
        self.api
            .call_method(
                "GroundedReply",
                (
                    self.turn.getattr("conversation_id")?,
                    self.turn.getattr("message_id")?,
                    "Opdracht uitgevoerd.",
                    PyTuple::empty(self.py),
                    self.turn.getattr("occurred_at")?,
                    "eva:verified-reuse",
                    usage,
                ),
                Some(&args),
            )
            .map(Some)
    }
}

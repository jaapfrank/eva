//! Durable conversation checks. Database sessions, locks, transactions and
//! asynchronous provider calls remain in the scoped adapters.
use super::{
    actions::unavailable as fail,
    chain_checks::{absent, digest, hex, integer, json, same},
    conversation_rules::{attrs, get, has, require, string, Dict},
    Obj, CONVERSATION,
};
use pyo3::{
    exceptions::{PyKeyError, PyTypeError, PyValueError},
    prelude::*,
    types::{PyBool, PyDict, PyInt, PyList, PyString, PyTuple},
};
mod advance;
mod contracts;
mod effect;
mod exchange;
use exchange::*;
mod external;
use advance::*;
use effect::*;
mod projection;
use projection::*;
mod flow;
mod ledger;
mod routes;
use flow::*;
pub(crate) use routes::pending_providers;
use routes::*;
mod durable;
use contracts::*;
use durable::*;
use external::*;
use ledger::*;

const TOOLS: &str = "eva.adapters.postgres.external_conversation_tools";
const LEDGER: &str = "eva.adapters.postgres.action_chain_ledger";
fn yes(v: &Obj<'_>) -> bool {
    v.is(PyBool::new(v.py(), true))
}
fn kind(v: &Obj<'_>, name: &str) -> PyResult<bool> {
    v.is_instance(&v.py().import(CONVERSATION)?.getattr(name)?)
}
fn value(ok: bool, msg: &'static str) -> PyResult<()> {
    if ok {
        Ok(())
    } else {
        Err(PyValueError::new_err(msg))
    }
}
fn sha(s: &str) -> bool {
    s.len() == 64 && s.bytes().all(|b| b.is_ascii_digit() || matches!(b, b'a'..=b'f'))
}
fn step(index: &Obj<'_>) -> PyResult<()> {
    value(
        index.is_exact_instance_of::<PyInt>() && index.ge(0)?,
        "external tool step index must be a nonnegative integer",
    )
}
fn no_flags(d: &Obj<'_>) -> PyResult<bool> {
    Ok(!d.contains("resumed_read")? && !d.contains("verification_conflict")?)
}
fn reserved(name: &str) -> bool {
    matches!(name, "status" | "contract" | "durable" | "proof")
}
fn observation_key(key: &Obj<'_>, out: &Obj<'_>) -> PyResult<bool> {
    Ok(key.is_instance_of::<PyString>()
        && key.len()? <= 80
        && key.call_method0("isidentifier")?.is_truthy()?
        && !out.contains(key)?
        && !reserved(key.extract::<&str>()?))
}
fn fields(d: &Obj<'_>, keys: &[&str]) -> PyResult<bool> {
    Ok(d.is_instance_of::<PyDict>() && d.len()? == keys.len() && has(d, keys)?)
}
fn timestamp<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
    value.py().import("eva.contracts.timestamps")?.call_method1("parse_utc_timestamp", (value,))
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(journal_accepted, m)?)?;
    m.add_function(wrap_pyfunction!(journal_action_data, m)?)?;
    m.add_function(wrap_pyfunction!(journal_action_id, m)?)?;
    m.add_function(wrap_pyfunction!(journal_admission, m)?)?;
    m.add_function(wrap_pyfunction!(journal_advances, m)?)?;
    m.add_function(wrap_pyfunction!(journal_archive, m)?)?;
    m.add_function(wrap_pyfunction!(journal_attempt, m)?)?;
    m.add_function(wrap_pyfunction!(journal_attention, m)?)?;
    m.add_function(wrap_pyfunction!(journal_bound, m)?)?;
    m.add_function(wrap_pyfunction!(journal_cancel_context, m)?)?;
    m.add_function(wrap_pyfunction!(journal_cancel_history, m)?)?;
    m.add_function(wrap_pyfunction!(journal_cancelled, m)?)?;
    m.add_function(wrap_pyfunction!(journal_chain_read, m)?)?;
    m.add_function(wrap_pyfunction!(journal_context, m)?)?;
    m.add_function(wrap_pyfunction!(journal_current, m)?)?;
    m.add_function(wrap_pyfunction!(journal_document, m)?)?;
    m.add_function(wrap_pyfunction!(journal_effect_completion, m)?)?;
    m.add_function(wrap_pyfunction!(journal_effect_context, m)?)?;
    m.add_function(wrap_pyfunction!(journal_effect_evidence, m)?)?;
    m.add_function(wrap_pyfunction!(journal_effect_history, m)?)?;
    m.add_function(wrap_pyfunction!(journal_effect_state, m)?)?;
    m.add_function(wrap_pyfunction!(journal_effect_terminal, m)?)?;
    m.add_function(wrap_pyfunction!(journal_effect_verified, m)?)?;
    m.add_function(wrap_pyfunction!(journal_exchange, m)?)?;
    m.add_function(wrap_pyfunction!(journal_exploration, m)?)?;
    m.add_function(wrap_pyfunction!(journal_first, m)?)?;
    m.add_function(wrap_pyfunction!(journal_guards, m)?)?;
    m.add_function(wrap_pyfunction!(journal_guidance, m)?)?;
    m.add_function(wrap_pyfunction!(journal_history, m)?)?;
    m.add_function(wrap_pyfunction!(journal_hook, m)?)?;
    m.add_function(wrap_pyfunction!(journal_identity, m)?)?;
    m.add_function(wrap_pyfunction!(journal_ingress, m)?)?;
    m.add_function(wrap_pyfunction!(journal_insert, m)?)?;
    m.add_function(wrap_pyfunction!(journal_limit, m)?)?;
    m.add_function(wrap_pyfunction!(journal_memory, m)?)?;
    m.add_function(wrap_pyfunction!(journal_model_memory, m)?)?;
    m.add_function(wrap_pyfunction!(journal_origin, m)?)?;
    m.add_function(wrap_pyfunction!(journal_pending, m)?)?;
    m.add_function(wrap_pyfunction!(journal_permit, m)?)?;
    m.add_function(wrap_pyfunction!(journal_physical, m)?)?;
    m.add_function(wrap_pyfunction!(journal_plan, m)?)?;
    m.add_function(wrap_pyfunction!(journal_progress, m)?)?;
    m.add_function(wrap_pyfunction!(journal_projection, m)?)?;
    m.add_function(wrap_pyfunction!(journal_read_authority, m)?)?;
    m.add_function(wrap_pyfunction!(journal_read_dispatch, m)?)?;
    m.add_function(wrap_pyfunction!(journal_read_evidence, m)?)?;
    m.add_function(wrap_pyfunction!(journal_read_intent, m)?)?;
    m.add_function(wrap_pyfunction!(journal_read_observation, m)?)?;
    m.add_function(wrap_pyfunction!(journal_read_prepared, m)?)?;
    m.add_function(wrap_pyfunction!(journal_read_stage, m)?)?;
    m.add_function(wrap_pyfunction!(journal_read_terminal, m)?)?;
    m.add_function(wrap_pyfunction!(journal_receipt, m)?)?;
    m.add_function(wrap_pyfunction!(journal_redact, m)?)?;
    m.add_function(wrap_pyfunction!(journal_reply_replay, m)?)?;
    m.add_function(wrap_pyfunction!(journal_request, m)?)?;
    m.add_function(wrap_pyfunction!(journal_result, m)?)?;
    m.add_function(wrap_pyfunction!(journal_resume, m)?)?;
    m.add_function(wrap_pyfunction!(journal_retained, m)?)?;
    m.add_function(wrap_pyfunction!(journal_retention, m)?)?;
    m.add_function(wrap_pyfunction!(journal_reusable, m)?)?;
    m.add_function(wrap_pyfunction!(journal_search, m)?)?;
    m.add_function(wrap_pyfunction!(journal_selection, m)?)?;
    m.add_function(wrap_pyfunction!(journal_server, m)?)?;
    m.add_function(wrap_pyfunction!(journal_step, m)?)?;
    m.add_function(wrap_pyfunction!(journal_targets, m)?)?;
    m.add_function(wrap_pyfunction!(journal_totals, m)?)?;
    m.add_function(wrap_pyfunction!(journal_transition, m)?)?;
    m.add_function(wrap_pyfunction!(journal_validate, m)?)?;
    m.add_function(wrap_pyfunction!(journal_wire, m)?)?;
    Ok(())
}

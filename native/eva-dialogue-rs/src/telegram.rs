//! Telegram control commands. Resolve only the server-side binding; no prior
//! answer is reused before the appropriate admission checks have run.
use super::Obj;
use pyo3::exceptions::{PyOSError, PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyDict;

fn admit<'py>(runtime: &Obj<'py>, turn: &Obj<'py>) -> PyResult<(Obj<'py>, Obj<'py>)> {
    let journal = runtime.call_method1("_journal", (turn,))?;
    journal.call_method1("admit", (turn,))?;
    let committed = journal.call_method1("committed_reply", (turn,))?;
    Ok((journal, committed))
}

#[pyfunction]
pub(super) fn respond_telegram_delegated_work<'py>(
    py: Python<'py>,
    runtime: &Obj<'py>,
    turn: &Obj<'py>,
    telegram_user_id: &Obj<'py>,
    chat_id: &Obj<'py>,
) -> PyResult<Option<Obj<'py>>> {
    if let Some(verification) = runtime
        .getattr_opt("_voice_identity")?
        .filter(|v| !v.is_none())
    {
        let re = py.import("re")?;
        if !re
            .call_method1(
                "fullmatch",
                (
                    r"(?:/stem|stem)\s+(ja|nee)\s+([A-F0-9]{10})",
                    turn.getattr("text")?.call_method0("strip")?,
                    re.getattr("I")?,
                ),
            )?
            .is_none()
        {
            let (journal, committed) = admit(runtime, turn)?;
            if !committed.is_none() {
                return Ok(Some(committed));
            }
            let reply =
                verification.call_method1("confirm_message", (turn, telegram_user_id, chat_id))?;
            return journal
                .call_method1("commit_reply", (turn, reply))
                .map(Some);
        }
    }
    let commands = runtime.getattr("_delegated_work_commands")?;
    if commands.is_none()
        || !turn
            .getattr("audience")?
            .getattr("kind")?
            .eq("private_person")?
    {
        return Ok(None);
    }
    let load_bindings = || {
        let loader = runtime.getattr("_telegram_principal_bindings_loader")?;
        if loader.is_none() {
            runtime.getattr("_telegram_principal_bindings")
        } else {
            loader.call0()
        }
    };
    let bindings = match load_bindings() {
        Ok(b) => b,
        Err(e)
            if e.is_instance_of::<PyOSError>(py)
                || e.is_instance_of::<PyValueError>(py)
                || e.is_instance_of::<PyRuntimeError>(py) =>
        {
            return Ok(None)
        }
        Err(e) => return Err(e),
    };
    if bindings.is_none() {
        return Ok(None);
    }
    let principal = bindings.call_method1("resolve", (telegram_user_id, chat_id))?;
    let binding = bindings.call_method1("resolve_binding_id", (telegram_user_id, chat_id))?;
    if principal.is_none() || binding.is_none() {
        return Ok(None);
    }
    let args = PyDict::new(py);
    args.set_item("principal_binding_id", &binding)?;
    // Prepare only the route. Read the current source after admission and
    // after replay detection, never hold a private answer across admission.
    let prepared = commands.call_method("prepare", (turn,), Some(&args))?;
    if prepared.is_none() {
        return Ok(None);
    }
    commands.call_method1("validate_authority", (turn,))?;
    let (journal, committed) = admit(runtime, turn)?;
    // Admission may block. Do not release a saved reply or run the command
    // if either the Telegram grant or the stored owner authority changed.
    let current = load_bindings()?;
    if current.is_none()
        || current
            .call_method1("resolve", (telegram_user_id, chat_id))?
            .ne(&principal)?
        || current
            .call_method1("resolve_binding_id", (telegram_user_id, chat_id))?
            .ne(&binding)?
    {
        return Err(PyRuntimeError::new_err(
            "delegated owner binding changed during admission",
        ));
    }
    commands.call_method1("validate_authority", (turn,))?;
    if !committed.is_none() {
        return Ok(Some(committed));
    }
    let reply = prepared.call0()?;
    if reply.is_none() {
        // A syntactic status question without a unique source belongs to
        // ordinary conversation. The journal admits the same ID idempotently.
        return Ok(None);
    }
    journal
        .call_method1("commit_reply", (turn, reply))
        .map(Some)
}

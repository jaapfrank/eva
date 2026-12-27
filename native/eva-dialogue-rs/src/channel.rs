//! Server-owned identities. Never accept a dashboard principal or an existing
//! guest conversation identifier from a client.
use super::Obj;
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyString};
const BOOT: &str = "eva.bootstrap.runtime";

fn scope(runtime: &Obj<'_>, owner: bool, action: &str) -> PyResult<()> {
    for name in [
        "_runtime_tenant_id",
        "_runtime_installation_id",
        "_dashboard_owner_principal_id",
        "_dashboard_principal_binding_id",
    ]
    .into_iter()
    .take(if owner { 4 } else { 2 })
    {
        if runtime.getattr(name)?.is_none() {
            return Err(PyRuntimeError::new_err(format!("{action} is unavailable")));
        }
    }
    Ok(())
}

fn checked_text<'py>(text: &Obj<'py>, source: &str) -> PyResult<Obj<'py>> {
    if text.is_instance_of::<PyString>() && text.extract::<String>()?.len() <= 4096 {
        let clean = text.call_method0("strip")?;
        if clean.is_truthy()? {
            return Ok(clean);
        }
    }
    Err(PyValueError::new_err(format!(
        "{source} conversation text is invalid"
    )))
}

fn now(py: Python<'_>) -> PyResult<Obj<'_>> {
    let clock = py.import(BOOT)?;
    let args = PyDict::new(py);
    args.set_item("tz", clock.getattr("UTC")?)?;
    let time = clock
        .getattr("datetime")?
        .call_method("now", (), Some(&args))?;
    args.clear();
    args.set_item("microsecond", 0)?;
    time.call_method("replace", (), Some(&args))
}

fn id(py: Python<'_>, prefix: &str) -> PyResult<String> {
    Ok(format!(
        "{prefix}:{}",
        py.import(BOOT)?.call_method0("uuid4")?.str()?
    ))
}

fn turn<'py>(
    runtime: &Obj<'py>,
    person: &str,
    thread: &str,
    message: &str,
    text: Obj<'py>,
) -> PyResult<Obj<'py>> {
    let py = runtime.py();
    let stamp = now(py)?.call_method1("strftime", ("%Y-%m-%dT%H:%M:%SZ",))?;
    py.import(BOOT)?.getattr("ConversationTurn")?.call_method1(
        "private",
        (
            runtime.getattr("_runtime_tenant_id")?,
            runtime.getattr("_runtime_installation_id")?,
            person,
            thread,
            message,
            text,
            stamp,
        ),
    )
}

fn room_member(raw: &str) -> (String, String) {
    // Match canonical UUIDs only. Legacy non-UUID IDs stay in a disjoint namespace.
    if raw.len() == 36
        && raw.bytes().enumerate().all(|(i, b)| {
            if matches!(i, 8 | 13 | 18 | 23) {
                b == b'-'
            } else {
                b.is_ascii_hexdigit()
            }
        })
    {
        return (raw.to_owned(), format!("voice:room:{raw}"));
    }
    let mut slug = String::new();
    let mut separator = false;
    for b in raw.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-') {
            if separator {
                slug.push('-');
            }
            separator = false;
            slug.push(char::from(b));
        } else {
            separator = true;
        }
    }
    let mut slug = slug.trim_matches(['.', '_', '-']);
    if slug.is_empty() {
        slug = "member";
    }
    let slug = &slug[..slug.len().min(64)];
    (
        format!("household-member:{slug}"),
        format!("household:member:{slug}"),
    )
}

#[pyfunction]
pub(super) fn build_shared_room_turn<'py>(
    py: Python<'py>,
    runtime: &Obj<'py>,
    text: &Obj<'py>,
    audience_mode: &Obj<'py>,
    member_id: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    scope(runtime, false, "shared room conversation")?;
    let text = checked_text(text, "shared room")?;
    if audience_mode.eq("guest")? {
        return turn(
            runtime,
            "guest-room-visitor",
            &id(py, "household:guest")?,
            &id(py, "guest")?,
            text,
        );
    }
    if !audience_mode.eq("household_member")? {
        return Err(PyValueError::new_err(
            "shared room audience mode is invalid",
        ));
    }
    let raw = if member_id.is_truthy()? {
        member_id
            .call_method0("strip")?
            .call_method0("lower")?
            .extract::<String>()?
    } else {
        String::new()
    };
    let (person, thread) = room_member(&raw);
    turn(runtime, &person, &thread, &id(py, "room")?, text)
}

#[pyfunction]
pub(super) fn shared_room_turn<'py>(
    py: Python<'py>,
    runtime: &Obj<'py>,
    text: &Obj<'py>,
    audience_mode: &Obj<'py>,
    member_id: &Obj<'py>,
) -> PyResult<(Obj<'py>, Obj<'py>)> {
    let args = PyDict::new(py);
    args.set_item("audience_mode", audience_mode)?;
    args.set_item("member_id", member_id)?;
    let current = runtime.call_method("build_shared_room_turn", (text,), Some(&args))?;
    let reply = runtime.call_method1("respond", (&current,))?;
    Ok((current, reply))
}

fn owner(runtime: &Obj<'_>) -> PyResult<(String, String)> {
    Ok((
        runtime
            .getattr("_dashboard_owner_principal_id")?
            .str()?
            .to_string(),
        format!(
            "dashboard:{}",
            runtime.getattr("_dashboard_principal_binding_id")?.str()?
        ),
    ))
}

#[pyfunction]
pub(super) fn dashboard_turn<'py>(
    py: Python<'py>,
    runtime: &Obj<'py>,
    text: &Obj<'py>,
) -> PyResult<(Obj<'py>, Obj<'py>)> {
    scope(runtime, true, "owner conversation")?;
    let text = checked_text(text, "owner")?;
    let (person, thread) = owner(runtime)?;
    let current = turn(runtime, &person, &thread, &id(py, "dashboard")?, text)?;
    let reply = runtime.call_method1("respond", (&current,))?;
    Ok((current, reply))
}

#[pyfunction]
pub(super) fn dashboard_stop_conversation<'py>(
    py: Python<'py>,
    runtime: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    scope(runtime, true, "owner conversation stop")?;
    let boot = py.import(BOOT)?;
    let timeline = boot.call_method1(
        "external_timeline_scope",
        (
            runtime.getattr("_runtime_tenant_id")?,
            runtime.getattr("_runtime_installation_id")?,
            "conversation stop scope is required",
        ),
    )?;
    let journal = boot.call_method1(
        "PostgresConversationJournal",
        (runtime.getattr("_engine")?, timeline),
    )?;
    let (person, thread) = owner(runtime)?;
    let args = PyDict::new(py);
    args.set_item("principal_id", person)?;
    args.set_item("conversation_id", thread)?;
    journal.call_method("request_conversation_stop", (), Some(&args))
}

#[pyfunction]
pub(super) fn dashboard_erase_conversation_message<'py>(
    py: Python<'py>,
    runtime: &Obj<'py>,
    message_id: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    scope(runtime, true, "owner conversation erasure")?;
    let invalid = || PyValueError::new_err("owner conversation message is invalid");
    if !message_id.is_instance_of::<PyString>() {
        return Err(invalid());
    }
    let message = message_id.extract::<String>()?;
    let suffix = message.strip_prefix("dashboard:").ok_or_else(invalid)?;
    if let Err(e) = py.import(BOOT)?.call_method1("UUID", (suffix,)) {
        if !e.is_instance_of::<PyValueError>(py) {
            return Err(e);
        }
        let error = invalid();
        error.set_cause(py, Some(e));
        return Err(error);
    }
    let (person, thread) = owner(runtime)?;
    let args = PyDict::new(py);
    args.set_item("principal_id", person)?;
    args.set_item("document_id", format!("{thread}:exchange:{message}"))?;
    args.set_item("source_message_id", message_id)?;
    args.set_item("now", now(py)?)?;
    runtime
        .getattr("_cold_path")?
        .call_method("erase_document", (), Some(&args))
}

#[pyfunction]
pub(super) fn request_turn_stop<'py>(
    py: Python<'py>,
    runtime: &Obj<'py>,
    turn: &Obj<'py>,
    request_message_id: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    runtime.call_method1("admit_turn_audience", (turn,))?;
    let args = PyDict::new(py);
    args.set_item("request_message_id", request_message_id)?;
    runtime.call_method1("_journal", (turn,))?.call_method(
        "request_turn_stop",
        (turn,),
        Some(&args),
    )
}

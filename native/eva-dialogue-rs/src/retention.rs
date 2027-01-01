//! Semantic retention after durable reply. Only the user's evidence can
//! become direct_user content. Model output never enters this document.
use super::{Obj, CONVERSATION};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyString};

fn conflict(py: Python<'_>, message: &'static str) -> PyResult<()> {
    Err(PyErr::from_value(
        py.import(CONVERSATION)?
            .call_method1("ConversationConflict", (message,))?,
    ))
}

#[pyfunction]
pub(super) fn after_response(
    py: Python<'_>,
    runtime: &Obj<'_>,
    turn: &Obj<'_>,
    reply: &Obj<'_>,
) -> PyResult<()> {
    let thread = turn.getattr("conversation_id")?.extract::<String>()?;
    if thread.starts_with("initiative-task:")
        || super::authority::guest_turn(turn)?
    {
        return Ok(());
    }
    let audience = turn.getattr("audience")?;
    let kind = audience.getattr("kind")?.extract::<String>()?;
    if kind == "household" {
        runtime.call_method1("admit_turn_audience", (turn,))?;
    }
    let pending = runtime
        .getattr_opt("_conversation_actions")?
        .filter(|a| !a.is_none())
        .map(|a| a.call_method1("pending", (turn,)))
        .transpose()?
        .filter(|action| !action.is_none());
    let message = turn.getattr("message_id")?.extract::<String>()?;
    let correction = match pending {
        Some(action)
            if action
                .getattr("call")?
                .getattr("name")?
                .eq("record_observation_identity_correction")? =>
        {
            Some(action)
        }
        _ => None,
    };
    let project = turn.getattr("project_id")?;
    let (document_id, content, evidence, privacy, mode) = if let Some(action) = correction {
        let binding = turn.getattr("observation_binding")?;
        if binding.is_none() {
            return conflict(
                py,
                "durable identity correction lacks its observation binding",
            );
        }
        let name = action
            .getattr("output")?
            .call_method1("get", ("corrected_name",))?;
        if !name.is_instance_of::<PyString>() || !name.is_truthy()? {
            return conflict(py, "durable identity correction lacks its corrected name");
        }
        let text=format!(concat!("Expliciete, door de gebruiker gegeven identiteitscorrectie bij ",
             "fotowaarneming {}, media_sha256 {}, subject_region_sha256 {}: de persoon in exact deze gebonden ",
             "onderwerpregio is {}. Generaliseer dit niet naar andere foto's of onderwerpregio's."),
             binding.getattr("observation_id")?.str()?,binding.getattr("media_sha256")?.str()?,
             binding.getattr("subject_region_sha256")?.str()?,name.str()?);
        (
            format!("{thread}:observation-identity:{message}"),
            text,
            format!(
                "observation-binding:{}",
                binding.getattr("binding_sha256")?.str()?
            ),
            "confidential",
            "immediate",
        )
    } else {
        let evidence = if matches!(kind.as_str(), "telegram_group" | "household") {
            format!("{thread}:evidence:{message}")
        } else {
            format!("conversation-reply:{message}")
        };
        let dream = kind == "private_person"
            && project.is_none()
            && !reply.getattr("provider")?.eq("owner-memory-controls")?;
        (
            format!("{thread}:exchange:{message}"),
            format!("Gebruiker (directe bron): {}", turn.getattr("text")?.str()?),
            evidence,
            "internal",
            if dream { "dream" } else { "immediate" },
        )
    };
    let args = PyDict::new(py);
    for key in [
        "tenant_id",
        "installation_id",
        "principal_id",
        "conversation_id",
        "occurred_at",
    ] {
        args.set_item(key, turn.getattr(key)?)?;
    }
    args.set_item("document_id", &document_id)?;
    args.set_item("content", content)?;
    args.set_item("source_ref", message)?;
    args.set_item("evidence_ref", evidence)?;
    args.set_item("privacy_class", privacy)?;
    args.set_item("trust", "direct_user")?;
    args.set_item("audience", audience)?;
    args.set_item("project_id", project)?;
    args.set_item("retention_mode", mode)?;
    let document = py.import("eva.application.memory")?.call_method(
        "ConversationMemoryDocument",
        (),
        Some(&args),
    )?;
    // The outbox admission owns the durable write. A subsequent journal
    // failure must not submit another copy or promote a refusal to success.
    let admission = runtime
        .getattr("_cold_path")?
        .call_method1("submit", (document,))?;
    let journal = runtime.call_method1("_journal", (turn,))?;
    let info = PyDict::new(py);
    info.set_item("operation_document_id", document_id)?;
    let mut event = "memory_queued";
    if let Some(admitted) = admission.getattr_opt("admitted")?.filter(|a| !a.is_none()) {
        if !admitted.is_instance_of::<PyBool>() {
            return conflict(py, "memory storage budget decision is invalid");
        }
        if !admitted.is_truthy()? {
            let Some(reason) = admission
                .getattr_opt("reason")?
                .filter(|r| r.is_instance_of::<PyString>())
            else {
                return conflict(py, "memory storage budget returned an invalid refusal");
            };
            if !reason.is_truthy()? {
                return conflict(py, "memory storage budget returned an invalid refusal");
            }
            info.set_item("reason", reason)?;
            event = "memory_skipped";
        }
    }
    let state = journal.call_method1("load", (turn,))?;
    journal.call_method(event, (turn, state), Some(&info))?;
    Ok(())
}

mod status;
mod private;
mod context;
pub(crate) use context::retention_presence;
mod learning;
mod recall;
pub(crate) use recall::append_recalled;
mod audience;
pub(crate) use audience::retention_audience_wire;
mod documents;
mod audit;
mod worker;
mod projection;
mod outbox;

pub(super) fn register(m: &Bound<'_,PyModule>) -> PyResult<()> {
    status::register(m)?;
    context::register(m)?;
    learning::register(m)?;
    recall::register(m)?;
    audience::register(m)?;
    documents::register(m)?;
    audit::register(m)?;
    worker::register(m)?;
    projection::register(m)?;
    outbox::register(m)
}

fn valid(ok: bool, message: &'static str) -> PyResult<()> {
    if ok {Ok(())} else { Err(pyo3::exceptions::PyValueError::new_err(message)) }
}

fn bounded(value:&Obj<'_>,limit:usize) -> bool {
    value.extract::<&str>().is_ok_and(|s| !s.trim_matches(|c:char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)).is_empty() && s.chars().count()<=limit)
}

fn hash(value:&Obj<'_>) -> bool {
    value.extract::<&str>().is_ok_and(|s| s.len()==64 && s.bytes().all(|c|matches!(c,b'0'..=b'9'|b'a'..=b'f')))
}

fn get<'p>(value:&Obj<'p>,key:&str)->PyResult<Obj<'p>> {
    if let Ok(data)=value.cast::<PyDict>() {
        return Ok(data.get_item(key)?.unwrap_or_else(||value.py().None().into_bound(value.py())));
    }
    value.call_method1("get",(key,))
}
fn canonical<'p>(value:&Obj<'p>)->PyResult<Obj<'p>>{
    value.py().import("eva.contracts.canonical_json")?.call_method1("canonical_sha256",(value,))
}
fn sha<'p>(value:&Obj<'p>)->PyResult<Obj<'p>>{
    value.py().import("hashlib")?.call_method1("sha256",(value.call_method0("encode")?,))?.call_method0("hexdigest")
}
fn require(ok:bool,message:&'static str)->PyResult<()> {
    if ok {Ok(())} else { Err(pyo3::exceptions::PyRuntimeError::new_err(message)) }
}

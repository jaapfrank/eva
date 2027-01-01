//! Core HTTP projections. Authentication, runtime calls and persistence stay in the host.
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyDict, PyInt, PyList, PyString};

type Obj<'p> = Bound<'p, PyAny>;
type Map<'p> = Bound<'p, PyDict>;

fn invalid(detail: &'static str) -> PyErr {
    PyValueError::new_err(detail)
}

fn shape(payload: &Map, required: &[&str], optional: &[&str]) -> PyResult<bool> {
    if payload.len() < required.len() || payload.len() > required.len() + optional.len() {
        return Ok(false);
    }
    for key in required {
        if !payload.contains(*key)? {
            return Ok(false);
        }
    }
    let mut count = required.len();
    for key in optional {
        count += usize::from(payload.contains(*key)?);
    }
    Ok(count == payload.len())
}

fn stripped<'p>(value: Obj<'p>) -> PyResult<Obj<'p>> {
    if !value.is_truthy()? {
        return Ok(PyString::new(value.py(), "").into_any());
    }
    value.str()?.call_method0("strip")
}

// Values destined for existing domain constructors are borrowed, without a
// round trip through JSON. The Telegram bridge checks its envelope and proof
// before invoking the vault or media parameter rules.
#[pyfunction]
fn api_request<'p>(operation: &str, data: &Map<'p>) -> PyResult<Obj<'p>> {
    let py = data.py();
    let get = |key: &str| -> PyResult<Obj<'p>> {
        Ok(data
            .get_item(key)?
            .unwrap_or_else(|| py.None().into_bound(py)))
    };
    let string = |v: &Obj| v.is_instance_of::<PyString>();
    match operation {
        "owner" | "room" => {
            let text = get("text")?;
            if operation == "owner" {
                if data.len() != 1 || !string(&text) {
                    return Err(invalid("owner conversation is invalid"));
                }
            } else {
                let mode = get("audience_mode")?;
                let member = get("member_id")?;
                if !shape(data, &["text", "audience_mode"], &["member_id"])?
                    || !string(&text)
                    || !(mode.eq("guest")? || mode.eq("household_member")?)
                    || !(member.is_none() || string(&member))
                {
                    return Err(invalid("room conversation is invalid"));
                }
            }
            Ok(text)
        }
        "soul" => {
            let id = get("draft_id")?;
            let markdown = get("soul_markdown")?;
            if data.len() != 2 || !string(&id) || !string(&markdown) {
                return Err(invalid("SOUL.md import is invalid"));
            }
            Ok((id, markdown).into_pyobject(py)?.into_any())
        }
        "erase" => {
            let id = get("message_id")?;
            let err = "conversation erasure is invalid";
            if data.len() != 1 || !string(&id) || id.len()? > 240 {
                return Err(invalid(err));
            }
            let trimmed = id.call_method0("strip")?;
            if trimmed.is_truthy()? {
                Ok(trimmed)
            } else {
                Err(invalid(err))
            }
        }
        "effect" => {
            let id = get("effect_intent_id")?;
            if data.len() != 1 || !string(&id) {
                return Err(invalid("effect stop request is invalid"));
            }
            Ok(id)
        }
        "turn_stop" => {
            let key = "stop_request_message_id";
            let id = get(key)?;
            if !id.is_none() && (!string(&id) || !(1..=240).contains(&id.len()?)) {
                return Err(invalid("turn stop is invalid"));
            }
            let turn = if data.contains(key)? {
                let copy = data.copy()?;
                copy.del_item(key)?;
                copy
            } else {
                data.clone()
            };
            Ok((turn, id).into_pyobject(py)?.into_any())
        }
        "invite" => {
            if !shape(
                data,
                &["token", "telegram_user_id"],
                &["first_name", "username"],
            )? {
                return Err(invalid("invalid invite redeem request"));
            }
            let token = get("token")?;
            let uid = get("telegram_user_id")?;
            let username = get("username")?;
            if !string(&token)
                || !uid.is_exact_instance_of::<PyInt>()
                || uid.lt(1)?
                || !(username.is_none() || string(&username))
            {
                return Err(invalid("invalid invite redeem parameters"));
            }
            let name = get("first_name")?;
            let first = if name.is_truthy()? {
                name.str()?.to_str()?.chars().take(128).collect::<String>()
            } else {
                String::new()
            };
            Ok((token, uid, first, username).into_pyobject(py)?.into_any())
        }
        "vault" => {
            let uid = get("telegram_user_id")?;
            let chat = stripped(get("chat_id")?)?;
            let device = stripped(get("device_id")?)?;
            let secret = get("secret_value")?;
            let deleted = data
                .get_item("message_deleted")?
                .unwrap_or_else(|| PyBool::new(py, true).to_owned().into_any());
            if !uid.is_exact_instance_of::<PyInt>()
                || !deleted.is_instance_of::<PyBool>()
                || !device.is_truthy()?
                || !string(&secret)
                || !secret.call_method0("strip")?.is_truthy()?
            {
                return Err(invalid("invalid vault store parameters"));
            }
            Ok((uid, chat, device, secret, deleted)
                .into_pyobject(py)?
                .into_any())
        }
        "media" => {
            let chat = stripped(get("chat_id")?)?;
            let message = get("message_id")?;
            if !chat.is_truthy()? || !message.is_exact_instance_of::<PyInt>() || message.lt(1)? {
                return Err(invalid("invalid outbound media parameters"));
            }
            Ok((chat, message).into_pyobject(py)?.into_any())
        }
        _ => Err(invalid("unknown API request")),
    }
}

fn fields<'p>(source: &Obj<'p>, names: &[&str]) -> PyResult<Map<'p>> {
    let out = PyDict::new(source.py());
    for name in names {
        out.set_item(*name, source.getattr(*name)?)?;
    }
    Ok(out)
}

#[pyfunction]
fn api_effect_receipt<'p>(result: &Obj<'p>, expected: &str) -> PyResult<Map<'p>> {
    if !result.getattr("effect_intent_id")?.str()?.eq(expected) {
        return Err(invalid("effect stop result crossed the requested intent"));
    }
    let out = fields(result, &["disposition", "message", "readback_required"])?;
    if !out
        .as_any()
        .get_item("disposition")?
        .is_instance_of::<PyString>()
        || !out
            .as_any()
            .get_item("message")?
            .is_instance_of::<PyString>()
        || !out
            .as_any()
            .get_item("readback_required")?
            .is_instance_of::<PyBool>()
    {
        return Err(invalid("effect stop result is invalid"));
    }
    out.set_item("contract", "EvaDashboardEffectStop/v1")?;
    out.set_item("effect_intent_id", expected)?;
    Ok(out)
}

#[pyfunction]
#[pyo3(signature = (record, digest, changes=None, source_sha=None))]
fn api_identity<'p>(
    record: &Obj<'p>,
    digest: &str,
    changes: Option<&Obj<'p>>,
    source_sha: Option<&str>,
) -> PyResult<Map<'p>> {
    let out = PyDict::new(record.py());
    out.set_item("read_only", true)?;
    if let Some(changes) = changes {
        let items = PyList::empty(record.py());
        for item in changes.try_iter()? {
            items.append(fields(&item?, &["field", "before", "after"])?)?;
        }
        out.set_item("draft_id", record.getattr("draft_id")?)?;
        out.set_item("base_pack_sha256", digest)?;
        out.set_item("changes", items)?;
        if let Some(hash) = source_sha {
            out.set_item("contract", "EvaSoulMarkdownImportPreview/v1")?;
            out.set_item("source_sha256", hash)?;
            out.set_item(
                "non_claims",
                vec![
                    "SOUL.md is not opgeslagen of geactiveerd.",
                    "SOUL.md kan geen prompt, tool, policy, geheugen of permissie wijzigen.",
                ],
            )?;
        } else {
            out.set_item("contract", "EvaDashboardIdentityDiff/v1")?;
        }
    } else {
        let identity = fields(
            record,
            &[
                "display_name",
                "identity_id",
                "language",
                "pack_version",
                "state",
                "temperament",
            ],
        )?;
        let voice = fields(
            &record.getattr("voice_style")?,
            &["maximum_paragraphs", "name", "qualities"],
        )?;
        identity.set_item("pack_sha256", digest)?;
        identity.set_item("voice_style", voice)?;
        out.set_item("contract", "EvaDashboardIdentity/v1")?;
        out.set_item("identity", identity)?;
    }
    Ok(out)
}

// Keep the wire allowlist shared by ordinary replies and terminal stream records.
#[pyfunction]
fn api_reply<'p>(reply: &Obj<'p>, dashboard: bool) -> PyResult<Map<'p>> {
    let py = reply.py();
    let out = PyDict::new(py);
    out.set_item(
        "contract",
        if dashboard {
            "EvaDashboardGroundedReply/v1"
        } else {
            "EvaInternalGroundedReply/v1"
        },
    )?;
    out.set_item("conversation_id", reply.getattr("conversation_id")?)?;
    let ids = py
        .get_type::<PyList>()
        .call1((reply.getattr("evidence_memory_ids")?,))?;
    out.set_item("evidence_memory_ids", ids)?;
    for key in [
        "generated_at",
        "message_id",
        "provider",
        "text",
        "text_sha256",
    ] {
        out.set_item(key, reply.getattr(key)?)?;
    }
    if !dashboard && reply.getattr("response_mode")?.eq("silent")? {
        out.set_item("response_mode", "silent")?;
    }
    Ok(out)
}

fn quoted(buf: &mut Vec<u8>, value: &Obj) -> PyResult<()> {
    serde_json::to_writer(buf, value.extract::<&str>()?)
        .map_err(|_| invalid("invalid reply string"))
}

#[pyfunction]
fn api_stream_line<'p>(kind: &str, value: &Obj<'p>) -> PyResult<Bound<'p, PyBytes>> {
    let mut buf = Vec::with_capacity(128);
    match kind {
        "delta" => {
            buf.extend_from_slice(br#"{"contract":"EvaTextDelta/v1","text":"#);
            quoted(&mut buf, value)?;
        }
        "error" => {
            buf.extend_from_slice(br#"{"contract":"EvaTextStreamError/v1""#);
            if value.eq("provider_rate_limited")? {
                buf.extend_from_slice(br#","code":"provider_rate_limited""#);
            }
        }
        "final" => {
            buf.push(b'{');
            for (i, (key, field)) in api_reply(value, false)?.iter().enumerate() {
                if i > 0 {
                    buf.push(b',');
                }
                quoted(&mut buf, &key)?;
                buf.push(b':');
                if let Ok(ids) = field.cast::<PyList>() {
                    buf.push(b'[');
                    for (n, id) in ids.iter().enumerate() {
                        if n > 0 {
                            buf.push(b',');
                        }
                        quoted(&mut buf, &id)?;
                    }
                    buf.push(b']');
                } else {
                    quoted(&mut buf, &field)?;
                }
            }
        }
        _ => return Err(invalid("unknown stream event")),
    }
    buf.extend_from_slice(b"}\n");
    Ok(PyBytes::new(value.py(), &buf))
}

/// Parse only a terminal record. The caller owns and closes the stream.
#[pyfunction]
fn api_read_reply<'p>(
    lines: &Obj<'p>, replace_invalid_utf8: bool,
) -> PyResult<(Obj<'p>, Obj<'p>, bool, Obj<'p>)> {
    let py = lines.py();
    let loads = py.import("json")?.getattr("loads")?;
    let default = PyString::new(py, "actief");
    let empty = PyString::new(py, "").into_any();
    for line in lines.try_iter()? {
        let line = line?;
        let decoded = if replace_invalid_utf8 {
            line.call_method1("decode", ("utf-8", "replace"))?
        } else {
            line
        };
        let row = match loads.call1((decoded,)) {
            Ok(row) => row,
            Err(err) if err.is_instance_of::<PyValueError>(py) => continue,
            Err(err) => return Err(err),
        };
        let Ok(record) = row.cast::<PyDict>() else { continue };
        let Some(contract) = record.get_item("contract")? else { continue };
        if contract.eq("EvaTextStreamError/v1")? {
            return Ok((empty, default.into_any(), true,
                       record.get_item("code")?.unwrap_or_else(|| py.None().into_bound(py))));
        }
        if contract.eq("EvaInternalGroundedReply/v1")? {
            let text = match record.get_item("text")? {
                Some(value) if value.is_instance_of::<PyString>() => value.call_method0("strip")?,
                _ => empty,
            };
            return Ok((text, record.get_item("provider")?.unwrap_or_else(|| default.into_any()),
                       false, py.None().into_bound(py)));
        }
    }
    Ok((empty, default.into_any(), false, py.None().into_bound(py)))
}

#[pyfunction]
fn api_unconfirmed_message(error_code: &Obj<'_>, confirm_no_retry: bool) -> PyResult<String> {
    let mut message = String::new();
    if error_code.eq("provider_rate_limited")? {
        message.push_str("Mijn taalmodel meldde tijdelijk een gebruikslimiet. ");
    }
    message.push_str("Ik heb geen bevestigd antwoord ontvangen.");
    if confirm_no_retry {
        message.push_str(" Ik heb het verzoek niet opnieuw verstuurd.");
    }
    Ok(message)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(api_request, m)?)?;
    m.add_function(wrap_pyfunction!(api_reply, m)?)?;
    m.add_function(wrap_pyfunction!(api_stream_line, m)?)?;
    m.add_function(wrap_pyfunction!(api_read_reply, m)?)?;
    m.add_function(wrap_pyfunction!(api_unconfirmed_message, m)?)?;
    m.add_function(wrap_pyfunction!(api_effect_receipt, m)?)?;
    m.add_function(wrap_pyfunction!(api_identity, m)?)
}

//! Realtime Responses bridge. Select the live turn without constructing Python
//! objects for the entire call or decoding embedded audio and tool schemas.
use pyo3::{prelude::*, types::PyBytes};
use serde::de::{Deserializer, SeqAccess, Visitor};
use serde::Deserialize;
use serde_json::value::RawValue;
use std::fmt::{self, Write};

const FRAME: &str = "<realtime_delegation>";
const SPOKEN: &str = "Spreek exact uit: ";

#[derive(Deserialize, Clone, Copy)]
struct Item<'a> {
    #[serde(borrow)]
    role: Option<&'a RawValue>,
    #[serde(borrow)]
    content: Option<&'a RawValue>,
}

#[derive(Default)]
struct Turn<'a> {
    user: Option<Item<'a>>,
    prior: [Option<(bool, Item<'a>)>; 6],
}

#[derive(Deserialize)]
struct Request<'a> {
    #[serde(borrow, deserialize_with = "read_turn")]
    input: Turn<'a>,
}

// Retain only six eligible messages before the last user. Assistant messages
// arriving after that user are not part of this turn's history.
fn read_turn<'de, D: Deserializer<'de>>(d: D) -> Result<Turn<'de>, D::Error> {
    struct Messages;
    impl<'de> Visitor<'de> for Messages {
        type Value = Turn<'de>;
        fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
            f.write_str("message list")
        }
        fn visit_seq<S: SeqAccess<'de>>(self, mut seq: S) -> Result<Self::Value, S::Error> {
            let mut selected = Turn::default();
            let mut last = [None; 6];
            while let Some(raw) = seq.next_element::<&RawValue>()? {
                if !raw.get().starts_with('{') {
                    continue;
                }
                let msg: Item =
                    serde_json::from_str(raw.get()).map_err(serde::de::Error::custom)?;
                let Some(role) = msg.role else { continue };
                let user = match serde_json::from_str::<String>(role.get())
                    .map_err(serde::de::Error::custom)?
                    .as_str()
                {
                    "user" => true,
                    "assistant" => false,
                    _ => continue,
                };
                if user {
                    selected = Turn {
                        user: Some(msg),
                        prior: last,
                    };
                }
                last.rotate_left(1);
                last[5] = Some((user, msg));
            }
            Ok(selected)
        }
    }
    d.deserialize_seq(Messages)
}

fn trim(s: &str) -> &str {
    s.trim_matches(|c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c))
}

#[derive(Deserialize)]
struct Part {
    text: Option<String>,
    transcript: Option<String>,
}

fn text(item: Item<'_>) -> serde_json::Result<String> {
    let Some(value) = item.content else {
        return Ok(String::new());
    };
    let raw = value.get();
    if raw.starts_with('"') {
        return Ok(trim(&serde_json::from_str::<String>(raw)?).to_owned());
    }
    if !raw.starts_with('[') {
        return Ok(String::new());
    }
    let mut plain = String::new();
    let mut frame = None;
    for raw in serde_json::from_str::<Vec<&RawValue>>(raw)? {
        if !raw.get().starts_with('{') {
            continue;
        }
        let part: Part = serde_json::from_str(raw.get())?;
        let source = part
            .text
            .filter(|s| !s.is_empty())
            .or(part.transcript)
            .unwrap_or_default();
        let value = trim(&source);
        if value.starts_with(FRAME) {
            frame = Some(value.to_owned());
        } else if frame.is_none() && !value.is_empty() {
            if !plain.is_empty() {
                plain.push(' ');
            }
            plain.push_str(value);
        }
    }
    Ok(frame.unwrap_or(plain))
}

fn history(turn: &Turn<'_>) -> serde_json::Result<Vec<String>> {
    let mut lines = Vec::new();
    for &(user, msg) in turn.prior.iter().rev().flatten() {
        let mut line = text(msg)?;
        if line.is_empty() || line.starts_with(FRAME) {
            continue;
        }
        if !user {
            if let Some(quoted) = line.strip_prefix(SPOKEN) {
                let Ok(decoded) = serde_json::from_str::<String>(quoted) else {
                    continue;
                };
                line = decoded;
            }
        }
        let mut label = String::from(if user { "Gebruiker: " } else { "Eva: " });
        label.extend(line.chars().take(260));
        lines.push(label);
        if lines.len() == 4 {
            break;
        }
    }
    lines.reverse();
    Ok(lines)
}

// None selects the source implementation for nonstandard JSON or content.
// A None *inside* the tuple is the transport's superseded-turn signal.
#[pyfunction]
fn voice_request(
    body: &[u8],
    unframe: &Bound<'_, PyAny>,
) -> PyResult<Option<(Option<String>, bool)>> {
    let Ok(req) = serde_json::from_slice::<Request>(body) else {
        return Ok(None);
    };
    let Some(msg) = req.input.user else {
        return Ok(Some((Some(String::new()), false)));
    };
    let Ok(raw) = text(msg) else { return Ok(None) };
    let framed = raw.starts_with(FRAME);
    let spoken = if framed {
        let Some(input) = unframe.call1((raw,))?.extract::<Option<String>>()? else {
            return Ok(Some((None, true)));
        };
        input
    } else {
        raw
    };
    let mut result: String = spoken.chars().take(4096).collect();
    if !result.is_empty() && result.chars().count() < 4096 {
        let Ok(lines) = history(&req.input) else {
            return Ok(None);
        };
        if !lines.is_empty() {
            write!(
                result,
                "\n[Eerder in dit lopende spraakgesprek: {}]",
                lines.join(" | ")
            )
            .unwrap();
            if let Some((i, _)) = result.char_indices().nth(4096) {
                result.truncate(i)
            }
        }
    }
    Ok(Some((Some(result), framed)))
}

// Escape untrusted fields once. Write each SSE event directly to a single
// buffer, preserving the original field order and spacing for stream clients.
const USAGE: &str = r#"{"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}"#;

fn event(out: &mut String, kind: &str, fields: fmt::Arguments<'_>, sequence: i64) {
    write!(out,"event: response.{kind}\ndata: {{\"type\": \"response.{kind}\", {fields}, \"sequence_number\": {sequence}}}\n\n").unwrap();
}

#[pyfunction]
fn voice_created<'py>(py: Python<'py>, req_id: &str) -> Bound<'py, PyBytes> {
    let resp = serde_json::to_string(&format!("resp_{req_id}")).unwrap();
    let data = format!(
        r#"{{"type": "response.created", "sequence_number": 0, "response": {{"id": {resp}, "object": "response", "status": "in_progress", "output": [], "usage": {USAGE}}}}}"#
    );
    PyBytes::new(
        py,
        format!("event: response.created\ndata: {data}\n\n").as_bytes(),
    )
}

#[pyfunction]
fn voice_completion<'py>(
    py: Python<'py>,
    reply: &str,
    req_id: &str,
    seq: i64,
) -> Bound<'py, PyBytes> {
    let resp = serde_json::to_string(&format!("resp_{req_id}")).unwrap();
    let mut out = String::with_capacity(1500 + 4 * reply.len());
    let mut item = String::new();
    if !reply.is_empty() {
        let msg = serde_json::to_string(&format!("msg_{req_id}")).unwrap();
        let text = serde_json::to_string(reply).unwrap();
        let head = format!(
            r#""id": {msg}, "type": "message", "role": "assistant", "phase": "final_answer""#
        );
        let index = format!(r#""item_id": {msg}, "output_index": 0, "content_index": 0"#);
        event(
            &mut out,
            "output_item.added",
            format_args!(
                r#""output_index": 0, "item": {{{head}, "status": "in_progress", "content": []}}"#
            ),
            seq,
        );
        event(
            &mut out,
            "content_part.added",
            format_args!(
                r#"{index}, "part": {{"type": "output_text", "text": "", "annotations": []}}"#
            ),
            seq + 1,
        );
        event(
            &mut out,
            "output_text.delta",
            format_args!(r#"{index}, "delta": {text}"#),
            seq + 2,
        );
        event(
            &mut out,
            "output_text.done",
            format_args!(r#"{index}, "text": {text}"#),
            seq + 3,
        );
        item = format!(
            r#"{{{head}, "status": "completed", "content": [{{"type": "output_text", "text": {text}, "annotations": []}}]}}"#
        );
        event(
            &mut out,
            "output_item.done",
            format_args!(r#""output_index": 0, "item": {item}"#),
            seq + 4,
        );
    }
    let final_seq = if reply.is_empty() { seq } else { seq + 5 };
    event(
        &mut out,
        "completed",
        format_args!(
            r#""response": {{"id": {resp}, "object": "response", "status": "completed", "output": [{item}], "usage": {USAGE}}}"#
        ),
        final_seq,
    );
    PyBytes::new(py, out.as_bytes())
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(voice_request, m)?)?;
    m.add_function(wrap_pyfunction!(voice_completion, m)?)?;
    m.add_function(wrap_pyfunction!(voice_created, m)?)?;
    m.add("VOICE_VERSION", 1)
}

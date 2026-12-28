//! Convert an SDK request to the session-bound Responses wire format.
//! Unsupported input returns None before any network call. The reference
//! path then supplies its exact validation errors and compatibility behavior.
use super::catalog::{self, Rules};
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use serde_json::{json, Value};

type Limits = (usize, usize, usize, i64);
type Wire<'py> = (
    Bound<'py, PyBytes>,
    Option<String>,
    Option<String>,
    usize,
    usize,
    (
        Bound<'py, PyBytes>,
        Bound<'py, PyBytes>,
        Bound<'py, PyBytes>,
    ),
);

fn permitted(
    value: &Value,
    depth: usize,
    limits: Limits,
    nfc: &Bound<'_, PyAny>,
) -> PyResult<bool> {
    let (_, nesting, items, integer) = limits;
    if depth > nesting {
        return Ok(false);
    }
    let text = |s: &str| -> PyResult<bool> {
        if s.is_ascii() {
            Ok(!s.as_bytes().contains(&0))
        } else {
            Ok(super::canonical::allowed(s) && nfc.call1(("NFC", s))?.is_truthy()?)
        }
    };
    let child = |v| permitted(v, depth + 1, limits, nfc);
    match value {
        Value::Array(a) => {
            if a.len() > items {
                return Ok(false);
            }
            for item in a {
                if !child(item)? {
                    return Ok(false);
                }
            }
        }
        Value::Object(o) => {
            if o.len() > items {
                return Ok(false);
            }
            for (key, item) in o {
                if !text(key)? || !child(item)? {
                    return Ok(false);
                }
            }
        }
        Value::String(s) => return text(s),
        Value::Number(n) => {
            return Ok(n
                .as_i64()
                .is_some_and(|v| (-integer..=integer).contains(&v)))
        }
        _ => {}
    }
    Ok(true)
}

fn project(mut body: Value, rules: Option<&Rules>) -> Option<Value> {
    let fields = body.as_object_mut()?;
    if fields.keys().any(|k| {
        !matches!(
            k.as_str(),
            "include"
                | "input"
                | "instructions"
                | "model"
                | "parallel_tool_calls"
                | "prompt_cache_key"
                | "reasoning"
                | "store"
                | "stream"
                | "text"
                | "tool_choice"
                | "tools"
        )
    }) || fields.get("store")? != false
        || fields.get("stream")? != true
        || !matches!(
            fields.get("parallel_tool_calls"),
            None | Some(Value::Null | Value::Bool(false))
        )
    {
        return None;
    }
    let mut instructions = match fields.remove("instructions") {
        None | Some(Value::Null) => String::new(),
        Some(Value::String(s)) if !s.is_empty() => s,
        _ => return None,
    };
    let Value::Array(mut input) = fields.remove("input")? else {
        return None;
    };
    let mut valid = true;
    input.retain_mut(|item| {
        if item
            .as_object()
            .is_some_and(|o| o.len() == 2 && o.contains_key("content") && o.contains_key("role"))
        {
            let Some(content) = item["content"].as_str().filter(|s| !s.is_empty()) else {
                valid = false;
                return false;
            };
            match item["role"].as_str() {
                Some("system") => {
                    if !instructions.is_empty() {
                        instructions.push_str("\n\n");
                    }
                    instructions.push_str(content);
                    return false;
                }
                Some("user" | "assistant") => item["type"] = json!("message"),
                _ => valid = false,
            }
        } else if !matches!(
            item["type"].as_str(),
            Some("function_call" | "function_call_output")
        ) {
            valid = false;
        }
        true
    });
    if !valid || input.is_empty() || instructions.is_empty() {
        return None;
    }
    let mut tools = match fields.remove("tools") {
        None => Vec::new(),
        Some(Value::Array(v)) => v,
        _ => return None,
    };
    fields.entry("tool_choice").or_insert_with(|| {
        if tools.is_empty() {
            json!("none")
        } else {
            json!("auto")
        }
    });
    if let Some(rules) = rules {
        catalog::present(&mut tools, &mut input, rules)?;
    }
    fields.remove("text");
    fields.insert("parallel_tool_calls".into(), Value::Bool(false));
    fields.insert("input".into(), Value::Array(input));
    fields.insert("instructions".into(), Value::String(instructions));
    fields.insert("tools".into(), Value::Array(tools));
    Some(body)
}

#[pyfunction]
pub fn project_request<'py>(
    py: Python<'py>,
    raw: &[u8],
    nfc: &Bound<'py, PyAny>,
    limits: Limits,
    rules: Option<&Bound<'py, PyAny>>,
) -> PyResult<Option<Wire<'py>>> {
    if raw.len() > limits.0 || limits.3 < 0 {
        return Ok(None);
    }
    let Some(parsed) = py.detach(|| super::plain::parse(raw, limits.1, limits.2)) else {
        return Ok(None);
    };
    // Only consult installed presentation metadata if the input actually
    // contains functions. Never cache phase-local tool hints across calls.
    let rules = match (rules, parsed["tools"].as_array()) {
        (Some(_), Some(ts)) if !ts.iter().all(Value::is_object) => return Ok(None),
        (Some(load), Some(ts)) if ts.iter().any(|t| t["type"] == "function") => {
            Some(load.call0()?.extract::<Rules>()?)
        }
        _ => None,
    };
    let Some(body) = py.detach(|| project(parsed, rules.as_ref())) else {
        return Ok(None);
    };
    if !permitted(&body, 0, limits, nfc)? {
        return Ok(None);
    }
    Ok(encode(py, &body, limits.0))
}

fn encode<'py>(py: Python<'py>, body: &Value, limit: usize) -> Option<Wire<'py>> {
    let key = match &body["prompt_cache_key"] {
        Value::Null => None,
        Value::String(k)
            if (1..=256).contains(&k.len()) && k.bytes().all(|b| (33..=126).contains(&b)) =>
        {
            Some(k.clone())
        }
        _ => return None,
    };
    let model = body["model"].as_str().map(str::to_owned);
    let chars = body["instructions"].as_str()?.chars().count();
    let (bytes, count, hashes) = py.detach(|| {
        // serde_json's default BTreeMap sorts keys by scalar value.
        let bytes = serde_json::to_vec(body).ok()?;
        if bytes.len() > limit {
            return None;
        }
        let (count, hashes) = catalog::snapshot(body["tools"].as_array()?)?;
        Some((bytes, count, hashes))
    })?;
    let [a, b, c] = hashes.map(|h| PyBytes::new(py, &h));
    Some((
        PyBytes::new(py, &bytes),
        key,
        model,
        chars,
        count,
        (a, b, c),
    ))
}

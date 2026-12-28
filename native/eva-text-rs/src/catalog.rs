//! Presentation and ephemeral change counters for the authorized tools of
//! one request. The Python registry supplies the groups and phase-local hints.
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use std::fmt::Write;

pub type Groups = HashMap<String, (String, String)>;
pub type Rules = (Groups, HashSet<String>);

pub fn present(tools: &mut Vec<Value>, input: &mut [Value], rules: &Rules) -> Option<()> {
    let (definitions, direct) = rules;
    let mut names = HashSet::new();
    let mut occupied = HashSet::new();
    for tool in &*tools {
        let obj = tool.as_object()?;
        match obj.get("type").and_then(Value::as_str) {
            Some("function") => {
                let name = obj.get("name")?.as_str()?.to_owned();
                names.insert(name.clone());
                occupied.insert(name);
            }
            Some("namespace") => {
                if let Some(children) = obj.get("tools") {
                    if !children.as_array()?.iter().all(Value::is_object) {
                        return None;
                    }
                }
                occupied.insert(obj.get("name")?.as_str()?.to_owned());
            }
            _ => {}
        }
    }
    if names.is_empty() {
        return Some(());
    }
    let mut indexes: HashMap<String, usize> = HashMap::new();
    let mut replay = HashMap::new();
    let mut result = Vec::with_capacity(tools.len());
    for mut tool in std::mem::take(tools) {
        if tool["type"] != "function" {
            result.push(tool);
            continue;
        }
        let name = tool["name"].as_str()?.to_owned();
        let defer = !direct.contains(&name);
        tool["defer_loading"] = Value::Bool(defer);
        if !defer {
            result.push(tool);
            continue;
        }
        let (group, description) = definitions
            .get(&name)
            .filter(|(g, _)| g == &name || !occupied.contains(g))
            .cloned()
            .unwrap_or_else(|| (name.clone(), name.replace('_', " ")));
        let index = *indexes.entry(group.clone()).or_insert_with(|| {
            result.push(
                json!({"type":"namespace", "name":group, "description":description, "tools":[]}),
            );
            result.len() - 1
        });
        result[index]["tools"].as_array_mut()?.push(tool);
        replay.insert(name, group);
    }
    let deferred = result.iter().any(|tool| {
        tool["defer_loading"] == true
            || (tool["type"] == "namespace"
                && tool["tools"].as_array().is_some_and(|children| {
                    children.iter().any(|child| child["defer_loading"] == true)
                }))
    });
    if !deferred {
        result.retain(|t| t["type"] != "tool_search");
    } else if !result.iter().any(|t| t["type"] == "tool_search") {
        result.insert(0, json!({"type":"tool_search"}));
    }
    for item in input {
        if item["type"] != "function_call" {
            continue;
        }
        if item["name"].is_array() || item["name"].is_object() {
            return None;
        }
        if let Some(name) = item["name"].as_str() {
            if let Some(group) = replay.get(name) {
                item["namespace"] = Value::String(group.clone());
            } else if names.contains(name) {
                item.as_object_mut()?.remove("namespace");
            }
        }
    }
    *tools = result;
    Some(())
}

// Match Python's compact, sorted json.dumps(ensure_ascii=True). Digest only
// the tool list and its identifiers. Do not retain payloads between requests.
fn digest<T: serde::Serialize + ?Sized>(value: &T) -> Option<[u8; 32]> {
    let wire = serde_json::to_string(value).ok()?;
    let mut hasher = Sha256::new();
    let mut start = 0;
    let mut escape = String::new();
    for (pos, ch) in wire.char_indices() {
        if ch < '\u{7f}' {
            continue;
        }
        hasher.update(&wire.as_bytes()[start..pos]);
        escape.clear();
        for unit in ch.encode_utf16(&mut [0; 2]) {
            write!(&mut escape, "\\u{unit:04x}").ok()?;
        }
        hasher.update(escape.as_bytes());
        start = pos + ch.len_utf8();
    }
    hasher.update(&wire.as_bytes()[start..]);
    Some(hasher.finalize().into())
}

fn collect(tools: &[Value], names: &mut Vec<String>) -> Option<()> {
    for tool in tools {
        if !tool.is_object() {
            continue;
        }
        if tool["type"] == "namespace" {
            if let Some(children) = tool["tools"].as_array() {
                collect(children, names)?;
                continue;
            }
        }
        let hash = digest(&(&tool["type"], &tool["name"]))?;
        let mut hex = String::with_capacity(64);
        for byte in hash {
            write!(&mut hex, "{byte:02x}").ok()?;
        }
        names.push(hex);
    }
    Some(())
}

pub fn snapshot(tools: &[Value]) -> Option<(usize, [[u8; 32]; 3])> {
    let mut names = Vec::new();
    collect(tools, &mut names)?;
    let order = digest(&names)?;
    names.sort_unstable();
    Some((names.len(), [digest(tools)?, digest(&names)?, order]))
}

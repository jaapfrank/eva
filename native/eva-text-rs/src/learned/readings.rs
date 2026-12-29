//! Normalize only the declared quantity. Never infer one from a device name.
use super::{get, separator, Obj};
use pyo3::{prelude::*, types::PyDict};
use std::collections::HashSet;
use unicode_normalization::UnicodeNormalization;

pub(super) type Words = HashSet<String>;
pub(super) fn terms(label: &str) -> Words {
    label.to_lowercase().split(separator).filter(|s| !s.is_empty()).map(str::to_owned).collect()
}
pub(super) fn subject_words(intent: &str) -> Words {
    intent
        .split_whitespace()
        .filter(|w| {
            !matches!(
                *w,
                "wat"
                    | "hoe"
                    | "welke"
                    | "hoeveel"
                    | "hoog"
                    | "bedraagt"
                    | "meet"
                    | "is"
                    | "staat"
                    | "geeft"
                    | "meldt"
                    | "toont"
                    | "registreert"
                    | "leest"
                    | "bij"
                    | "van"
                    | "in"
                    | "op"
                    | "actuele"
                    | "huidige"
            )
        })
        .map(str::to_owned)
        .collect()
}
pub(super) fn sensor_terms(mut words: Words) -> Words {
    if words.contains("temperatuur") && words.iter().any(|w| !matches!(w.as_str(), "temperatuur" | "sensor")) {
        words.remove("sensor");
    }
    words
}

#[pyfunction]
pub(super) fn learned_terms(intent: &str) -> Words {
    sensor_terms(subject_words(intent))
}

#[pyfunction]
pub(super) fn learned_mentions(intent: &str, label: &str) -> bool {
    let mut required = terms(&label.nfc().collect::<String>());
    required.retain(|w| !matches!(w.as_str(), "de" | "het" | "een" | "in" | "van" | "op" | "bij"));
    !required.is_empty() && required.is_subset(&terms(&intent.nfc().collect::<String>()))
}

#[pyfunction]
pub(super) fn learned_label(label: &str, kind: &Obj, unit: &Obj) -> PyResult<String> {
    if !kind.eq("temperature")? || unit.str()?.to_str()?.to_lowercase() != "°c" {
        return Ok(label.to_owned());
    }
    let mut out = String::with_capacity(label.len());
    let mut last = 0;
    let boundary = |c| c != '_' && separator(c);
    for (i, word) in label.to_ascii_lowercase().match_indices("temperature") {
        let end = i + word.len();
        if label[..i].chars().next_back().is_none_or(boundary) && label[end..].chars().next().is_none_or(boundary) {
            out.push_str(&label[last..i]);
            out.push_str("temperatuur");
            last = end;
        }
    }
    out.push_str(&label[last..]);
    Ok(out)
}

pub(super) fn local_label(row: &Obj, attrs: &Obj, label: &str, words: &Words) -> PyResult<Option<String>> {
    if !attrs.is_instance_of::<PyDict>() {
        return Ok(None);
    }
    let kind = get(attrs, "device_class")?;
    let local = get(row, "measurement_name")?;
    let (Ok(kind), Ok(local)) = (kind.extract::<&str>(), local.extract::<&str>()) else { return Ok(None) };
    if local.trim().is_empty() {
        return Ok(None);
    }
    let lower = label.to_lowercase();
    for suffix in [kind.replace('_', " ").as_str(), local] {
        if !lower.ends_with(&format!(" {}", suffix.to_lowercase())) {
            continue;
        }
        let mut device =
            label.chars().take(label.chars().count().saturating_sub(suffix.chars().count())).collect::<String>();
        device.truncate(device.trim_end().len());
        let mut device = device.trim_start();
        if !words.contains("sensor") {
            if let Some((head, tail)) = device.rsplit_once(char::is_whitespace) {
                if tail.replace('ſ', "s").eq_ignore_ascii_case("sensor") {
                    device = head.trim_end()
                }
            }
        }
        let projected = format!("{device} {local}");
        if !device.is_empty() && terms(&projected) == *words {
            return Ok(Some(projected));
        }
    }
    Ok(None)
}

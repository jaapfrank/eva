//! Resolve inventory questions, never control or verify a previous action.
//! Only the present utterance can initiate a read. A bound prior user
//! utterance can narrow the subject. Neither device labels nor model text
//! authorise an action.
use super::{Map, Obj};
use pyo3::prelude::*;
use regex::Regex;
use std::collections::BTreeSet;
use std::sync::LazyLock;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(device_lookup, m)?)?;
    m.add_function(wrap_pyfunction!(device_report, m)?)
}

static QUESTION: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
    r"^(?:heb (?:je|jij) (.+?) (?:ook )?(?:daadwerkelijk |al |wel |echt )?gevonden|(?:kun|kan) (?:je|jij) (.+?) (?:ook )?(?:wel )?(?:vinden|terugvinden)|(?:zie|vind) (?:je|jij) (.+?)(?: in home assistant)?)$"
).unwrap()
});
static NAME: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^(?:de |het |mijn |onze |een )?([\pL\d][\pL\d_-]*(?: [\pL\d][\pL\d_-]*){0,6})$")
        .unwrap()
});

fn subject(s: &str) -> Option<&str> {
    QUESTION
        .captures(s)?
        .iter()
        .skip(1)
        .flatten()
        .next()
        .map(|m| m.as_str())
}

fn words(s: &str) -> Option<Vec<String>> {
    let capture = NAME.captures(s.trim())?;
    let mut terms = Vec::new();
    for word in capture[1].split_whitespace() {
        match word {
            "de" | "het" | "in" | "op" | "bij" => continue,
            "en" | "of" | "dan" | "als" | "niet" | "die" | "mij" | "hem" | "haar" | "mijn"
            | "jouw" | "dit" | "daar" | "deze" | "dat" | "van" | "uit" | "aan" | "te" | "met"
            | "voor" | "weer" | "andere" | "ook" | "nog" | "al" | "wel" | "nu" | "even"
            | "beter" | "alle" | "welke" => return None,
            _ => terms.push(word.to_owned()),
        }
    }
    (!terms.is_empty()).then_some(terms)
}

fn class(word: &str) -> Option<&'static str> {
    match word {
        "receiver" | "versterker" | "luidspreker" | "speaker" | "televisie" | "tv"
        | "mediaspeler" => Some("media_player"),
        "lamp" | "verlichting" => Some("light"),
        "schakelaar" => Some("switch"),
        "thermostaat" => Some("climate"),
        "ventilator" => Some("fan"),
        "sensor" => Some("sensor"),
        _ => None,
    }
}

fn lookup(current: &str, prior: Option<&str>) -> Option<(Vec<String>, Vec<String>)> {
    if current.len() > 320 || current.chars().any(char::is_control) {
        return None;
    }
    let normal = current
        .to_lowercase()
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ");
    let text = normal.trim_end_matches(['?', '.', '!']);
    let stated = text.rsplit_once(". ").filter(|(_, end)| {
        matches!(
            *end,
            "kun je die wel vinden"
                | "kun je die vinden"
                | "kan je die vinden"
                | "kan je die wel vinden"
        )
    });
    let head = stated.map(|(head, _)| head.rsplit_once("? ").map_or(head, |(_, name)| name));
    if let Some(name) = head {
        if !(name.starts_with("de ") || name.starts_with("het ")) || !name.contains(" in de ") {
            return None;
        }
        if let Some((prefix, _)) = text.split_once("? ") {
            let clean = prefix
                .trim_start_matches([' ', ','])
                .trim_end_matches(" dan");
            let what = name.split(" in de ").next()?;
            if !clean.ends_with(what)
                || !matches!(
                    clean.strip_suffix(what)?.trim(),
                    "" | "en" | "oké, en" | "oke, en" | "ok, en"
                )
            {
                return None;
            }
        }
    }
    let raw = subject(stated.map_or(text, |(_, end)| end))?;
    let mut terms = if let Some(name) = head {
        words(name)?
    } else if let Some(noun) = raw
        .strip_prefix("die ")
        .or_else(|| raw.strip_prefix("deze "))
    {
        // Only a single matching nominal phrase in the earlier question may
        // supply a missing subject. Do not copy previous commands or replies.
        class(noun)?;
        let prior = prior?.to_lowercase();
        let mut candidates = prior.split(['.', '?', '!', ',']).filter_map(|s| {
            let s = s.trim();
            let w = words(subject(s).unwrap_or(s))?;
            (w.len() >= 2 && w.iter().any(|a| a == noun)).then_some(w)
        });
        let result = candidates.next()?;
        if candidates.next().is_some() {
            return None;
        }
        result
    } else {
        words(raw)?
    };
    let mut domains = Vec::new();
    for t in &mut terms {
        if let Some(domain) = class(t) {
            domains.push(domain.to_string());
            *t = match t.as_str() {
                "versterker" => "receiver",
                "luidspreker" => "speaker",
                "televisie" => "tv",
                "receiver" | "speaker" | "tv" => t.as_str(),
                _ => "",
            }
            .to_owned();
        }
    }
    if domains.len() > 1 {
        return None;
    }
    if terms.iter().any(|w| {
        matches!(
            w.as_str(),
            "zetten"
                | "doen"
                | "afspelen"
                | "spelen"
                | "aanzetten"
                | "uitzetten"
                | "kopen"
                | "bestellen"
                | "wijzigen"
                | "halen"
                | "toevoegen"
                | "vertellen"
                | "starten"
                | "stoppen"
                | "sturen"
        )
    }) {
        return None;
    }
    terms.retain(|t| !t.is_empty());
    // Unclassified names can only be used with an explicit inventory target.
    if terms.is_empty()
        || (domains.is_empty()
            && !text.ends_with(" in home assistant")
            && head.is_none()
            && !raw.contains(" in de "))
    {
        return None;
    }
    Some((terms, domains))
}

#[pyfunction]
#[pyo3(signature=(text, prior=None))]
fn device_lookup(text: &str, prior: Option<&str>) -> Option<(Vec<String>, Vec<String>)> {
    lookup(text, prior)
}

fn label(row: &Map<'_>, field: &str) -> Option<String> {
    let s = row.get_item(field).ok()??.extract::<String>().ok()?;
    let s = s.trim();
    (!s.is_empty()
        && s.chars().count() <= 65
        && s.chars()
            .all(|c| c.is_alphanumeric() || " .+&-_()/".contains(c)))
    .then(|| s.to_owned())
}

#[pyfunction]
fn device_report(rows: &Obj<'_>) -> PyResult<Option<String>> {
    if rows.is_none() || !(1..=6).contains(&rows.len()?) {
        return Ok(None);
    }
    let mut models = BTreeSet::new();
    let mut sources = BTreeSet::new();
    for it in rows.try_iter()? {
        let it = it?;
        let row = it.cast::<pyo3::types::PyDict>()?;
        let Some(model) = label(row, "model").or_else(|| label(row, "name")) else {
            return Ok(None);
        };
        let name = match label(row, "manufacturer") {
            Some(brand) if !model.to_lowercase().contains(&brand.to_lowercase()) => {
                format!("{brand} {model}")
            }
            _ => model,
        };
        models.insert(name);
        if let Some(source) = label(row, "platform") {
            sources.insert(source.replace('_', " "));
        }
    }
    if models.len() > 2 {
        return Ok(None);
    }
    let names = models.into_iter().collect::<Vec<_>>().join(" en ");
    let via = if sources.is_empty() {
        String::new()
    } else {
        format!(
            " via {}",
            sources.into_iter().collect::<Vec<_>>().join(" en ")
        )
    };
    Ok(Some(if rows.len()? == 1 {
        format!("Ja, ik zie {names} in Home Assistant{via}.")
    } else {
        format!(
            "Ja, ik zie {names} in Home Assistant{via}. Dat zijn {} vermeldingen.",
            rows.len()?
        )
    }))
}

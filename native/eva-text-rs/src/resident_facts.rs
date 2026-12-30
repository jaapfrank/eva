//! Classify one self-contained question. The caller owns identity, consent
//! and all evidence. Neither a name nor a place is extracted from the text.
use pyo3::prelude::*;
use regex::Regex;
use std::sync::LazyLock;

static VOCATIVE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^(?:(?:hoi|hey|hé|hallo) )?eva(?:, ?| )").unwrap());

static FORMAT: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?: ?[?.!,;:] ?| )(?:(?:geef|noem|zeg)(?: me)? |graag |antwoord(?: met)? )?",
        r"(?:alleen|enkel|uitsluitend) (?:met )?(?:de )?",
        r"(plaatsnaam|woonplaats|naam|mijn naam|je naam|jouw naam|namen)(?: graag| alsjeblieft)?$"
    ))
    .unwrap()
});

static HOUSEHOLD: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"^(?:wie (?:hoort|horen) (?:er )?(?:allemaal )?bij (?:ons|mijn) (?:gezin|huishouden)",
        r"|wie (?:behoort|behoren) (?:er )?(?:allemaal )?tot (?:ons|mijn) (?:gezin|huishouden)",
        r"|wie (?:zit|zitten) (?:er )?(?:allemaal )?in (?:ons|mijn) (?:gezin|huishouden)",
        r"|(?:uit wie bestaat|wie zijn de leden van) (?:ons|mijn) (?:gezin|huishouden)",
        r"|wie zijn (?:de|onze|mijn) gezinsleden",
        r"|(?:hoe heten|wat zijn de namen van) (?:de|onze|mijn) gezinsleden",
        r"|welke gezinsleden(?: zijn er| hebben we| hebben wij| ken je| ken jij)?)$"
    ))
    .unwrap()
});

fn question(text: &str) -> Option<&'static str> {
    let indirect = [
        "weet je ",
        "weet jij ",
        "kun je me vertellen ",
        "kan je me vertellen ",
    ]
    .iter()
    .find_map(|prefix| text.strip_prefix(*prefix));
    let body = indirect.unwrap_or(text);
    let place = [
        "waar ",
        "in welke plaats ",
        "in welke woonplaats ",
        "in welke stad ",
        "in welk dorp ",
    ]
    .iter()
    .find_map(|prefix| body.strip_prefix(*prefix));
    if let Some(predicate) = place {
        return match (indirect.is_some(), predicate) {
            (false, "wonen we" | "wonen wij") | (true, "we wonen" | "wij wonen") => {
                Some("home_town")
            }
            (false, "woon ik") | (true, "ik woon") => Some("my_town"),
            _ => None,
        };
    }
    let key = match (indirect.is_some(), body) {
        (false, "wat is onze woonplaats") | (true, "wat onze woonplaats is") => "home_town",
        (false, "wat is mijn woonplaats") | (true, "wat mijn woonplaats is") => "my_town",
        (false, "hoe heet ik" | "wat is mijn naam")
        | (true, "hoe ik heet" | "wat mijn naam is") => "my_name",
        (false, "hoe heet je" | "hoe heet jij" | "wat is je naam" | "wat is jouw naam")
        | (true, "hoe je heet" | "hoe jij heet" | "wat je naam is" | "wat jouw naam is") => {
            "assistant_name"
        }
        (false, _) if HOUSEHOLD.is_match(body) => "residents",
        _ => return None,
    };
    Some(key)
}

#[pyfunction]
pub(super) fn resident_fact(text: &str) -> Option<(String, bool)> {
    if text.len() > 192 {
        return None;
    }
    // Preserve internal punctuation. Stripping it could join separate questions.
    let words = text
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .to_lowercase();
    let mut body = words.trim_end_matches(['?', '.', '!']).trim_end();
    if let Some(prefix) = VOCATIVE.find(body) {
        body = &body[prefix.end()..];
    }
    let format = FORMAT.captures(body);
    if let Some(captures) = &format {
        body = &body[..captures.get(0)?.start()];
    }
    let key = question(body)?;
    let only = match (
        key,
        format.as_ref().and_then(|c| c.get(1)).map(|m| m.as_str()),
    ) {
        (_, None) => false,
        ("home_town" | "my_town", Some("plaatsnaam" | "woonplaats"))
        | ("my_name", Some("naam" | "mijn naam"))
        | ("assistant_name", Some("naam" | "je naam" | "jouw naam"))
        | ("residents", Some("namen")) => true,
        _ => return None,
    };
    Some((key.to_owned(), only))
}

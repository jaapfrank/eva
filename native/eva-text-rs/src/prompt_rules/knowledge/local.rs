//! Small, read-only public reference index. No user text or generated answers
//! are retained. The host still admits, journals and authorizes every turn.
use super::{needs_context, plain_private, Obj};
use pyo3::prelude::*;
use regex::Regex;
use std::sync::LazyLock;

// Dutch summaries of NASA Space Place, https://spaceplace.nasa.gov/<slug>/en/.
// Aliases refer to a topic, never to a particular conversation or request.
const EXPLANATIONS: &[(&str, &str, &str)] = &[
    // blue-sky
    ("cause", "de lucht blauw|de hemel blauw|de lucht overdag blauw",
     "Luchtmoleculen verstrooien het blauwe licht van de zon sterker dan het rode licht."),
    // blue-sky
    ("cause", "de zonsondergang rood|de lucht bij zonsondergang rood|de avondlucht rood",
     "Bij zonsondergang legt het licht een langere weg door de lucht af, waardoor meer blauw licht verstrooid raakt en vooral rood licht overblijft."),
    // seasons
    ("cause", "er seizoenen|we seizoenen|de seizoenen",
     "Door de schuine stand van de aardas krijgen de beide halfronden in de loop van het jaar afwisselend meer en minder direct zonlicht."),
    // moon-phases
    ("cause", "de maanfasen|de schijngestalten van de maan|de fasen van de maan",
     "Terwijl de maan om de aarde draait, zien we telkens een ander deel van haar door de zon verlichte helft."),
    // what-is-gravity
    ("definition", "zwaartekracht|de zwaartekracht|gravitatie",
     "Zwaartekracht is de aantrekkingskracht tussen voorwerpen met massa."),
    // black-holes
    ("definition", "een zwart gat|zwarte gaten",
     "Een zwart gat is een gebied waaruit zelfs licht door de sterke zwaartekracht niet kan ontsnappen."),
    // galaxy
    ("definition", "een sterrenstelsel|een melkwegstelsel|een galaxie",
     "Een sterrenstelsel bestaat uit sterren, gas en stof die door zwaartekracht bij elkaar worden gehouden."),
    // comets
    ("definition", "een komeet|kometen",
     "Een komeet is een hemellichaam van ijs en stof dat bij nadering van de zon gas en stof kan verliezen."),
    // comets
    ("cause", "een komeet een staart|kometen een staart",
     "Dicht bij de zon verdampt ijs van de komeet en vormen het vrijgekomen gas en stof een staart."),
    // eclipse-snap
    ("both", "een zonsverduistering|een zonne-eclips|een zonsverduistering op aarde",
     "Een zonsverduistering ontstaat wanneer de maan tussen de zon en de aarde door beweegt en haar schaduw op de aarde valt."),
];

fn explanation(question: &str) -> Option<String> {
    let (kind, topic) = [
        ("wat is ", "definition"),
        ("wat zijn ", "definition"),
        ("waarom is ", "cause"),
        ("waarom zijn ", "cause"),
        ("waarom hebben ", "cause"),
        ("waarom heeft ", "cause"),
        ("hoe ontstaan ", "cause"),
        ("hoe ontstaat ", "cause"),
        ("hoe werkt ", "definition"),
    ]
    .into_iter()
    .find_map(|(prefix, kind)| question.strip_prefix(prefix).map(|topic| (kind, topic)))?;
    EXPLANATIONS.iter().find_map(|(category, aliases, answer)| {
        ((*category == kind || *category == "both")
            && aliases.split('|').any(|alias| alias == topic))
        .then(|| (*answer).to_owned())
    })
}

fn conversion(question: &str) -> Option<String> {
    static UNITS: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(concat!(
            r"^hoeveel (millimeter|centimeter|meter|kilometer|seconden|minuten|uur|uren) ",
            r"(?:zitten er in|gaan er in|is|zijn) (een|één|[0-9]{1,5}) ",
            r"(meter|kilometer|minuut|uur|dag|week|minuten|uren|dagen|weken)$"
        ))
        .unwrap()
    });
    let m = UNITS.captures(question)?;
    let count = match &m[2] {
        "een" | "één" => 1,
        digits => digits.parse::<u64>().ok()?,
    };
    let (value, target) = match (&m[3], &m[1]) {
        ("kilometer", "meter") => (count * 1_000, "meter"),
        ("kilometer", "centimeter") => (count * 100_000, "centimeter"),
        ("kilometer", "millimeter") => (count * 1_000_000, "millimeter"),
        ("meter", "centimeter") => (count * 100, "centimeter"),
        ("meter", "millimeter") => (count * 1_000, "millimeter"),
        ("minuut" | "minuten", "seconden") => (count * 60, "seconden"),
        ("uur" | "uren", "minuten") => (count * 60, "minuten"),
        ("uur" | "uren", "seconden") => (count * 3600, "seconden"),
        ("dag" | "dagen", "uur" | "uren") => (count * 24, "uur"),
        ("dag" | "dagen", "minuten") => (count * 1440, "minuten"),
        ("dag" | "dagen", "seconden") => (count * 86400, "seconden"),
        ("week" | "weken", "uur" | "uren") => (count * 168, "uur"),
        ("week" | "weken", "minuten") => (count * 10080, "minuten"),
        ("week" | "weken", "seconden") => (count * 604800, "seconden"),
        _ => return None,
    };
    Some(format!("{value} {target}."))
}

#[pyfunction]
pub(crate) fn public_knowledge(raw: &str) -> Option<String> {
    if raw.len() > 200 || raw.chars().any(char::is_control) {
        return None;
    }
    let lower = raw.trim().to_lowercase();
    let (head, tail) = lower.split_once('?').unwrap_or((&lower, ""));
    let tail = tail.trim();
    let question = head.trim_end_matches('.').trim_end();
    let question = question.strip_prefix("eva, ").unwrap_or(question);
    if tail.is_empty()
        || matches!(
            tail.trim_end_matches('.'),
            "antwoord kort"
                | "antwoord in één zin"
                | "antwoord in een zin"
                | "antwoord met één korte zin"
        )
    {
        if let Some(answer) = explanation(question) {
            return Some(answer);
        }
    }
    let answer = conversion(question)?;
    match tail.trim_end_matches('.') {
        "alleen het getal" => Some(answer.split_once(' ')?.0.to_owned()),
        ""
        | "antwoord kort"
        | "antwoord in één zin"
        | "antwoord in een zin"
        | "zonder uitleg"
        | "alleen de uitkomst"
        | "alleen het antwoord"
        | "antwoord met één korte zin" => Some(answer),
        _ => None,
    }
}

#[pyfunction]
pub(crate) fn public_knowledge_answer(
    turn: &Obj<'_>,
    recent: &Obj<'_>,
) -> PyResult<Option<String>> {
    if !plain_private(turn)? {
        return Ok(None);
    }
    let direct = turn.py().import("eva.application.direct_contact")?;
    let raw = turn.getattr("text")?;
    let words = direct
        .call_method1("routing_text", (&raw,))?
        .extract::<String>()?;
    let Some(answer) = public_knowledge(&words) else {
        return Ok(None);
    };
    if direct
        .call_method1("after_unbound_turn", (&raw,))?
        .is_truthy()?
        || turn
            .py()
            .import("eva.application.guest_conversation")?
            .call_method1("guest_turn", (turn,))?
            .is_truthy()?
        || needs_context(recent)?
    {
        return Ok(None);
    }
    Ok(Some(answer))
}

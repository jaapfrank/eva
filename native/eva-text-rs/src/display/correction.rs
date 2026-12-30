//! A name assigned to a photo is never an implicit enrollment request.
use super::*;
use regex::Regex;
use std::sync::LazyLock;
macro_rules! pattern {
    ($name:ident,$value:expr) => {
        static $name: LazyLock<Regex> =
            LazyLock::new(|| Regex::new($value).expect("camera correction syntax"));
    };
}
pattern!(
    DIRECT,
    r"(?i)^(?:(?:dat|dit|die|het|hij|zij|ze) (?:is|was)|op (?:de|deze|die) foto (?:staat|stond)) (.+)$"
);
pattern!(REMEMBER, r"(?i)^onthoud (.+) als bekende$");
pattern!(NAME, r"^\p{L}+(?:[-\u{2019}']\p{L}+)?$");
pattern!(
    RELATION,
    r"(?i)^(\p{L}+(?:[-\u{2019}']\p{L}+)?),? (?:(?:de|mijn|onze) )?(buurman|buurvrouw|collega|vriend|vriendin|oppas)$"
);
pattern!(PREFIX, r"^(?:(?:nee|neen|fout|eva)[,!. ]+)+");
pattern!(
    MISTAKE,
    r"^(?:(?:dat|dit|het) (?:was|is) )?[\w '\u{2019}-]+ niet[,!.]+ ((?:dat|dit|het) (?:is|was|ben) )"
);
pattern!(SELF, r"^(dat ben ik|dit ben ik|dat was ik|dit was ik), niet [\w '\u{2019}-]+$");
pattern!(INSTEAD, r"^(?:dat is |dit is |het is )?niet [\w '\u{2019}-]+,? maar ");
pattern!(NEGATIVE, r"\bniet\b|\bklopt niet\b|^nee\b");
fn squash(text: &str) -> String {
    text.split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .trim_matches([' ', '.', '!', ',', '\u{2026}'])
        .into()
}
fn words(v: &Obj) -> PyResult<String> {
    Ok(squash(&folded(v)?))
}
#[pyfunction]
fn camera_visitor(text: &str) -> Option<(String, bool)> {
    if text.chars().count() > 160 {
        return None;
    }
    let raw = squash(text);
    let request = REMEMBER.captures(&raw);
    let direct = if request.is_none() { DIRECT.captures(&raw) } else { None };
    let value = request.as_ref().or(direct.as_ref()).map_or(raw.as_str(), |m| &m[1]);
    let matched = RELATION.captures(value);
    let (name, suffix) = if let Some(m) = &matched {
        (&m[1], format!(" de {}", m[2].to_lowercase()))
    } else if NAME.is_match(value)
        && (request.is_some() || (direct.is_some() && value.chars().next()?.is_uppercase()))
    {
        (value, String::new())
    } else {
        return None;
    };
    if !(2..=32).contains(&name.chars().count())
        || matches!(
            name.to_lowercase().as_str(),
            "nee"
                | "niet"
                | "niemand"
                | "iemand"
                | "geen"
                | "de"
                | "een"
                | "die"
                | "dit"
                | "dat"
                | "hij"
                | "zij"
                | "ik"
                | "jij"
                | "onze"
                | "mijn"
                | "misschien"
                | "wellicht"
                | "denk"
                | "wel"
                | "onbekend"
                | "onbekende"
                | "geenidee"
                | "wie"
                | "welke"
                | "alleen"
                | "geennaam"
        )
    {
        return None;
    }
    let mut chars = name.chars();
    Some((format!("{}{}{suffix}", chars.next()?.to_uppercase(), chars.as_str()), request.is_some()))
}

#[pyfunction]
fn camera_target<'p>(text: &Obj<'p>, people: &Obj<'p>, sender: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    let w = words(text)?;
    if w.contains('?') || w.chars().count() > 160 {
        return Ok(None);
    }
    let w = PREFIX.replace(&w, "");
    let w = MISTAKE.replace(&w, "$1");
    let w = SELF.replace(&w, "$1");
    if matches!(
        w.as_ref(),
        "ik" | "mij"
            | "dat ben ik"
            | "dit ben ik"
            | "dat was ik"
            | "dit was ik"
            | "ik ben het"
            | "die ben ik"
    ) {
        return Ok(Some(sender.clone()));
    }
    let w = INSTEAD.replace(&w, "");
    let direct = DIRECT.captures(&w);
    let name = direct.as_ref().map_or(w.as_ref(), |m| m[1].trim());
    let mut candidate = None;
    for member in people.try_iter()? {
        let member = member?;
        let person = member.cast::<PyDict>()?;
        if get(person, "status")?.eq("active")?
            && !get(person, "role")?.eq("gast")?
            && person.get_item("display_name")?.map(|n| words(&n)).transpose()?.unwrap_or_default() == name
        {
            if candidate.is_some() {
                return Ok(None);
            }
            candidate = Some(member)
        }
    }
    Ok(candidate)
}

#[pyfunction]
fn camera_response<'p>(text: &Obj<'p>) -> PyResult<Map<'p>> {
    let raw = text.extract::<&str>()?;
    let w = words(text)?;
    let visitor = camera_visitor(raw);
    let direct = DIRECT.is_match(&w);
    let linked = visitor.is_some() || direct || w.ends_with(" ben ik");
    Ok(kw!(
        text.py(),
        possible = linked
            || NAME.is_match(raw.trim_matches([' ', '.', '!', ',']))
            || w.starts_with("nee ")
            || w.starts_with("nee,"),
        visitor = visitor,
        linked = linked,
        short = matches!(w.as_str(), "ik" | "mij"),
        negative = NEGATIVE.is_match(&w),
        clarify = direct || raw.split_whitespace().take(5).count() <= 4
    ))
}

#[pyfunction]
fn camera_known(label: &Obj, remember: bool, assigned: bool, people: &Obj) -> PyResult<Option<String>> {
    let raw = label.extract::<String>()?;
    if remember || assigned || !NAME.is_match(&raw) {
        return Ok(Some(raw));
    }
    let name = words(label)?;
    let mut candidate = None;
    for person in people.try_iter()? {
        let p = person?.cast_into::<PyDict>()?;
        if get(&p, "status")?.eq("active")? && get(&p, "role")?.eq("bekende")? {
            let display = get(&p, "display_name")?;
            if !display.is_none() && words(&display)?.split(" de ").next() == Some(name.as_str()) {
                if candidate.is_some() {
                    return Ok(None);
                }
                candidate = Some(display.extract::<String>()?)
            }
        }
    }
    Ok(candidate.or(Some(raw)))
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(camera_response, m)?)?;
    m.add_function(wrap_pyfunction!(camera_target, m)?)?;
    m.add_function(wrap_pyfunction!(camera_visitor, m)?)?;
    m.add_function(wrap_pyfunction!(camera_known, m)?)
}

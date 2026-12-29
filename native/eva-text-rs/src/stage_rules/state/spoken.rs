//! Parse spoken stage edits once, then use the same manager mutations as dashboard requests.
use super::*;
// Bounded word scan avoids compiling a repeated Unicode character class on a cold voice turn.
fn dismiss(text: &str) -> bool {
    let boundary = |c: char| c != '_' && separator(c);
    for (i, verb) in text
        .match_indices("haal")
        .chain(text.match_indices("doe"))
        .chain(text.match_indices("verberg"))
        .chain(text.match_indices("sluit"))
    {
        let rest = &text[i + verb.len()..];
        if text[..i].chars().next_back().is_some_and(|c| !boundary(c)) || !rest.chars().next().is_some_and(boundary) {
            continue;
        }
        let mut start = false;
        for (pos, c) in rest.char_indices().take(37) {
            if boundary(c) && !c.is_whitespace() {
                break;
            }
            if start
                && !boundary(c)
                && ["weg", "kaart", "kaarten", "overzicht"]
                    .iter()
                    .any(|w| rest[pos..].strip_prefix(*w).is_some_and(|tail| tail.chars().next().is_none_or(boundary)))
            {
                return true;
            }
            start = c.is_whitespace();
        }
    }
    false
}
static ADD: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(?:zet|voeg|plaats|schrijf)\s+(.{1,200}?)\s+(?:op|aan|bij)\s+(?:de\s+)?boodschappen(?:lijst|lijstje)?\b")
        .expect("shopping add")
});
static REMOVE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)\b(?:haal|verwijder|streep)\s+(.{1,200}?)\s+(?:van|uit|door\s+op)\s+(?:de\s+)?boodschappen(?:lijst|lijstje)?\b",
    )
    .expect("shopping remove")
});
static SPLIT: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\s*(?:,|\ben\b)\s*").expect("item separator"));
static PREFIX: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(?i)^(?:een|wat|nog|ook|graag)\s+").expect("item prefix"));

#[pyfunction]
fn stage_spoken<'p>(mgr: &Obj<'p>, text: &str, speaker: &str, private: bool, now: &Obj<'p>) -> PyResult<Vec<String>> {
    let py = mgr.py();
    let sample = text.chars().take(360).collect::<String>();
    let lower = folded(&PyString::new(py, &sample))?;
    let shopping = lower.contains("boodschap");
    let mut effects = vec![];
    if !shopping
        && (any(
            &lower,
            &[
                "haal maar weg",
                "haal weg",
                "sluit kaart",
                "sluit de kaart",
                "verberg kaart",
                "verberg het overzicht",
                "maak het scherm leeg",
                "alleen eva",
            ],
        ) || dismiss(&lower))
    {
        mgr.call_method("dismiss_conjured_card", ("all",), Some(&dict!(py, allow_private = private, now = now)))?;
        return Ok(vec!["~ kaarten verborgen".into()]);
    }
    let show = |kind: &str| mgr.call_method("conjure_card", (kind,), Some(&dict!(py, now = now)));
    if shopping {
        if let Some(add) = ADD.captures(&sample) {
            for raw in SPLIT.split(&add[1]).take(8) {
                let item = PREFIX.replace(raw.trim(), "");
                let label = item.trim_matches([' ', '.', '!', '?']);
                if (2..=80).contains(&label.chars().count()) {
                    let added = invoke!(mgr, add_shopping_item, label = label, added_by = speaker, now = now);
                    effects.push(format!("+ {}", added.getattr("label")?.str()?));
                }
            }
        }
        if let Some(remove) = REMOVE.captures(&sample) {
            let label = remove[1].trim_matches([' ', '.', '!', '?']);
            let kwargs = dict!(py, target = label, action = "remove", now = now);
            match mgr.call_method("toggle_or_remove_shopping_item", (), Some(&kwargs)).and_then(|_| show("shopping_list")) {
                Ok(_) => effects.push(format!("- {label}")),
                Err(e) if e.is_instance_of::<PyValueError>(py) => {}
                Err(e) => return Err(e),
            }
        }
        if effects.is_empty() && any(&lower, &["laat", "toon", "zien", "tover", "staat er", "welke", "lees"]) {
            show("shopping_list")?;
            effects.push("✨ boodschappenlijst".into());
        }
    }
    if private
        && (any(&lower, &["kookdag", "wie kookt", "gezinsdag", "gezinsagenda"])
            || any(&lower, &["planning", "agenda"]) && any(&lower, &["laat", "toon", "zien", "tover", "scherm"]))
    {
        show("household_today")?;
        effects.push("✨ gezinsdag".into());
    }
    if any(&lower, &["huisoverzicht", "kamers zien", "toon kamers", "laat het huis zien", "cast zien"]) {
        show("home_overview")?;
        effects.push("✨ huisoverzicht".into());
    }
    if private && any(&lower, &["bezoekers zien", "toon bezoekers", "wie stond er aan de deur"]) {
        show("visitors_review")?;
        effects.push("✨ bezoekers".into());
    }
    Ok(effects)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(stage_spoken, m)?)
}

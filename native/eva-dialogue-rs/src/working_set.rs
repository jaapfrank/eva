//! Bounded working cards and on-demand skill selection. The host owns the
//! lock, file checks, YAML decoder and the shared credential detector.
use super::Obj;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString};
use std::cmp::Reverse;
use std::collections::HashSet;

type Dict<'p> = Bound<'p, PyDict>;
type Limits = (usize, usize);
const ENV: &str = "environment_and_active_jobs";
const PREFS: &str = "person_preferences";

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(working_person_key, m)?)?;
    m.add_function(wrap_pyfunction!(working_cards, m)?)?;
    m.add_function(wrap_pyfunction!(working_edit, m)?)?;
    m.add_function(wrap_pyfunction!(working_status, m)?)?;
    m.add_function(wrap_pyfunction!(working_prefix, m)?)?;
    m.add_function(wrap_pyfunction!(working_skill_fields, m)?)?;
    m.add_function(wrap_pyfunction!(working_list, m)?)?;
    m.add_function(wrap_pyfunction!(working_catalog, m)?)?;
    m.add_function(wrap_pyfunction!(working_rank, m)?)
}

fn space(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}')
}
fn compact(s: &str) -> String {
    s.split(space).filter(|w| !w.is_empty()).collect::<Vec<_>>().join(" ")
}
fn cut(s: &str, limit: usize) -> &str {
    s.char_indices().nth(limit).map_or(s, |(i, _)| &s[..i])
}
fn lines(s: &str) -> impl Iterator<Item = &str> {
    s.split(['\n', '\r', '\x0b', '\x0c', '\x1c', '\x1d', '\x1e', '\u{85}', '\u{2028}', '\u{2029}'])
        .filter(|s| !s.trim_matches(space).is_empty())
}

#[pyfunction]
fn working_person_key(raw: &str) -> String {
    let key = raw.trim_matches(space);
    let lower = key.to_lowercase();
    if matches!(lower.as_str(), "" | "owner" | "eigenaar" | "gezinshoofd")
        || key.starts_with("owner-")
        || key == "dashboard:owner"
    {
        return "owner".into();
    }
    let mut slug = String::new();
    let mut separator = false;
    for c in lower.chars() {
        if c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, '_' | ':' | '-') {
            slug.push(c);
            separator = false;
        } else if !separator {
            slug.push('_');
            separator = true;
        }
    }
    let slug = slug.trim_matches(['_', ':']);
    if slug.is_empty() || slug == "owner" {
        return "owner".into();
    }
    if slug.starts_with("person:") {
        cut(slug, 72).into()
    } else {
        format!("person:{}", cut(slug, 65))
    }
}

// Loading counts valid entries. Rendering counts source slots and clips
// individual lines without changing what is persisted on the next edit.
fn clean_rows(raw: Option<Obj<'_>>, count: usize, width: Option<usize>) -> PyResult<Vec<String>> {
    let mut rows = Vec::new();
    let Some(value) = raw else { return Ok(rows) };
    let Ok(items) = value.cast::<PyList>() else {
        return Ok(rows);
    };
    for item in items.iter().take(if width.is_some() { count } else { usize::MAX }) {
        if rows.len() == count {
            break;
        }
        if let Ok(s) = item.cast::<PyString>() {
            let s = s.to_str()?.trim_matches(space);
            if !s.is_empty() {
                rows.push(width.map_or(s, |n| cut(s, n)).to_owned());
            }
        }
    }
    Ok(rows)
}

#[pyfunction]
fn working_cards<'p>(
    raw: &Dict<'p>,
    env_count: usize,
    person_count: usize,
) -> PyResult<(Vec<String>, Dict<'p>)> {
    let env = clean_rows(raw.get_item(ENV)?, env_count, None)?;
    let prefs = PyDict::new(raw.py());
    if let Some(raw_prefs) = raw.get_item(PREFS)? {
        if let Ok(data) = raw_prefs.cast::<PyDict>() {
            for (key, value) in data.iter() {
                if let Ok(key) = key.cast::<PyString>() {
                    let items = clean_rows(Some(value), person_count, None)?;
                    if !items.is_empty() {
                        prefs.set_item(working_person_key(key.to_str()?), items)?;
                    }
                }
            }
        }
    }
    Ok((env, prefs))
}

fn used(items: &[String]) -> usize {
    items.iter().map(|s| s.chars().count()).sum::<usize>() + items.len().saturating_sub(1) * 3
}
fn topic(s: &str) -> &str {
    s.split_once(':').map_or("", |(prefix, _)| prefix.trim_matches(space))
}
fn edit(
    items: &mut Vec<String>,
    operation: &str,
    entry: &str,
    query: &str,
    (count, max): Limits,
    secret: &Obj<'_>,
) -> PyResult<(bool, String)> {
    let clean = compact(entry);
    let contains = |s: &str| secret.call1((s,))?.is_truthy();
    if !clean.is_empty() && contains(&clean)? {
        return Ok((false,"Geweigerd: sla nooit ruwe API-sleutels, tokens of wachtwoorden op in het werkgeheugen (gebruik de kluis).".into()));
    }
    let target = compact(query).to_lowercase();
    let lower = clean.to_lowercase();
    if operation == "verwijder_regel" {
        let term = if target.is_empty() { lower } else { target };
        if term.is_empty() {
            return Ok((
                false,
                "Geef een zoekterm of tekst op om een regel uit de kaart te verwijderen.".into(),
            ));
        }
        let before = items.len();
        items.retain(|s| !s.to_lowercase().contains(&term));
        let removed = before - items.len();
        return Ok(if removed == 0 {
            (false, format!("Geen regel gevonden met '{}'.", cut(&term, 60)))
        } else {
            (true, format!("{removed} regel(s) opgeschoond."))
        });
    }
    if operation == "vervang_hele_kaart" {
        let mut seen = HashSet::new();
        let mut fresh = Vec::new();
        for line in lines(entry).take(count) {
            let line = compact(line.trim_start_matches(['-', '*', '•', ' ']));
            if contains(&line)? {
                return Ok((false, "Geweigerd: ruwe secret gedetecteerd.".into()));
            }
            if seen.insert(line.to_lowercase()) {
                fresh.push(line);
            }
        }
        let size = used(&fresh);
        if size > max {
            return Ok((
                false,
                format!("Kaart overschrijdt de limiet ({size}/{max} tekens). Maak de punten compacter."),
            ));
        }
        *items = fresh;
        return Ok((true, format!("Kaart vervangen ({} regels, {size}/{max} tekens).", items.len())));
    }
    if clean.is_empty() {
        return Ok((false, "Geef een concrete tekst op voor het werkgeheugen.".into()));
    }
    let prefix = topic(&lower);
    let by_topic = prefix.chars().count() >= 4;
    let selected = items.iter().position(|s| {
        let old = s.to_lowercase();
        (!target.is_empty() && old.contains(&target)) || (by_topic && topic(&old) == prefix) || old == lower
    });
    let old_len = selected.map_or(0, |i| items[i].chars().count());
    if selected.is_none() && items.len() >= count {
        return Ok((
            false,
            format!(
                "Kaart telt al het maximum van {count} regels. Verwijder of bundel eerst afgeronde punten."
            ),
        ));
    }
    let size = used(items) - old_len
        + clean.chars().count()
        + if selected.is_none() && !items.is_empty() { 3 } else { 0 };
    if size > max {
        return Ok((false,format!("Limiet bereikt ({size}/{max} tekens). Schoon eerst afgeronde klussen op of formuleer korter.")));
    }
    let verb = if let Some(i) = selected {
        items[i] = clean;
        "bijgewerkt"
    } else {
        items.push(clean);
        "toegevoegd"
    };
    Ok((true, format!("Werkgeheugen {verb} ({size}/{max} tekens in gebruik).")))
}
fn card<'p>(py: Python<'p>, items: Vec<String>, max: usize) -> PyResult<Dict<'p>> {
    let result = PyDict::new(py);
    result.set_item("used_chars", used(&items))?;
    result.set_item("items", items)?;
    result.set_item("max_chars", max)?;
    Ok(result)
}
#[pyfunction]
fn working_edit<'p>(
    doc: &Dict<'p>,
    operation: &str,
    entry: &str,
    query: &str,
    limits: Limits,
    secret: &Obj<'_>,
    person: Option<&str>,
) -> PyResult<Dict<'p>> {
    let key = person.map(working_person_key);
    let (parent, field) = if let Some(name) = &key {
        (doc.as_any().get_item(PREFS)?.cast_into::<PyDict>()?, name.as_str())
    } else {
        (doc.clone(), ENV)
    };
    let mut items =
        parent.get_item(field)?.map(|x| x.extract::<Vec<String>>()).transpose()?.unwrap_or_default();
    let (ok, msg) = edit(&mut items, operation, entry, query, limits, secret)?;
    if ok {
        if key.is_some() && items.is_empty() {
            if parent.contains(field)? {
                parent.del_item(field)?;
            }
        } else {
            parent.set_item(field, &items)?;
        }
    }
    let result = card(doc.py(), items, limits.1)?;
    result.set_item("ok", ok)?;
    result.set_item("card", if key.is_some() { PREFS } else { ENV })?;
    if let Some(k) = key {
        result.set_item("person_key", k)?;
    }
    result.set_item("summary_nl", &msg)?;
    result.set_item("message_nl", msg)?;
    Ok(result)
}
#[pyfunction]
fn working_status<'p>(
    doc: &Dict<'p>,
    skills: &Bound<'p, PyList>,
    env_max: usize,
    pref_max: usize,
    person: Option<&str>,
) -> PyResult<Dict<'p>> {
    let py = doc.py();
    let response = PyDict::new(py);
    let env = doc.as_any().get_item(ENV)?.extract::<Vec<String>>()?;
    let prefs = doc.as_any().get_item(PREFS)?.cast_into::<PyDict>()?;
    let scoped = PyDict::new(py);
    if let Some(person) = person {
        let key = working_person_key(person);
        let items =
            prefs.get_item(&key)?.map(|x| x.extract::<Vec<String>>()).transpose()?.unwrap_or_default();
        scoped.set_item(key, card(py, items, pref_max)?)?;
    } else {
        for (k, v) in prefs.iter() {
            scoped.set_item(k, card(py, v.extract()?, pref_max)?)?;
        }
    }
    response.set_item("ok", true)?;
    response.set_item("contract", doc.as_any().get_item("contract")?)?;
    response.set_item(
        "summary_nl",
        format!(
            "Werkgeheugen geladen ({} klus/omgevingsregels, {} herbruikbare skills).",
            env.len(),
            skills.len()
        ),
    )?;
    response.set_item(ENV, card(py, env, env_max)?)?;
    response.set_item(PREFS, scoped)?;
    response.set_item("skills_count", skills.len())?;
    response.set_item("skills", skills)?;
    Ok(response)
}

#[pyfunction]
fn working_prefix(raw: &Dict<'_>, person: &str, env_count: usize, person_count: usize) -> PyResult<String> {
    let mut sections = Vec::new();
    if person == "owner" {
        let env = clean_rows(raw.get_item(ENV)?, env_count, Some(280))?;
        if !env.is_empty() {
            sections.push(format!("Kaart 1 — Omgeving & lopende klussen (door jou zelf actueel gehouden via `beheer_werkgeheugen_en_skills`):\n  - {}",env.join("\n  - ")));
        }
    }
    if let Some(data) = raw.get_item(PREFS)? {
        if let Ok(prefs) = data.cast::<PyDict>() {
            let prefs = clean_rows(prefs.get_item(person)?, person_count, Some(240))?;
            if !prefs.is_empty() {
                sections.push(format!(
                    "Kaart 2 — Werkvoorkeuren voor deze persoon ({person}, strikt persoonlijk):\n  - {}",
                    prefs.join("\n  - ")
                ));
            }
        }
    }
    Ok(sections.join("\n"))
}

// Python's word boundaries include digits and underscores. Short triggers
// such as "x" must not load a skill merely because "taxi" occurs in a turn.
fn word(c: char) -> bool {
    c == '_' || c.is_alphanumeric()
}
fn words<'a>(s: &'a str, skip: &'a HashSet<String>) -> impl Iterator<Item = &'a str> {
    s.split(|c| !word(c)).filter(move |s| s.chars().count() >= 3 && !skip.contains(*s))
}
fn hits(query: &str, needle: &str) -> bool {
    if needle.is_empty() {
        return false;
    }
    if needle.chars().count() >= 3 {
        return query.contains(needle);
    }
    let start = needle.starts_with(word);
    let end = needle.ends_with(word);
    query.match_indices(needle).any(|(i, _)| {
        let prev = query[..i].chars().next_back().is_some_and(word);
        let next = query[i + needle.len()..].chars().next().is_some_and(word);
        prev != start && next != end
    })
}
#[pyfunction]
fn working_skill_fields(
    title: &str,
    summary: &str,
    body: &str,
    sid: &str,
    raw: &Obj<'_>,
    dropin: bool,
    skip: HashSet<String>,
    secret: &Obj<'_>,
) -> PyResult<Option<(String, String, Vec<String>)>> {
    let title = compact(title);
    let title = if dropin && title.is_empty() { sid } else { cut(&title, 100) };
    let desc = if dropin && summary.trim_matches(space).is_empty() {
        lines(body).next().map_or(title, |s| s.trim_start_matches(['#', ' ']))
    } else if !dropin && summary.is_empty() {
        title
    } else {
        summary
    };
    let desc = compact(desc);
    let desc = if dropin && desc.is_empty() { title } else { cut(&desc, 200) };
    let protected = |s: &str| secret.call1((s,))?.is_truthy();
    if protected(title)? || protected(desc)? {
        return Ok(None);
    }
    let mut triggers = Vec::new();
    let mut count = 0;
    let mut add = |s: &str| -> PyResult<bool> {
        let s = s.trim_matches(space);
        if s.is_empty() {
            return Ok(true);
        }
        // Check the whole submitted list, including any surplus entries.
        if !dropin && protected(s)? {
            return Ok(false);
        }
        if count < 10 {
            count += 1;
            let value = cut(&s.to_lowercase(), 60).to_owned();
            if dropin && protected(&value)? {
                return Ok(false);
            }
            if !triggers.contains(&value) {
                triggers.push(value);
            }
        }
        Ok(true)
    };
    if let Ok(s) = raw.cast::<PyString>() {
        for value in s.to_str()?.split([',', ';', '\n']) {
            if !add(value)? {
                return Ok(None);
            }
        }
    } else if !dropin || raw.is_instance_of::<PyList>() {
        for v in raw.try_iter()?.take(if dropin { 10 } else { usize::MAX }) {
            let v = v?;
            if (!dropin || v.is_instance_of::<PyString>()) && !add(v.str()?.to_str()?)? {
                return Ok(None);
            }
        }
    }
    if triggers.is_empty() {
        let text = if dropin { format!("{title} {desc}") } else { title.to_owned() }.to_lowercase();
        for w in words(&text, &skip).take(5) {
            if !dropin || !triggers.iter().any(|t| t == w) {
                triggers.push(w.to_owned());
            }
        }
    }
    Ok(Some((title.into(), desc.into(), triggers)))
}

fn text(row: &Dict<'_>, key: &str) -> PyResult<String> {
    if let Some(value) = row.get_item(key)? {
        if value.is_truthy()? {
            return Ok(value.str()?.to_str()?.into());
        }
    }
    Ok(String::new())
}
fn sorted_rows<'p>(index: &Dict<'p>) -> PyResult<Vec<(String, Dict<'p>)>> {
    let mut rows = Vec::with_capacity(index.len());
    for (_, r) in index.iter() {
        let r = r.cast_into::<PyDict>()?;
        if let Some(id) = r.get_item("skill_id")? {
            if !id.is_truthy()? {
                continue;
            }
            rows.push((text(&r, "updated_at")?, r));
        }
    }
    rows.sort_by(|a, b| b.0.cmp(&a.0));
    Ok(rows)
}

#[pyfunction]
fn working_list<'p>(index: &Dict<'p>) -> PyResult<Vec<Dict<'p>>> {
    let py = index.py();
    let mut results = Vec::with_capacity(index.len());
    for (date, row) in sorted_rows(index)? {
        let item = PyDict::new(py);
        for key in ["skill_id", "title", "summary"] {
            item.set_item(key, text(&row, key)?)?;
        }
        let triggers = PyList::empty(py);
        if let Some(values) = row.get_item("triggers")? {
            if values.is_truthy()? {
                for v in values.try_iter()? {
                    triggers.append(v?)?;
                }
            }
        }
        item.set_item("triggers", triggers)?;
        for (key, default) in [("version", 1), ("usage_count", 0)] {
            if let Some(value) = row.get_item(key)? {
                if value.is_truthy()? {
                    item.set_item(key, py.get_type::<pyo3::types::PyInt>().call1((value,))?)?;
                    continue;
                }
            }
            item.set_item(key, default)?;
        }
        item.set_item("updated_at", date)?;
        results.push(item);
    }
    Ok(results)
}

#[pyfunction]
fn working_catalog(index: &Dict<'_>) -> PyResult<String> {
    let mut parts = Vec::new();
    for (_, row) in sorted_rows(index)?.into_iter().take(12) {
        let mut triggers = Vec::new();
        if let Some(values) = row.get_item("triggers")? {
            if values.is_truthy()? {
                for v in values.try_iter()?.take(3) {
                    triggers.push(v?.extract::<String>()?);
                }
            }
        }
        let triggers = triggers.join(", ");
        let sep = if triggers.is_empty() { "" } else { ": " };
        parts.push(format!("{} ({}{sep}{triggers})", text(&row, "skill_id")?, text(&row, "title")?));
    }
    Ok(parts.join(" ; "))
}

fn score(
    query: &str,
    tokens: &HashSet<&str>,
    sid: &str,
    row: &Dict<'_>,
    skip: &HashSet<String>,
) -> PyResult<usize> {
    let title = text(row, "title")?.to_lowercase();
    let summary = text(row, "summary")?.to_lowercase();
    let mut score = if hits(query, sid) { 80 } else { 0 };
    if title.chars().count() >= 4 && query.contains(&title) {
        score += 70;
    }
    if let Some(triggers) = row.get_item("triggers")? {
        if triggers.is_truthy()? {
            for trigger in triggers.try_iter()? {
                let t = trigger?.str()?.to_str()?.trim_matches(space).to_lowercase();
                if hits(query, &t) {
                    score += if t.contains(' ') { 45 } else { 30 };
                } else {
                    let n = words(&t, skip).filter(|w| tokens.contains(*w)).collect::<HashSet<_>>().len();
                    if n >= 2 {
                        score += 18 * n;
                    }
                }
            }
        }
    }
    let relevant = words(&title, skip)
        .chain(words(&summary, skip))
        .chain(sid.split(['_', '-']))
        .filter(|w| tokens.contains(*w))
        .collect::<HashSet<_>>();
    Ok(score + 12 * relevant.len())
}

#[pyfunction]
fn working_rank<'p>(
    query: &str,
    limit: usize,
    skip: HashSet<String>,
    load: &Obj<'p>,
    snapshot: Option<Dict<'p>>,
) -> PyResult<Vec<(usize, Dict<'p>)>> {
    let query = query.trim_matches(space).to_lowercase();
    if query.chars().count() < 4 {
        return Ok(Vec::new());
    }
    let tokens = words(&query, &skip).collect::<HashSet<_>>();
    if tokens.is_empty() {
        return Ok(Vec::new());
    }
    let data = match snapshot {
        Some(index) => index,
        None => load.call0()?.cast_into::<PyDict>()?,
    };
    let mut ranked = Vec::new();
    for (sid, row) in data.iter() {
        let row = row.cast_into::<PyDict>()?;
        let score = score(&query, &tokens, sid.extract::<&str>()?, &row, &skip)?;
        if score >= 28 {
            ranked.push(((Reverse(score), text(&row, "updated_at")?), row));
        }
    }
    ranked.sort_by(|a, b| a.0.cmp(&b.0));
    Ok(ranked.into_iter().take(limit.max(1)).map(|((Reverse(score), _), row)| (score, row)).collect())
}

//! Select complete, ordered targets from a single pass over policy-admitted lamps.
use super::*;
use crate::relevance::{folded, separator};
use std::collections::HashMap;

fn room_token(label: &str, alias: &str) -> bool {
    label.match_indices(alias).any(|(i, _)| {
        label[..i].chars().next_back().is_none_or(separator)
            && label[i + alias.len()..]
                .chars()
                .next()
                .is_none_or(separator)
    })
}

struct Target<'p> {
    all: bool,
    slug: String,
    aliases: Vec<String>,
    found: Dict<'p>,
}

#[pyfunction]
fn voice_light_targets<'p>(
    rows: &Bound<'p, PyAny>,
    parts: Vec<String>,
    rooms: HashMap<String, Vec<String>>,
) -> PyResult<Dict<'p>> {
    let py = rows.py();
    let empty = || PyDict::new(py);
    let mut targets = Vec::with_capacity(parts.len());
    for part in &parts {
        let all = matches!(part.as_str(), "" | "huis" | "alles" | "all" | "thuis");
        if all && parts.len() != 1 {
            return Ok(empty());
        }
        let aliases = if rooms.values().any(|names| names.contains(part)) {
            rooms
                .get(part)
                .cloned()
                .unwrap_or_else(|| vec![part.clone()])
        } else {
            Vec::new()
        };
        targets.push(Target {
            all,
            slug: part
                .strip_prefix("light.")
                .unwrap_or(part)
                .replace(' ', "_"),
            aliases,
            found: empty(),
        });
    }

    for row in rows.try_iter()? {
        let (id, name, available): (String, String, bool) = row?.extract()?;
        let Some(slug) = id.strip_prefix("light.") else {
            return Ok(empty());
        };
        let name_key = folded(py, &name)?;
        let exact = name_key.replace(' ', "_");
        let label = format!("{} {}", folded(py, slug)?, name_key);
        for target in &targets {
            if target.all
                || target.slug == slug
                || target.slug == exact
                || target.aliases.iter().any(|s| room_token(&label, s))
            {
                if !available {
                    return Ok(empty());
                }
                target.found.set_item(&id, &name)?;
            }
        }
    }
    let selected = empty();
    for target in targets {
        if target.found.is_empty()
            || (!target.all && target.aliases.is_empty() && target.found.len() > 1)
        {
            return Ok(empty());
        }
        for (id, name) in target.found.iter() {
            selected.set_item(id, name)?;
        }
    }
    Ok(selected)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(voice_light_targets, m)?)
}

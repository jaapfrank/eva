//! Home Assistant discovery. Keep the original row objects and their order on ties.
use super::relevance::{folded, separator};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};
use std::cmp::Reverse;
use std::collections::HashSet;

fn boundary(c: char) -> bool { c != '_' && separator(c) }

// A short room code is not an arbitrary infix ("mb" in "combimagnetron").
// Treat HA underscores as separators; accept Dutch compounds such as hallamp.
fn room_match(text:&str, alias:&str) -> bool {
    if alias.len()>4 {return text.contains(alias);}
    !alias.is_empty() && text.match_indices(alias).any(|(i,_)| {
        let rest = &text[i+alias.len()..];
        text[..i].chars().next_back().is_none_or(separator)
            && (rest.chars().next().is_none_or(separator) ||
                ["lamp","licht","verlichting","spot","thermostaat","sensor","schakelaar","plafond","deur","raam","pad","hek","huis","bank","poort","kast","camera","pomp","tafel","scherm"]
                    .iter().any(|suffix| rest.starts_with(*suffix)))
    })
}

#[pyfunction]
fn ha_room(text: &str, rooms: &Bound<'_,PyDict>) -> PyResult<String> {
    for (name, aliases) in rooms.iter() {
        for alias in aliases.try_iter()? {
            let alias = alias?;
            let word = alias.extract::<&str>()?;
            if !word.is_empty() && text.match_indices(word).any(|(i, _)| {
                text[..i].chars().next_back().is_none_or(boundary)
                    && text[i+word.len()..].chars().next().is_none_or(boundary)
            }) { return name.extract(); }
        }
    }
    Ok(String::new())
}

#[pyfunction]
fn ha_query<'p>(raw: &str, rooms: &Bound<'p,PyDict>, stop: &Bound<'p,PyAny>) -> PyResult<(String,Bound<'p,PyTuple>)> {
    let py = rooms.py();
    let mut canonical = raw.to_owned();
    let mut expanded = vec![canonical.clone()];
    for word in raw.split(boundary) {
        if word.chars().nth(1).is_some() && !stop.contains(word)? {
            expanded.push(word.to_owned());
        }
    }
    for (name, aliases) in rooms.iter() {
        let name = name.extract::<&str>()?;
        let aliases: Vec<String> = aliases.extract()?;
        // Expand aliases using the same short-code rules as entity scoring.
        if raw == name || aliases.iter().any(|a| room_match(raw,a)) {
            if canonical == raw { canonical = name.to_owned(); }
            expanded.extend(aliases);
        }
    }
    let mut seen = HashSet::new();
    let unique = expanded.iter().filter(|s| !s.is_empty() && seen.insert(s.as_str()));
    Ok((canonical,PyTuple::new(py, unique.collect::<Vec<_>>())?))
}

fn field(row: &Bound<'_,PyAny>, key: &str) -> PyResult<String> {
    let value = if let Ok(dict) = row.cast::<PyDict>() {
        let Some(v) = dict.get_item(key)? else {return Ok(String::new())};
        v
    } else {row.call_method1("get",(key,))?};
    if !value.is_truthy()? {return Ok(String::new());}
    value.str()?.extract()
}

fn score(row: &Bound<'_,PyAny>, id: &str, raw: &str, room: &str, tokens: &[String]) -> PyResult<usize> {
    if raw.is_empty() && room.is_empty() && tokens.is_empty() {return Ok(1);}
    let py = row.py();
    let attrs = row.call_method1("get", ("attributes",))?;
    let name = if attrs.is_instance_of::<PyDict>() || (!attrs.is_none() &&
        attrs.is_instance(&py.import("collections.abc")?.getattr("Mapping")?)?) {
        folded(py,&field(&attrs,"friendly_name")?)?
    } else {String::new()};
    let id = folded(py,id)?;
    let needles = [raw,room].into_iter().filter(|s| !s.is_empty());
    if needles.clone().any(|s| s==id || s==name) {return Ok(100);}
    let hay = format!("{id} {name}");
    let matches = |s:&str| match s {
        "mb" | "hal" | "wc" | "bk1" | "bk2" | "bk3" | "gang" | "pui" | "lola" | "tuin" => room_match(&hay,s),
        _ => hay.contains(s),
    };
    if needles.into_iter().any(matches) {return Ok(60);}
    Ok(tokens.iter().filter(|s| matches(s)).count()*15)
}

#[pyfunction(signature=(rows, raw, tokens, *, room="", prefix="", blocked=Vec::new(), domains=None, rank=false, home_last=false, lights=false, weather=false, unique=false))]
#[allow(clippy::too_many_arguments)]
fn ha_matches<'p>(rows: &Bound<'p,PyAny>,raw:&str,tokens:Vec<String>,room:&str,prefix:&str,
    blocked:Vec<String>,domains:Option<HashSet<String>>,rank:bool,home_last:bool,lights:bool,weather:bool,unique:bool)
    -> PyResult<Option<Vec<(usize,Bound<'p,PyAny>)>>> {
    // A qualified entity ID must never fall back to another device in its domain.
    let exact = raw.split_once('.').is_some_and(|(domain, object)| {
        !domain.is_empty() && !object.is_empty()
            && domain.bytes().all(|c| c.is_ascii_lowercase() || c == b'_')
            && object.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_')
    });
    let mut hits = Vec::new();
    for row in rows.try_iter()? {
        let row=row?;
        let id=field(&row,"entity_id")?;
        let domain = id.split('.').next().unwrap_or_default();
        if (exact && id != raw) || !id.starts_with(prefix) || domains.as_ref().is_some_and(|s| !s.contains(domain))
            || (lights && id.contains("led_ring") && !raw.contains("ring"))
            || (!blocked.is_empty() && blocked.contains(&field(&row,"state")?)) {continue;}
        let n=score(&row,&id,raw,room,&tokens)?;
        if n>0 || (weather && domain=="weather") {hits.push((n,home_last && id=="climate.home",row));}
    }
    if rank || unique {hits.sort_by_key(|(n,last,_)| (Reverse(*n),*last));}
    if unique && hits.len()>1 && hits[0].0==hits[1].0 {
        return Ok(None);
    }
    if unique {hits.truncate(1);}
    Ok(Some(hits.into_iter().map(|(n,_,row)|(n,row)).collect()))
}

#[pyfunction]
fn ha_calendar<'p>(rows:&Bound<'p,PyAny>,target:&str)->PyResult<Vec<Bound<'p,PyAny>>> {
    let words = |s:&str| s.split(separator).filter(|w| !w.is_empty()).collect::<Vec<_>>().join(" ");
    let query = words(target);
    let fragment = format!(" {query} ");
    let (mut ids,mut exact,mut partial) = (Vec::new(),Vec::new(),Vec::new());
    for row in rows.try_iter()? {
        let row = row?;
        if row.get_item(0)?.call_method0("casefold")?.eq(target)? {ids.push(row);}
        else if !query.is_empty() {
            let name = words(&folded(row.py(),row.get_item(1)?.extract()?)?);
            if name==query {exact.push(row);}
            else if format!(" {name} ").contains(&fragment) {partial.push(row);}
        }
    }
    Ok(if !ids.is_empty() {ids} else if !exact.is_empty() {exact} else {partial})
}

pub(super) fn register(m:&Bound<'_,PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(ha_room,m)?)?;
    m.add_function(wrap_pyfunction!(ha_query,m)?)?;
    m.add_function(wrap_pyfunction!(ha_matches,m)?)?;
    m.add_function(wrap_pyfunction!(ha_calendar,m)?)
}

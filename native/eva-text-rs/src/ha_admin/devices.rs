//! Search one fenced registry/state snapshot. Project labels only, never
//! values or credentials. A registry device reference is local to this
//! answer; identical names, rooms, models or platforms are not identity.
use super::*;
use std::collections::{HashMap, HashSet};
use unicode_normalization::{char::is_combining_mark, UnicodeNormalization};

const LIMIT: usize = 24;
const DOMAINS: &[&str] = &["climate", "weather", "sensor", "binary_sensor",
    "light", "switch", "scene", "media_player", "automation", "fan"];

pub(super) fn register(m: &Bound<'_,PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(ha_device_matches, m)?)
}

fn clean(s: &str) -> bool {
    !s.is_empty() && s.len() <= 512 && s.chars().count() <= 128 &&
        !s.chars().any(|c| c.is_control() || matches!(c, '\u{202a}'..='\u{202e}'|'\u{2066}'..='\u{2069}'))
}

fn normalize(py: Python<'_>, s: &str) -> PyResult<String> {
    let v = folded(py, s)?;
    Ok(if v.is_ascii() { v } else { v.nfkd().filter(|c| !is_combining_mark(*c)).collect() })
}

fn words(text: &str) -> impl Iterator<Item=&str> {
    text.split(|c: char| !c.is_alphanumeric()).filter(|s| !s.is_empty())
}

fn label(fields: &[(&Map<'_>, &str)]) -> PyResult<String> {
    for &(source, name) in fields {
        if let Some(item) = source.get_item(name)? {
            if let Ok(value) = item.extract::<&str>() {
                let value = value.trim();
                if clean(value) { return Ok(value.to_owned()); }
            }
        }
    }
    Ok(String::new())
}

struct Search<'p> {
    terms: Vec<String>,
    areas: Index<'p>,
    devices: Index<'p>,
    empty: Map<'p>,
    matches: BTreeMap<String, (Map<'p>, Option<String>)>,
}

impl<'p> Search<'p> {
    fn consider(&mut self, id:&str, domain:&str, reg:&Map<'p>, state:Option<Map<'p>>) -> PyResult<bool> {
        let py=reg.py();
        let hidden = |row:&Map<'_>| -> PyResult<bool> {
            Ok(!field(row,"disabled_by")?.is_none() || field(row,"disabled")?.is_truthy()? ||
                !field(row,"hidden_by")?.is_none() || field(row,"hidden")?.is_truthy()?)
        };
        if hidden(reg)? || !field(reg,"entity_category")?.is_none() { return Ok(true); }
        let device_id=field(reg,"device_id")?;
        let linked=device_id.extract::<&str>().ok().and_then(|key| self.devices.get_key_value(key));
        let device=linked.map(|(_,d)| d).unwrap_or(&self.empty);
        if hidden(device)? { return Ok(true); }
        let area_id=first(py,&[(reg,"area_id"),(device,"area_id")],"")?;
        let area=area_id.extract::<&str>().ok().and_then(|key| self.areas.get(key)).unwrap_or(&self.empty);
        let attributes=if let Some(row)=&state {
            if !field(row,"entity_id")?.eq(id)? { return Ok(false); }
            field(row,"attributes")?.cast_into::<PyDict>()?
        } else { self.empty.clone() };
        let attrs=&attributes;
        if !self.terms.is_empty(){
            // At most sixteen words. Match without allocating an index or a
            // token set per entity, and materialize labels only for hits.
            let mut found=0u32;
            let all=(1u32<<self.terms.len())-1;
            let mut scan=|text:&str|->PyResult<bool>{
                if !clean(text){return Ok(false);}
                let mut examine=|key:&str|{
                    for (n,term) in self.terms.iter().enumerate(){
                        if key.eq_ignore_ascii_case(term){found|=1<<n;}
                    }
                    found==all
                };
                if text.is_ascii(){Ok(words(text).any(&mut examine))}
                else{Ok(words(&normalize(py,text)?).any(&mut examine))}
            };
            let mut matched=scan(id)?;
            for (row,key) in [(reg,"name"),(reg,"original_name"),(attrs,"friendly_name"),
                (device,"name_by_user"),(device,"name"),(device,"manufacturer"),(device,"model"),
                (device,"model_id"),(area,"name"),(reg,"platform"),(attrs,"device_class"),
                (reg,"device_class"),(reg,"original_device_class")] {
                if matched{break;}
                if let Some(value)=row.get_item(key)?{
                    if let Ok(text)=value.extract::<&str>(){matched=scan(text)?;}
                }
            }
            // Aliases can identify renamed items, but need not leave this snapshot.
            'aliases:for row in [reg,device,area] {
                if matched{break;}
                for key in ["aliases","labels"] {
                    if let Some(values)=row.get_item(key)? {
                        if let Ok(values)=values.cast::<PyList>() {
                            if values.len()>64{return Ok(false);}
                            for v in values.iter() {
                                if let Ok(s)=v.extract::<&str>() {
                                    if scan(s)?{matched=true;break 'aliases;}
                                }
                            }
                        }
                    }
                }
            }
            if !matched{return Ok(true);}
        }
        let name=label(&[(reg,"name"),(attrs,"friendly_name"),(reg,"original_name")])?;
        let room=label(&[(area,"name")])?;
        let device_name=label(&[(device,"name_by_user"),(device,"name")])?;
        let manufacturer=label(&[(device,"manufacturer")])?;
        let model=label(&[(device,"model"),(device,"model_id")])?;
        let platform=label(&[(reg,"platform")])?;
        let class=label(&[(attrs,"device_class"),(reg,"device_class"),(reg,"original_device_class")])?;
        if self.matches.len()==LIMIT {return Ok(false);}
        let projected=row!(py,"entity_id"=>id,"domain"=>domain,"name"=>name,"room"=>room,"platform"=>platform,
            "device_class"=>class,"device_name"=>device_name,"manufacturer"=>manufacturer,
            "model"=>model,"has_state"=>state.is_some());
        self.matches.insert(id.to_owned(),(projected,linked.map(|(key,_)|key.clone())));
        Ok(true)
    }
}

fn selected<'a>(id:&'a str,domains:&[String])->Option<&'a str>{
    let (domain, name)=id.split_once('.')?;
    (id.len()<=255&&!name.is_empty()&&name.bytes().all(identifier_byte)&&DOMAINS.contains(&domain)&&
        (domains.is_empty()||domains.iter().any(|d| d==domain))).then_some(domain)
}

#[pyfunction]
fn ha_device_matches<'p>(registry:&Map<'p>, states:&Map<'p>, terms:Vec<String>,
                          domains:Vec<String>)->PyResult<Option<Bound<'p,PyList>>>{
    let py=registry.py();
    if terms.len()>12 || domains.len()>DOMAINS.len() || domains.iter().any(|d|!DOMAINS.contains(&d.as_str())) {
        return Ok(None);
    }
    let mut keys=HashSet::new();
    for term in terms {
        if !clean(&term){return Ok(None);}
        let normalized=normalize(py,&term)?;
        if words(&normalized).next().is_none(){return Ok(None);}
        keys.extend(words(&normalized).map(str::to_owned));
    }
    if keys.len()>16 || (keys.is_empty()&&domains.is_empty()) {return Ok(None);}
    let mut search=Search{
        terms:keys.into_iter().collect(),areas:index(&field(registry,"areas")?,"area_id",None)?,
        devices:index(&field(registry,"devices")?,"id",None)?,
        empty:PyDict::new(py),matches:BTreeMap::new(),
    };
    let mut seen=HashSet::new();
    for entry in field(registry,"entities")?.cast::<PyList>()?.iter(){
        let reg=entry.cast_into::<PyDict>()?;
        let eid=field(&reg,"entity_id")?;
        let id=eid.extract::<&str>()?;
        let Some(domain)=selected(id,&domains) else{continue};
        // Remember hidden and disabled entries too: the live-state pass
        // must never reintroduce a filtered registered entity.
        if !seen.insert(id.to_owned()){return Ok(None);}
        let state=states.get_item(id)?.map(|s|s.cast_into::<PyDict>()).transpose()?;
        if !search.consider(id,domain,&reg,state)?{return Ok(None);}
    }
    let empty=PyDict::new(py);
    for (key,value) in states.iter(){
        let id=key.extract::<&str>()?;
        let Some(domain)=selected(id,&domains) else{continue};
        if !seen.contains(id)&&!search.consider(id,domain,&empty,Some(value.cast_into::<PyDict>()?))?{return Ok(None);}
    }
    let output=PyList::empty(py);
    let mut refs=HashMap::new();
    for (_, (row,key)) in search.matches {
        let next=refs.len()+1;
        row.set_item("device_ref",key.map(|k|*refs.entry(k).or_insert(next)))?;
        output.append(row)?;
    }
    Ok(Some(output))
}

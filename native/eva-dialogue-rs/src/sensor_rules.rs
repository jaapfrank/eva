//! Sensor evidence, selection and admission. No database or provider I/O.
use super::Obj;
use pyo3::prelude::*;
use pyo3::exceptions::{PyValueError,PyRuntimeError,PyOverflowError};
use pyo3::types::{PyDict,PyInt,PyList,PyString,PySet};
use std::collections::{BTreeSet,HashMap};
type Map<'p>=Bound<'p,PyDict>;
macro_rules! row {
    ($py:expr, $($name:literal => $value:expr),+ $(,)?) => {{
        let fields=PyDict::new($py);
        $(fields.set_item($name,$value)?;)+
        fields
    }};
}
fn get<'p>(d:&Obj<'p>,key:&str)->PyResult<Obj<'p>>{
    if let Ok(map)=d.cast::<PyDict>(){Ok(map.get_item(key)?.unwrap_or_else(||d.py().None().into_bound(d.py())))}
    else{d.call_method1("get",(key,))}
}
fn digest<'p>(payload:&Obj<'p>)->PyResult<Obj<'p>>{
    payload.py().import("eva.contracts.canonical_json")?.getattr("canonical_sha256")?.call1((payload,))
}
fn hex<'p>(bytes:&Obj<'p>)->PyResult<Obj<'p>>{bytes.call_method0("hex")}
fn ha(value:&Obj<'_>)->bool{matches!(value.extract::<&str>(),Ok("home_assistant"|"home-assistant"))}
fn valid_sha(value:&Obj<'_>)->bool{
    value.extract::<&str>().is_ok_and(|s|s.len()==64 && s.bytes().all(|c|c.is_ascii_digit()||matches!(c,b'a'..=b'f')))
}
fn identifier(key:&Obj<'_>)->PyResult<bool>{
    Ok(key.is_instance_of::<PyString>() && key.len()?<=80 && key.call_method0("isidentifier")?.is_truthy()?)
}
fn bounded(value:&Obj<'_>)->PyResult<bool>{
    Ok(value.is_instance_of::<PyString>() && (1..=255).contains(&value.len()?))
}
#[pyfunction]
fn sensor_validate_source(source:&Obj<'_>)->PyResult<()>{
    let err=||PyValueError::new_err("source attention coverage is invalid");
    for key in ["source","event_type","selector_key","selector_value","coverage"]{
        if !bounded(&source.getattr(key)?)?{return Err(err())}
    }
    if !identifier(&source.getattr("selector_key")?)? || !valid_sha(&source.getattr("configuration_sha256")?){return Err(err())}
    Ok(())
}

// datetime.fromisoformat accepts compact dates, missing offsets and arbitrary
// separators. Reject those before converting the original instant to UTC.
fn lexical(s:&[u8])->bool{
    if !(20..=32).contains(&s.len()){return false}
    for (i,c) in b"0000-00-00T00:00:00".iter().enumerate(){
        if if *c==b'0'{!s[i].is_ascii_digit()}else{s[i]!=*c}{return false}
    }
    let zone=if s.ends_with(b"Z"){1}else{6};
    let n=s.len()-zone;
    if n!=19 && (!(21..=26).contains(&n) || s[19]!=b'.' || !s[20..n].iter().all(u8::is_ascii_digit)){return false}
    zone==1 || (matches!(s[n],b'+'|b'-') && s[n+1..n+3].iter().all(u8::is_ascii_digit)
        && s[n+3]==b':' && matches!(s[n+4],b'0'..=b'5') && s[n+5].is_ascii_digit())
}
#[pyfunction]
fn sensor_time<'p>(value:&Obj<'p>)->PyResult<Option<Obj<'p>>>{
    if !value.extract::<&str>().is_ok_and(|s|lexical(s.as_bytes())){return Ok(None)}
    let py=value.py();
    let module=py.import("datetime")?;
    let result=module.getattr("datetime")?.call_method1("fromisoformat",(value,))
        .and_then(|v|v.call_method1("astimezone",(module.getattr("UTC")?,)));
    match result{
        Ok(stamp)=>Ok(Some(stamp)),
        Err(e) if e.is_instance_of::<PyValueError>(py)||e.is_instance_of::<PyOverflowError>(py)=>Ok(None),
        Err(e)=>Err(e)
    }
}

// One ordering rule for attention, private context and household batches.
// Every participant must prove its common second. Tied newest instants have no winner.
fn instant(payload:&Obj<'_>,at:&Obj<'_>)->PyResult<Option<u32>>{
    let Some(stamp)=sensor_time(&get(payload,"time_fired")?)? else{return Ok(None)};
    let whole=stamp.call_method("replace",(),Some(&row!(at.py(),"microsecond"=>0)))?;
    if !whole.eq(at)?{return Ok(None)}
    Ok(Some(stamp.getattr("microsecond")?.extract()?))
}
#[derive(Default)]
struct Latest{max:Option<u32>,index:Option<usize>}
impl Latest{
    fn add(&mut self,instant:u32,i:usize){
        if self.max.is_none_or(|m|m<instant){self.max=Some(instant);self.index=Some(i)}
        else if self.max==Some(instant){self.index=None}
    }
}
#[pyfunction]
fn sensor_latest<'p>(rows:&Obj<'p>,limit:usize)->PyResult<Option<Obj<'p>>>{
    let len=rows.len()?;
    if len==0{return Ok(None)}
    let first=rows.get_item(0)?;
    let at=first.getattr("occurred_at")?;
    if len==1 || !rows.get_item(1)?.getattr("occurred_at")?.eq(&at)?{return Ok(Some(first))}
    if len>limit && rows.get_item(len-1)?.getattr("occurred_at")?.eq(&at)?{return Ok(None)}
    let mut latest=Latest::default();
    for i in 0..len{
        let r=rows.get_item(i)?;
        if !r.getattr("occurred_at")?.eq(&at)?{break}
        let payload=r.getattr("payload")?;
        if !digest(&payload)?.eq(hex(&r.getattr("payload_sha256")?)?)?{return Err(PyValueError::new_err("changed source hash differs"))}
        let Some(t)=instant(&payload.get_item("data")?.get_item("payload")?,&at)? else{return Ok(None)};
        latest.add(t,i);
    }
    latest.index.map(|i|rows.get_item(i)).transpose()
}

pub(super) fn household_winners<'p>(rows:&[(Obj<'p>,Bound<'p,pyo3::types::PyTuple>,Option<Obj<'p>>)],boundary:Option<&Obj<'p>>)->PyResult<Vec<bool>>{
    let mut keep=vec![true;rows.len()];
    let mut heads:HashMap<(String,String),Vec<usize>>=HashMap::new();
    for (i,(event,key,camera)) in rows.iter().enumerate(){
        if camera.is_some() || !ha(&key.get_item(0)?) || !event.getattr("event_type")?.eq("state_changed")?{continue}
        let Ok(id)=key.get_item(2)?.extract::<String>() else{continue};
        keep[i]=false;
        let group=heads.entry((key.get_item(0)?.extract()?,id)).or_default();
        if let Some(first)=group.first(){
            let at=event.getattr("occurred_at")?;
            let prev=rows[*first].0.getattr("occurred_at")?;
            if at.lt(&prev)?{continue}
            if at.gt(&prev)?{group.clear()}
        }
        group.push(i);
    }
    'groups: for indices in heads.values(){
        let at=rows[indices[0]].0.getattr("occurred_at")?;
        if let Some(t)=boundary{if at.le(t)?{continue}}
        if indices.len()==1{keep[indices[0]]=true;continue}
        if indices.len()>16{continue}
        let mut latest=Latest::default();
        for &i in indices{
            let Some(t)=instant(&rows[i].0.getattr("payload")?,&at)? else{continue 'groups};
            latest.add(t,i);
        }
        if let Some(i)=latest.index{keep[i]=true}
    }
    Ok(keep)
}

#[pyfunction]
fn sensor_selectors<'p>(outcomes:&Obj<'p>)->PyResult<Vec<(Obj<'p>,Obj<'p>,Obj<'p>)>>{
    let seen=PySet::empty(outcomes.py())?;
    let mut result=Vec::new();
    for outcome in outcomes.try_iter()?.take(3){
        let outcome=outcome?;
        let reads=get(&outcome,"verified_reads")?;
        if reads.is_none(){continue}
        for read in reads.try_iter()?.take(4){
            let read=read?;
            if !get(&read,"status")?.eq("verified_original_read")?{continue}
            let source=get(&read,"source")?;
            if !source.is_instance_of::<PyDict>(){continue}
            let receipt=get(&source,"receipt_sha256")?;
            if !valid_sha(&receipt){continue}
            let targets=get(&read,"attention_selectors")?;
            if targets.is_none(){continue}
            for target in targets.try_iter()?.take(4){
                let target=target?;
                if !target.is_instance_of::<PyDict>() || target.len()?!=4{continue}
                let key=(get(&target,"source")?,get(&target,"event_type")?,get(&target,"selector_key")?,get(&target,"selector_value")?);
                if !bounded(&key.0)? || !bounded(&key.1)? || !identifier(&key.2)? || !bounded(&key.3)? || seen.contains(key.clone())?{continue}
                seen.add(key)?;
                result.push((target,get(&outcome,"work_id")?,receipt.clone()));
            }
        }
    }
    Ok(result)
}

#[pyfunction]
fn sensor_projection<'p>(source:&Obj<'p>,id:&Obj<'p>,payload:&Obj<'p>,sha:&Obj<'p>,at:&Obj<'p>)->PyResult<Map<'p>>{
    let py=source.py();
    let clip=|v:Obj<'p>,n:usize|->PyResult<Obj<'p>>{
        if !v.is_instance_of::<PyString>(){return Ok(py.None().into_bound(py))}
        if v.len()?<=n{return Ok(v)}
        v.get_item(pyo3::types::PySlice::new(py,0,n as isize,1))
    };
    let row=row!(py,"source"=>source,"source_event_id"=>clip(id.clone(),240)?,"source_sha256"=>hex(sha)?,
        "observed_at"=>at.call_method0("isoformat")?,"historical"=>true,"is_current_proof"=>false);
    for (key,field,n) in [("entity_id","entity_id",255),("friendly_name","friendly_name",80),("new_state","state",80),
                       ("device_class","device_class",40),("unit_of_measurement","unit_of_measurement",24)]{
        row.set_item(field,clip(get(payload,key)?,n)?)?;
    }
    Ok(row)
}

macro_rules! add {
    ($m:expr,$($name:ident),+) => {$( $m.add_function(wrap_pyfunction!($name,$m)?)?; )+};
}
mod evidence;
mod recovery;
mod decision;
mod review;
mod claims;
pub(super) fn register(m:&Bound<'_,PyModule>)->PyResult<()>{
    claims::register(m)?;
    add!(m,sensor_time,sensor_validate_source,sensor_latest,sensor_projection,sensor_selectors);
    evidence::register(m)?;
    recovery::register(m)?;
    review::register(m)?;
    decision::register(m)
}

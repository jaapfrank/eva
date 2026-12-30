//! One complete utterance, one registry selection, at most one write.
//! Never reuse observations across turns. Recovery reads cannot resend.
use crate::Obj;
use pyo3::prelude::*;
use pyo3::exceptions::{PyException,PyValueError};
use pyo3::types::{PyBool,PyDict,PyInt,PyList,PySet};
use std::collections::{BTreeSet,HashSet};
type Map<'p>=Bound<'p,PyDict>;
pub(crate) fn register(m:&Bound<'_,PyModule>)->PyResult<()>{
    m.add_function(wrap_pyfunction!(ha_light_request,m)?)?;
    m.add_function(wrap_pyfunction!(ha_light_call,m)?)?;
    m.add_function(wrap_pyfunction!(ha_light_registry,m)?)?;
    m.add_function(wrap_pyfunction!(ha_light_targets,m)?)?;
    m.add_function(wrap_pyfunction!(ha_light_individual,m)?)?;
    m.add_function(wrap_pyfunction!(ha_light_states,m)?)?;
    m.add_function(wrap_pyfunction!(ha_light_change,m)?)?;
    m.add_function(wrap_pyfunction!(ha_light_reply,m)?)?;
    m.add_function(wrap_pyfunction!(ha_explicit_action,m)?)?;
    m.add_function(wrap_pyfunction!(ha_explicit_result,m)?)?;
    Ok(())
}
const ALL:&str="alle lampen";
const IMP:&[&str]=&["zet","doe","schakel"];
const MODAL:&[&str]=&["wil","wilt","kun","kan","zou"];
const HOME:&[&str]=&["in het hele huis","in het huis","in heel huis","in huis","overal"];
const OPEN:&[&str]=&["eva","hey","hè","hé","hoi","hallo","ja","goed","top","prima","mooi","dank","dankje",
    "dankjewel","bedankt","wel","uh","eh","uhm","ehm","ok","oke","oké","nou","en","dan","graag","alsjeblieft"];
const FILL:&[&str]=&["nu","dan","even","graag","eens","maar","alsjeblieft","ook","nog","toch","voor me"];
fn take(s:&mut &str,phrases:&[&str])->bool{
    for phrase in phrases{
        if *s==*phrase { *s=""; return true; }
        if let Some(tail)=s.strip_prefix(*phrase).and_then(|r|r.strip_prefix(' ')){
            *s=tail;
            return true;
        }
    }
    false
}
fn trim_tail(s:&mut &str,phrases:&[&str])->bool{
    for phrase in phrases{
        if let Some(head)=s.strip_suffix(*phrase).and_then(|r|r.strip_suffix(' ')){
            *s=head;
            return true;
        }
    }
    false
}
fn goodnight(s:&mut &str)->bool{
    let mut rest=*s;
    if !trim_tail(&mut rest,&["welterusten","slaap lekker"]){
        let first=trim_tail(&mut rest,&["ga","gaan"]);
        if !trim_tail(&mut rest,&["slapen","naar bed"]){return false;}
        if !first{
            trim_tail(&mut rest,&["nu"]);
            if !trim_tail(&mut rest,&["ga","gaan"]){return false;}
        }
        if !trim_tail(&mut rest,&["ik","we","wij"]){return false;}
    }
    trim_tail(&mut rest,&["want","omdat"]);
    *s=rest;
    true
}
fn room_name(s:&str)->bool{
    let letter=|c:char|c.is_ascii_lowercase()||('à'..='ÿ').contains(&c);
    s.starts_with(letter)&&s.chars().all(|c|letter(c)||c.is_ascii_digit()||matches!(c,'_'|'-'))
}
// An explicit area replaces only the exact, bounded noun phrase. It cannot
// discard a negation, an exception or an additional instruction.
fn target<'a>(s:&mut &'a str)->Option<&'a str>{
    let mut rest=*s;
    take(&mut rest,&["alle","de","het"]);
    if take(&mut rest,&["lampen","lichten","verlichting","licht"])&&take(&mut rest,&["in","op","van"]){
        take(&mut rest,&["de","het"]);
        if let Some((room,end))=rest.split_once(' '){
            if !matches!(room,"huis"|"thuis")&&room_name(room)&&(end.starts_with("aan")||end.starts_with("uit")){
                *s=end;return Some(room);
            }
        }
    }
    let plural=&["lampen","lichten","verlichting"];
    if take(s,&["alle"]){
        take(s,&["de"]);
        if !take(s,plural){return None;}
    }else{
        if !take(s,&["het licht"]){
            take(s,&["de"]);
            if !take(s,plural){return None;}
        }
        if !take(s,HOME){return None;}
    }
    if !take(s,HOME){take(s,&["thuis"]);}
    Some("")
}
type Request=(&'static str,bool,String);
fn parse(fresh:&str)->Option<Request>{
    if fresh.is_empty() || fresh.chars().count()>280 || !fresh.chars().all(|c|c.is_alphanumeric()||c.is_whitespace()||
        matches!(c,'_'|','|'.'|'!'|'?'|'À'..='ÿ'|'\u{1c}'..='\u{1f}')){return None;}
    let words=fresh.split(|c:char|c.is_whitespace()||matches!(c,','|'.'|'!'|'\u{1c}'..='\u{1f}'))
        .filter(|w|!w.is_empty()).collect::<Vec<_>>().join(" ");
    let question=words.ends_with('?');
    let body=words.strip_suffix('?').unwrap_or(&words).trim_end();
    if body.contains('?'){return None;}
    let mut rest=body;
    while take(&mut rest,&["dank je wel","dank je"])||take(&mut rest,OPEN){}
    trim_tail(&mut rest,&["alsjeblieft","alstublieft","graag","bedankt","dank je wel","dank je","wat rustiger","rustig aan"]);
    let greeting=take(&mut rest,&["welterusten","slaap lekker","truste","trusten"]);
    if greeting{take(&mut rest,&["eva"]);take(&mut rest,&["en"]);}
    let plan=take(&mut rest,&["ik ga","we gaan","wij gaan"]);
    if plan{
        take(&mut rest,&["nu"]);
        if !take(&mut rest,&["slapen","naar bed"]){return None;}
        take(&mut rest,&["en"]);
    }
    let bedtime=goodnight(&mut rest)||greeting||plan;
    let imperative=take(&mut rest,IMP);
    let modal=!imperative&&take(&mut rest,MODAL);
    if (!modal&&question)||((plan||greeting)&&!modal&&!imperative){return None;}
    if plan&&imperative&&!fresh.split(['.','!']).skip(1).any(|s|s.split_whitespace().next().is_some_and(|word|IMP.contains(&word))){return None;}
    if modal&&!take(&mut rest,&["je","jij","u"]){return None;}
    if imperative||modal{while take(&mut rest,FILL){}}
    let room=target(&mut rest)?;
    if imperative||modal{while take(&mut rest,FILL){}}
    if modal{
        let stem=rest.strip_suffix("doen").or_else(||rest.strip_suffix("zetten"));
        rest=match stem{Some(x)=>x.trim_end(),None=>rest.strip_suffix("schakelen")?};
    }
    let state=match rest{"aan"=>"on","uit"=>"off",_=>return None};
    Some((state,bedtime,room.to_string()))
}
fn request(api:&Obj<'_>,text:&Obj<'_>)->PyResult<Option<Request>>{
    let fresh=api.get_item("current_utterance")?.call1((text,))?;
    if fresh.len()?>280{return Ok(None);}
    Ok(parse(fresh.call_method0("casefold")?.extract()?))
}
#[pyfunction]
fn ha_light_request(api:&Obj<'_>,text:&Obj<'_>)->PyResult<Option<Request>>{request(api,text)}
fn get<'p>(d:&Obj<'p>,key:&str)->PyResult<Obj<'p>>{d.call_method1("get",(key,))}
fn optional<'p>(d:&Obj<'p>,key:&str)->PyResult<Obj<'p>>{
    d.py().import("builtins")?.call_method1("getattr",(d,key,d.py().None()))
}
#[pyfunction]
fn ha_light_call<'p>(api:&Obj<'p>,turn:&Obj<'p>,name:&str)->PyResult<Option<Obj<'p>>>{
    let py=api.py();
    if !matches!(turn.getattr("audience")?.getattr("kind")?.extract::<&str>()?,"private_person"|"household")||
        turn.getattr("conversation_id")?.extract::<&str>()?.starts_with("household:guest:"){return Ok(None);}
    for attr in ["media_context","reply_context","project_id","observation_binding"]{
        if !optional(turn,attr)?.is_none(){return Ok(None);}
    }
    let text=turn.getattr("text")?;
    let Some((state,_,room))=request(api,&text)? else{return Ok(None);};
    let identity=format!("{}\n{}",turn.getattr("message_id")?,text);
    let digest=py.import("hashlib")?.call_method1("sha256",(pyo3::types::PyBytes::new(py,identity.as_bytes()),))?.call_method0("hexdigest")?.extract::<String>()?;
    let args=PyDict::new(py);
    args.set_item("operation","control_lights")?;
    args.set_item("target",if room.is_empty(){ALL}else{&room})?;
    args.set_item("state",state)?;
    Ok(Some(api.get_item("ConversationActionCall")?.call1((format!("eva_lights_{}",&digest[..32]),name,args))?))
}

use crate::policy::{classify_ha_domain,HaDomainClass};
fn ordinary(id:&str)->bool{
    id.strip_prefix("light.").is_some_and(|s|!s.is_empty()&&s.bytes().all(|c|c.is_ascii_lowercase()||c.is_ascii_digit()||c==b'_'))&&
        classify_ha_domain(id)==HaDomainClass::SafeHome&&!id.contains("led_ring")
}
#[pyfunction]
fn ha_light_registry<'p>(areas:&Obj<'p>,devices:&Obj<'p>,entities:&Obj<'p>)->PyResult<Map<'p>>{
    if ![areas,devices,entities].iter().all(|rows|rows.is_instance_of::<PyList>()){
        return Err(PyValueError::new_err("Invalid wall registry"));
    }
    let py=areas.py();
    let labels=PyDict::new(py);
    let parent=PyDict::new(py);
    let lights=PyDict::new(py);
    for row in areas.try_iter()?{
        let row=row?;
        let id=get(&row,"area_id")?;
        let name=get(&row,"name")?;
        if id.is_truthy()?&&name.is_truthy()?{labels.set_item(id,name)?;}
    }
    for row in devices.try_iter()?{
        let row=row?;
        parent.set_item(row.get_item("id")?,get(&row,"area_id")?)?;
    }
    for row in entities.try_iter()?{
        let row=row?;
        let id=row.get_item("entity_id")?;
        if !ordinary(id.extract()?)||get(&row,"disabled_by")?.is_truthy()?||get(&row,"hidden_by")?.is_truthy()?||
            get(&row,"entity_category")?.is_truthy()?||matches!(get(&row,"platform")?.extract::<&str>(),Ok("group"|"light_group"))||
            get(&row,"translation_key")?.eq("led_ring")? {continue;}
        let mut area=get(&row,"area_id")?;
        if !area.is_truthy()?{area=parent.call_method1("get",(get(&row,"device_id")?,))?;}
        lights.set_item(id,area)?;
    }
    let out=PyDict::new(py);
    out.set_item("areas",labels)?;
    out.set_item("lights",lights)?;
    Ok(out)
}
#[pyfunction]
fn ha_light_targets<'p>(registry:&Obj<'p>,room:&str)->PyResult<Bound<'p,PySet>>{
    let out=PySet::empty(registry.py())?;
    let mut matched=None;
    if !room.is_empty(){
        for (area,label) in registry.get_item("areas")?.cast::<PyDict>()?.iter(){
            if label.call_method0("strip")?.call_method0("casefold")?.eq(room)?{
                if matched.is_some(){return Ok(out);}
                matched=Some(area);
            }
        }
        if matched.is_none(){return Ok(out);}
    }
    for (id,area) in registry.get_item("lights")?.cast::<PyDict>()?.iter(){
        if let Some(ref target)=matched{if !area.eq(target)?{continue;}}
        out.add(id)?;
    }
    Ok(out)
}

fn led_ring(name:&str)->bool{
    let name=name.replace(['ı','İ'],"i").to_lowercase();
    let word=|c:char|c.is_alphanumeric()||c=='_';
    name.match_indices("led").any(|(start,_)|{
        if name[..start].chars().next_back().is_some_and(word){return false;}
        name[start+3..].trim_start_matches(|c:char|c.is_whitespace()||matches!(c,'_'|'-'))
            .strip_prefix("ring").is_some_and(|s|!s.chars().next().is_some_and(word))
    })
}
#[pyfunction]
fn ha_light_individual(key:&str,attrs:&Obj<'_>)->PyResult<bool>{
    if !attrs.is_instance_of::<PyDict>()||attrs.contains("entity_id")?||get(attrs,"is_hue_group")?.is_truthy()?||
        key=="light.all"||key.contains("led_ring"){return Ok(false);}
    let label=get(attrs,"friendly_name")?;
    Ok(!label.is_truthy()?||!led_ring(&label.str()?.to_string()))
}
type Ids=BTreeSet<String>;
fn states<'p>(rows:&Obj<'p>,allowed:&Ids)->PyResult<(Map<'p>,usize)>{
    let mut missing:HashSet<_>=allowed.iter().map(String::as_str).collect();
    let selected=PyDict::new(rows.py());
    for row in rows.try_iter()?{
        let row=row?;
        let key=get(&row,"entity_id")?;
        let Ok(id)=key.extract::<&str>() else{continue};
        if !allowed.contains(id){continue;}
        missing.remove(id);
        if selected.contains(id)?{return Err(PyValueError::new_err("Duplicate light in response"));}
        let attrs=if row.contains("attributes")?{row.get_item("attributes")?}else{PyDict::new(rows.py()).into_any()};
        if ha_light_individual(id,&attrs)?{selected.set_item(id,get(&row,"state")?)?;}
    }
    Ok((selected,missing.len()))
}
fn ids(items:&Obj<'_>)->PyResult<Ids>{items.try_iter()?.map(|i|i?.extract::<String>()).collect()}
#[pyfunction]
fn ha_light_states<'p>(rows:&Obj<'p>,allowed:&Obj<'p>)->PyResult<Map<'p>>{Ok(states(rows,&ids(allowed)?)?.0)}

fn auth_failed(api:&Obj<'_>,e:PyErr)->PyResult<bool>{
    let py=api.py();
    let ex=e.value(py);
    if !e.is_instance_of::<PyException>(py)||ex.is_instance(&api.get_item("WorkInterrupted")?)?||ex.is_instance(&api.get_item("ConversationConflict")?)?{
        return Err(e);
    }
    Ok(ex.is_instance(&api.get_item("HTTPError")?)?&&matches!(ex.getattr("code")?.extract::<u16>(),Ok(401|403)))
}

#[pyfunction]
fn ha_light_change<'p>(api:&Obj<'p>,call:&Obj<'p>,registered:&Obj<'p>,initial:&Obj<'p>,send:&Obj<'p>,refresh:&Obj<'p>,single:&Obj<'p>)->PyResult<Obj<'p>>{
    let py=api.py();
    let wanted=call.getattr("arguments")?.get_item("state")?;
    let (before,mut unknown)=states(initial,&ids(registered)?)?;
    let mut available=Ids::new();
    let mut change=Vec::new();
    for (key,value) in before.iter(){
        if !matches!(value.extract::<&str>(),Ok("on"|"off")){unknown+=1;continue;}
        let key=key.extract::<String>()?;
        if !value.eq(&wanted)?{change.push(key.clone());}
        available.insert(key);
    }
    if available.is_empty()||change.len()>256||!matches!(wanted.extract::<&str>(),Ok("on"|"off")){
        return py.import("eva.providers.learned_controls")?.call_method1("missed",(call,));
    }
    let count=change.len();
    let receipt=api.get_item("ConversationActionReceipt")?;
    let output=PyDict::new(py);
    let check=api.get_item("check_cancellation")?;
    let mut checked=Ids::new();
    if count!=0{
        change.sort_unstable();
        check.call0()?;
        // Reserve and authorize inside the host callback. Even on a lost HTTP
        // response this is the only possible write in this state machine.
        if let Err(e)=send.call1((change,&wanted)){
            if auth_failed(api,e)?{
                output.set_item("status","authentication_failed")?;
                return receipt.call1((call,output));
            }
        }
        for attempt in 0..2{
            check.call0()?;
            if attempt!=0{api.get_item("time")?.call_method1("sleep",(0.12,))?;check.call0()?;}
            let mut probe=||->PyResult<()>{
                let narrow=attempt!=0 && available.len()-checked.len()<=3;
                let rows=if narrow{
                    let subset=PyList::empty(py);
                    for id in available.difference(&checked){
                        check.call0()?;
                        let row=single.call1((id,))?;
                        if row.is_truthy()?&&get(&row,"entity_id")?.eq(id)?{subset.append(row)?;}
                    }
                    subset.into_any()
                }else{
                    let snapshot=refresh.call0()?;
                    // A second bulk snapshot supersedes the first, even if a
                    // lamp had been confirmed in the earlier snapshot.
                    checked.clear();
                    snapshot
                };
                let (latest,_)=states(&rows,&available)?;
                for (id,state) in latest.iter(){
                    if state.eq(&wanted)?{checked.insert(id.extract()?);}
                }
                Ok(())
            };
            if let Err(e)=probe(){if auth_failed(api,e)?{break;}}
            if checked.len()==available.len(){break;}
        }
    }
    let confirmed=if count==0{available.len()}else{checked.len()};
    let complete=confirmed==available.len()&&unknown==0;
    output.set_item("status",if complete{"verified"}else if confirmed>0{"partial"}else{"effect_unconfirmed"})?;
    output.set_item("operation","control_lights")?;
    output.set_item("requested_state",wanted)?;
    output.set_item("reachable",available.len())?;
    output.set_item("confirmed",confirmed)?;
    output.set_item("unconfirmed",available.len()-confirmed)?;
    output.set_item("unavailable",unknown)?;
    output.set_item("change_count",count)?;
    output.set_item("external_state_verified",complete)?;
    receipt.call1((call,output))
}

#[pyfunction]
fn ha_light_reply(api:&Obj<'_>,turn:&Obj<'_>,receipt:&Obj<'_>)->PyResult<String>{
    let out=receipt.getattr("output")?;
    let off=receipt.getattr("call")?.getattr("arguments")?.get_item("state")?.eq("off")?;
    let state=if off{"uit"}else{"aan"};
    let (_,bedtime,room)=request(api,&turn.getattr("text")?)?.unwrap_or_default();
    let area=if room.is_empty(){String::new()}else{format!(" in de {room}")};
    let count=get(&out,"confirmed")?;
    if !count.is_exact_instance_of::<PyInt>()||count.le(0)?{
        return Ok(match get(&out,"status")?.extract::<&str>(){
            Ok("authentication_failed")=>"De koppeling met de lampen weigert toegang. Ik heb geen bevestiging.".into(),
            Ok("effect_unconfirmed")=>"Ik heb de opdracht verstuurd, maar de nieuwe stand is nog niet bevestigd.".into(),
            _ if !area.is_empty()=>format!("Ik vind geen bereikbare lampen{area}. Ik heb niets geschakeld."),
            _=>"Ik krijg de lampen nu niet in beeld. Ik heb niets geschakeld.".into()
        });
    }
    if get(&out,"unconfirmed")?.is_truthy()?{
        return Ok(format!("Bij {count} lampen is de stand {state} bevestigd. De rest is nog onzeker."));
    }
    let mut text=if get(&out,"unavailable")?.is_truthy()?{
        format!("Alle bereikbare lampen{area} zijn {state}. Een deel is offline.")
    }else if get(&out,"change_count")?.eq(0)?{
        format!("Alle lampen{area} waren al {state}.")
    }else{format!("Alle lampen{area} zijn {state}.")};
    if bedtime&&off{text.push_str(" Slaap lekker.");}
    Ok(text)
}

#[pyfunction]
fn ha_explicit_action<'p>(api:&Obj<'p>,provider:&Obj<'p>,turn:&Obj<'p>)->PyResult<Option<Obj<'p>>>{
    let settings=provider.getattr("_ha")?;
    if settings.is_none()||!settings.getattr("api_enabled")?.is_truthy()?||
        !provider.call_method1("_principal_in_allowlist",(turn,))?.is_truthy()?||
        !provider.call_method1("available_for",(turn,))?.is_truthy()?{return Ok(None);}
    let name=api.get_item("SMART_HOME_LIVE")?.getattr("name")?;
    let mut call=api.get_item("house_lights")?.call_method1("light_call",(turn,&name))?;
    if call.is_none(){
        let catalog=optional(&provider.getattr("_device_context")?,"catalog")?;
        let options=PyDict::new(api.py());
        options.set_item("live_catalog",catalog.is_callable())?;
        call=api.get_item("learned_controls")?.call_method("lookup",(turn,settings.getattr("endpoint_url")?,&name),Some(&options))?;
    }
    if call.is_none(){
        let source=provider.call_method1("_first_source",(turn,))?;
        if source.is_truthy()?{call=source.get_item(0)?;}
    }
    if !call.is_none()&&provider.call_method1("_may_reuse",(turn,&call))?.is_truthy()?{Ok(Some(call))}else{Ok(None)}
}
#[pyfunction]
fn ha_explicit_result<'p>(api:&Obj<'p>,provider:&Obj<'p>,turn:&Obj<'p>,receipt:&Obj<'p>)->PyResult<Option<Obj<'p>>>{
    if get(&receipt.getattr("output")?,"action_admitted")?.is(PyBool::new(api.py(),false)){return Ok(None);}
    let call=receipt.getattr("call")?;
    let id=call.getattr("call_id")?;
    let saved=id.extract::<&str>()?.starts_with("eva_saved_");
    let learned=api.get_item("learned_controls")?;
    if !saved&&!id.extract::<&str>()?.starts_with("eva_lights_"){
        if !provider.call_method1("_may_reuse",(turn,&call))?.is_truthy()?{return Ok(None);}
        let name=api.get_item("SMART_HOME_LIVE")?.getattr("name")?;
        return Ok(Some(learned.call_method1("first_read_result",(turn,receipt,name))?));
    }
    if !provider.call_method1("explicit_action",(turn,))?.eq(&call)?{return Ok(None);}
    Ok(Some(if saved{learned.call_method1("result",(receipt,))?}
        else{api.get_item("house_lights")?.call_method1("light_reply",(turn,receipt))?}))
}

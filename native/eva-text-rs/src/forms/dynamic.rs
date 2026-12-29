//! Scripted editors. A captured request is evidence of intent only when its
//! destination, transport, keys and values match the approved controls.
use super::{fold, form_info, form_plain, Map, Obj};
use pyo3::{prelude::*, types::{PyBool,PyBytes,PyDict,PyString,PyList}, exceptions::PyValueError};
use std::collections::HashSet;

fn invalid()->PyErr{PyValueError::new_err("De website ondersteunt deze gecontroleerde wijziging niet.")}
fn check(ok:bool)->PyResult<()> { if ok {Ok(())} else {Err(invalid())} }
fn safe(rules:&Obj<'_>,v:&Obj<'_>)->PyResult<()> { check(!rules.call_method1("risky_target",(v,))?.is_truthy()?) }
pub(super) fn key<'p>(field:&Obj<'p>)->PyResult<Obj<'p>> {
    let name=field.get_item("name")?;
    if name.is_truthy()? { Ok(name) } else { field.get_item("id") }
}
fn destination<'p>(url:&Obj<'p>,endpoint:&Obj<'p>,rules:&Obj<'_>,validate:&Obj<'_>)->PyResult<Obj<'p>>{
    validate.call1((endpoint,))?;
    let split=url.py().import("urllib.parse")?.getattr("urlsplit")?;
    let target=split.call1((endpoint,))?;
    let host=split.call1((url,))?.getattr("netloc")?;
    check(target.getattr("netloc")?.eq(&host)?)?;
    safe(rules,&target.getattr("path")?)?;
    Ok(host)
}

#[pyfunction]
fn unique<'p>(items:&Obj<'p>)->PyResult<Obj<'p>>{
    let data=items.py().get_type::<PyDict>().call1((items,))?;
    check(items.len()?==data.len()?)?;
    Ok(data)
}

fn json<'p>(raw:&Obj<'p>)->PyResult<Obj<'p>>{
    let py=raw.py();
    let kw=PyDict::new(py);
    kw.set_item("object_pairs_hook",wrap_pyfunction!(unique,py)?)?;
    py.import("json")?.getattr("loads")?.call((raw.call_method1("decode",("utf-8",))?,),Some(&kw))
}

#[pyfunction]
fn site_payload<'p>(raw:&Obj<'p>,media:&str,count:isize)->PyResult<Obj<'p>>{
    check((1..=8).contains(&count) && raw.is_instance_of::<PyBytes>() && (1..=8192*count as usize).contains(&raw.len()?))?;
    let data=if media=="application/json" {
        json(raw)?
    } else {
        check(media=="application/x-www-form-urlencoded")?;
        let py=raw.py();
        let kw=PyDict::new(py);
        kw.set_item("keep_blank_values",true)?;
        kw.set_item("strict_parsing",true)?;
        kw.set_item("errors","strict")?;
        kw.set_item("max_num_fields",count)?;
        let pairs=py.import("urllib.parse")?.getattr("parse_qsl")?.call((raw.call_method1("decode",("ascii",))?,),Some(&kw))?;
        unique(&pairs)?
    };
    check(data.is_instance_of::<PyDict>() && data.len()?==count as usize)?;
    Ok(data)
}

fn transport(request:&Obj<'_>)->PyResult<bool>{
    Ok(matches!(request.getattr("method")?.extract::<&str>()?,"POST"|"PUT"|"PATCH")
        && matches!(request.getattr("resource_type")?.extract::<&str>()?,"fetch"|"xhr"))
}

#[pyfunction]
fn site_intercept(trial:&Obj<'_>,request:&Obj<'_>)->PyResult<&'static str>{
    if !trial.getattr("sealed")?.is_truthy()? && matches!(request.getattr("method")?.extract::<&str>()?,"GET"|"HEAD"){
        return Ok("read");
    }
    Ok(if trial.getattr("armed")?.is_truthy()? && trial.getattr("pending")?.is_none() && transport(request)? {
        "capture"
    }else{"reject"})
}

#[pyfunction]
fn site_wire<'p>(request:&Obj<'p>,url:&Obj<'p>,fields:&Obj<'p>,rules:&Obj<'_>,validate:&Obj<'_>,single:bool)->PyResult<Map<'p>>{
    let py=request.py();
    let endpoint=request.getattr("url")?;
    let host=destination(url,&endpoint,rules,validate)?;
    check(transport(request)? && !request.getattr("redirected_from")?.is_truthy()?
        && !request.call_method0("is_navigation_request")?.is_truthy()?)?;
    // Cookies stay inside the browser transport. Inspect only names, origin and type.
    let headers=request.getattr("headers")?;
    for header in headers.try_iter()?{
        let header=header?;
        let name=header.extract::<&str>()?;
        check(matches!(name,"x-csrftoken"|"x-csrf-token"|"x-xsrf-token"|"x-requested-with"|
            "cookie"|"accept"|"accept-language"|"accept-encoding"|"content-type"|"content-length"|
            "origin"|"referer"|"user-agent"|"cache-control"|"priority"|"pragma")
            || name.starts_with("sec-ch-") || name.starts_with("sec-fetch-"))?;
    }
    let origin=format!("https://{}",host.extract::<&str>()?);
    check(headers.call_method1("get",("origin",&origin))?.eq(&origin)?)?;
    let mime=headers.call_method1("get",("content-type",))?;
    check(mime.is_truthy()?)?;
    let mime=mime.call_method0("lower")?;
    check(py.import("re")?.call_method1("fullmatch",(r"(?:application/json|application/x-www-form-urlencoded)(?:;\s*charset=utf-8)?",&mime))?.is_truthy()?)?;
    let media=mime.extract::<&str>()?.split(';').next().unwrap_or_default();
    let payload=site_payload(&request.getattr("post_data_buffer")?,media,fields.len()? as isize)?;
    let wire=PyDict::new(py);
    let encodings=PyDict::new(py);
    let mut keys=HashSet::new();
    for pair in fields.try_iter()?{
        let pair=pair?;
        let field=pair.get_item(0)?;
        let expected=pair.get_item(1)?;
        let name=key(&field)?;
        check(payload.contains(&name)? && keys.insert(fold(&name)?))?;
        safe(rules,&name)?;
        let value=payload.get_item(&name)?;
        let encoding=if value.is_exact_instance_of::<PyBool>() && field.get_item("type")?.eq("checkbox")? {
            check(expected.eq(if value.is_truthy()? {"true"}else{"false"})?)?;
            "bool"
        } else {
            check(value.is_instance_of::<PyString>() && value.eq(expected)?)?;
            "str"
        };
        if single {wire.set_item("key",name)?;wire.set_item("encoding",encoding)?;}
        else {encodings.set_item(name,encoding)?;}
    }
    if single {check(keys.len()==1)?;} else {wire.set_item("encodings",encodings)?;}
    wire.set_item("method",request.getattr("method")?)?;
    wire.set_item("action",endpoint)?;
    wire.set_item("media",media)?;
    wire.set_item("transport",request.getattr("resource_type")?)?;
    Ok(wire)
}

#[pyfunction]
fn site_header<'p>(meta:&Obj<'p>,pattern:&Obj<'_>,url:&Obj<'p>,rules:&Obj<'_>,validate:&Obj<'_>)->PyResult<Obj<'p>>{
    check(meta.is_instance_of::<PyDict>())?;
    let button=meta.get_item("button")?;
    form_info(&button,rules)?;
    check(pattern.call_method1("fullmatch",(button.get_item("label")?,))?.is_truthy()?)?;
    let headings=meta.call_method1("pop",("headings",))?;
    check(headings.len()?<=64)?;
    for heading in headings.try_iter()?{safe(rules,&heading?)?;}
    meta.set_item("context_sha256",super::site_digest(&headings)?)?;
    let form=meta.get_item("form")?;
    if !form.is_none(){form_info(&form,rules)?;}
    let hint=meta.get_item("actionHint")?;
    if !hint.is_none(){destination(url,&hint,rules,validate)?;}
    for part in [button,form] {
        if part.is_truthy()? {part.call_method1("pop",("title",meta.py().None()))?;}
    }
    Ok(meta.clone())
}

#[pyfunction]
fn site_control(field:&Obj<'_>,action:&Obj<'_>,rules:&Obj<'_>)->PyResult<String>{
    let label=field.get_item("label")?;
    check(label.is_truthy()? && fold(&label)?==fold(&action.get_item("field")?)?)?;
    let name=key(field)?;
    let name=name.extract::<&str>()?;
    check((1..=80).contains(&name.len()) && (name.as_bytes()[0].is_ascii_alphabetic() || name.starts_with('_'))
        && name.bytes().all(|b|b.is_ascii_alphanumeric() || matches!(b,b'_'|b'-'))
        && matches!(field.get_item("autocomplete")?.extract::<&str>()?,""|"off"))?;
    form_info(field,rules)?;
    let kind=field.get_item("type")?.extract::<String>()?;
    check(matches!(kind.as_str(),"text"|"textarea"|"checkbox"|"select-one"))?;
    if kind=="checkbox" { check(matches!(action.get_item("value")?.extract::<&str>()?,"true"|"false"))?; }
    Ok(kind)
}

#[pyfunction]
fn site_values<'p>(field:&Obj<'p>,action:&Obj<'p>,raw:&Obj<'p>,choices:&Obj<'p>,rules:&Obj<'_>)->PyResult<(Obj<'p>,Obj<'p>)>{
    let mut old=raw.clone();
    let mut expected=action.get_item("value")?;
    if field.get_item("type")?.eq("select-one")?{
        check(choices.is_truthy()?)?;
        let (mut labels,mut values)=(HashSet::new(),HashSet::new());
        let (mut before,mut after)=(None,None);
        for row in choices.try_iter()?{
            let row=row?;
            let label=row.get_item("label")?;
            let value=row.get_item("value")?;
            check(labels.insert(label.extract::<String>()?) && values.insert(value.extract::<String>()?))?;
            if !row.get_item("blocked")?.is_truthy()? {
                if value.eq(raw)? { before=Some(label.clone()); }
                if label.eq(&expected)? { after=Some(value); }
            }
        }
        old=before.ok_or_else(invalid)?;
        expected=after.ok_or_else(invalid)?;
        form_plain(&expected,false,400)?;
        for v in [&old,&expected,raw,&action.get_item("value")?] {safe(rules,v)?;}
        field.set_item("choices_sha256",super::site_digest(choices)?)?;
    }
    form_plain(&old,true,400)?;
    for k in ["title","placeholder"]{field.call_method1("pop",(k,field.py().None()))?;}
    Ok((old,expected))
}

#[pyfunction]
fn site_proof<'p>(responses:&Obj<'p>,page:&Obj<'p>,url:&Obj<'p>,field:&Obj<'p>,raw:&Obj<'p>,
                  rules:&Obj<'_>,validate:&Obj<'_>,document:&Obj<'_>)->PyResult<Option<Bound<'p,PyList>>>{
    const MAX:usize=524288;
    let py=responses.py();
    let name=key(field)?;
    let mut sources=Vec::new();
    for response in responses.try_iter()?{
        let r=response?;
        if !r.getattr("frame")?.eq(page.getattr("main_frame")?)? {continue;}
        let req=r.getattr("request")?;
        if !req.getattr("method")?.eq("GET")? || !r.getattr("status")?.eq(200)?
            || req.getattr("redirected_from")?.is_truthy()? || r.getattr("from_service_worker")?.is_truthy()? {continue;}
        let headers=r.getattr("headers")?;
        let size=headers.call_method1("get",("content-length","0"))?;
        if py.get_type::<pyo3::types::PyInt>().call1((size,))?.gt(MAX)? {continue;}
        let mime=headers.call_method1("get",("content-type",""))?.call_method0("lower")?;
        let mime=mime.extract::<&str>()?.split(';').next().unwrap_or_default();
        let kind=if mime=="text/html" && r.getattr("url")?.eq(url)? && req.getattr("resource_type")?.eq("document")?{
            let doc=document.call1((field,))?;
            let blob=r.call_method0("body")?;
            check(blob.len()?<=MAX)?;
            doc.call_method1("feed",(blob.call_method1("decode",("utf-8",))?,))?;
            if !doc.getattr("values")?.eq(PyList::new(py,[raw])?)? {continue;}
            "document"
        } else if mime=="application/json" && matches!(req.getattr("resource_type")?.extract::<&str>()?,"fetch"|"xhr"){
            let blob=r.call_method0("body")?;
            if blob.len()?>MAX {continue;}
            let data=json(&blob)?;
            if !data.is_instance_of::<PyDict>() || !data.contains(&name)? {continue;}
            destination(url,&r.getattr("url")?,rules,validate)?;
            let mut value=data.get_item(&name)?;
            if value.is_exact_instance_of::<PyBool>() && field.get_item("type")?.eq("checkbox")? {
                value=value.str()?.call_method0("lower")?;
            }
            if !value.eq(raw)? {return Ok(None);}
            "json"
        } else {continue};
        sources.push((kind,r.getattr("url")?));
    }
    check(sources.len()<=1)?;
    if let Some((kind,source))=sources.pop(){
        let result=PyList::empty(py);
        result.append(kind)?;
        result.append(source)?;
        Ok(Some(result))
    }else{Ok(None)}
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn site_recheck(initial:bool,verify:bool,confirmed:&Obj<'_>,meta:&Obj<'_>,old:&Obj<'_>,
                wanted:&Obj<'_>,raw:&Obj<'_>,expected:&Obj<'_>)->PyResult<bool>{
    check(initial || !confirmed.is_none())?;
    if verify && !confirmed.is_none(){
        check(old.eq(wanted)? && raw.eq(expected)? && meta.eq(confirmed.get_item("structure")?)?)?;
        return Ok(false);
    }
    if initial && old.eq(wanted)? {return Ok(false);}
    if !confirmed.is_none(){
        check(old.eq(confirmed.get_item("old")?)? && meta.eq(confirmed.get_item("structure")?)?)?;
    }
    Ok(true)
}

pub(super) fn register(m:&Bound<'_,PyModule>)->PyResult<()>{
    m.add_function(wrap_pyfunction!(site_recheck,m)?)?;
    m.add_function(wrap_pyfunction!(site_payload,m)?)?;
    m.add_function(wrap_pyfunction!(site_intercept,m)?)?;
    m.add_function(wrap_pyfunction!(site_wire,m)?)?;
    m.add_function(wrap_pyfunction!(site_header,m)?)?;
    m.add_function(wrap_pyfunction!(site_control,m)?)?;
    m.add_function(wrap_pyfunction!(site_values,m)?)?;
    m.add_function(wrap_pyfunction!(site_proof,m)?)
}

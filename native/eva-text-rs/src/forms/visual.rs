//! A visible menu is not authority to leave the approved site. Match each
//! waypoint exactly, or choose one unambiguous forward link without guessing.
use super::{fold,Obj};
use pyo3::{prelude::*,types::{PyList,PySlice},exceptions::PyValueError};

fn invalid()->PyErr{PyValueError::new_err("Ik kon de zichtbare route naar het formulier niet eenduidig controleren.")}

fn allowed(link:&Obj<'_>,start:&Obj<'_>,validate:&Obj<'_>,rules:&Obj<'_>)->PyResult<bool>{
    let label=link.get_item("label")?;
    let target=link.get_item("href")?;
    let py=link.py();
    if let Err(e)=validate.call1((&target,)){
        return if e.is_instance_of::<PyValueError>(py) {Ok(false)} else {Err(e)};
    }
    let split=py.import("urllib.parse")?.getattr("urlsplit")?;
    let dest=split.call1((target,))?;
    let path=dest.getattr("path")?;
    Ok(split.call1((start,))?.getattr("netloc")?.eq(dest.getattr("netloc")?)?
        && label.call_method0("isprintable")?.is_truthy()?
        && !rules.call_method1("risky_target",(&label,))?.is_truthy()?
        && !rules.call_method1("risky_target",(&path,))?.is_truthy()?
        && !py.import("re")?.call_method1("search",(
            r"(?i)\b(?:approve|reject|unsubscribe|confirm|accept|disconnect|bevestig|ontkoppel|accepteer|download|execute|run)\b",
            format!("{} {}",label.extract::<&str>()?,path.extract::<&str>()?)))?.is_truthy()?)
}

fn words(label:&Obj<'_>)->PyResult<Vec<String>>{
    label.py().import("re")?.call_method1("findall",(r"\w+",fold(label)?))?.extract()
}

#[pyfunction]
fn site_next<'p>(all:&Obj<'p>,start:&Obj<'_>,pending:&Obj<'p>,fields:&Obj<'_>,visited:&Obj<'_>,
                 rules:&Obj<'_>,validate:&Obj<'_>)->PyResult<(Obj<'p>,Obj<'p>)>{
    let links=all.cast::<PyList>().map_err(|_|invalid())?;
    if pending.is_truthy()?{
        let waypoint=fold(&pending.get_item(0)?)?;
        let mut exact=None;
        for link in links.iter(){
            if fold(&link.get_item("label")?)?==waypoint && exact.replace(link).is_some(){return Err(invalid());}
        }
        if let Some(link)=exact{
            if !allowed(&link,start,validate,rules)? || visited.contains(link.get_item("href")?)?{return Err(invalid());}
            let tail=PySlice::new(all.py(),1,pending.len()? as isize,1);
            return Ok((link,pending.get_item(tail)?));
        }
    }
    let mut terms=Vec::new();
    for names in [pending,fields] {
        for name in names.try_iter()? {terms.extend(words(&name?)?);}
    }
    let mut best=0;
    let mut candidates=Vec::new();
    for link in links.iter(){
        if visited.contains(link.get_item("href")?)? || !allowed(&link,start,validate,rules)? {continue;}
        let mut score=0;
        for word in words(&link.get_item("label")?)?{
            for term in &terms{
                score=score.max(word.chars().zip(term.chars()).take_while(|(a,b)|a==b).count());
            }
        }
        best=best.max(score);
        candidates.push((score,link));
    }
    let many=candidates.len()>1;
    let mut selected=None;
    for (score,link) in candidates{
        let keep=if best>=4 { score==best } else { !many || link.get_item("menu")?.is_truthy()? };
        if keep && selected.replace(link).is_some(){return Err(invalid());}
    }
    Ok((selected.ok_or_else(invalid)?,pending.clone()))
}

// Both offline rehearsal and the later guarded fetch bind to the same GET.
#[pyfunction]
fn site_navigation(req:&Obj<'_>,target:&Obj<'_>,page:&Obj<'_>,sent:bool)->PyResult<&'static str>{
    if !req.call_method0("is_navigation_request")?.is_truthy()? {return Ok("other");}
    Ok(if !sent && req.getattr("url")?.eq(target)? && req.getattr("method")?.eq("GET")?
        && !req.getattr("redirected_from")?.is_truthy()? && req.getattr("frame")?.eq(page.getattr("main_frame")?)? {
        "document"
    }else{"reject"})
}

pub(super) fn register(m:&Bound<'_,PyModule>)->PyResult<()>{
    m.add_function(wrap_pyfunction!(site_next,m)?)?;
    m.add_function(wrap_pyfunction!(site_navigation,m)?)
}

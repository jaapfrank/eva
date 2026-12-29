//! Rebuild every screen on a fresh visit. A previous capture cannot be sent
//! again, and proof must cover untouched controls before a new save.
use super::{fold,Obj,Map};
use pyo3::{prelude::*,types::{PyList,PyDict,PySlice},exceptions::PyValueError};
use std::collections::{BTreeMap,HashSet};

fn invalid()->PyErr{PyValueError::new_err("Deze stappen konden niet als één wijziging worden gecontroleerd.")}
fn check(ok:bool)->PyResult<()>{if ok {Ok(())}else{Err(invalid())}}

#[pyfunction]
fn site_screen(finish:usize,forward:usize,seen:&Obj<'_>,total:usize,controls:&Obj<'_>,index:&str)->PyResult<Option<Vec<usize>>> {
    check(finish<=1 && forward<=1 && finish+forward<=1)?;
    if finish+forward==0 {return Ok(None);}
    let mut positions=BTreeMap::new();
    for (i,control) in controls.try_iter()?.enumerate(){
        let control=control?;
        let n=control.call_method0("count")?.extract::<usize>()?;
        check(n<=1)?;
        if n==1 && control.call_method0("is_visible")?.is_truthy()? {
            if seen.contains(i)? {return Ok(None);}
            let pos=control.call_method1("evaluate",(index,))?.extract::<isize>()?;
            check(pos>=0 && positions.insert(pos,i).is_none())?;
        }
    }
    if positions.is_empty() && !(finish==1 && seen.len()?==total) {return Ok(None);}
    Ok(Some(positions.into_values().collect()))
}

#[pyfunction]
fn site_states<'p>(steps:&Obj<'p>,records:&Map<'p>,fields:&Obj<'p>,old:&Obj<'p>,target:&Obj<'p>,verify:bool)
    ->PyResult<(Bound<'p,PyList>,Vec<usize>)>{
    let states=PyList::empty(steps.py());
    let mut changed=Vec::new();
    for (index,row) in records.iter(){
        let i=index.extract::<usize>()?;
        let meta=row.get_item(0)?;
        let before=row.get_item(1)?;
        let raw=row.get_item(2)?;
        let desired=row.get_item(3)?;
        fields.set_item(i,meta.get_item("fields")?.get_item(0)?)?;
        old.set_item(i,&before)?;
        target.set_item(i,&desired)?;
        let state=meta.call_method0("copy")?;
        state.set_item("source",row.get_item(4)?)?;
        states.append(state)?;
        if verify {check(before.eq(steps.get_item(i)?.get_item("value")?)? && raw.eq(&desired)?)?;}
        else if !raw.eq(&desired)? {changed.push(i);}
    }
    Ok((states,changed))
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn site_stage<'p>(steps:&Obj<'p>,fields:&Obj<'p>,old:&Obj<'p>,screens:&Obj<'p>,groups:&Obj<'p>,
                  pending:&Obj<'p>,submissions:&Obj<'p>,initial:bool,confirmed:&Obj<'p>,expected:&Obj<'p>)
    ->PyResult<Option<Map<'p>>> {
    let py=steps.py();
    check(fields.len()?==steps.len()?)?;
    let ordered=PyList::empty(py);
    let before=PyList::empty(py);
    let mut keys=HashSet::new();
    let mut unchanged=true;
    for i in 0..steps.len()? {
        let field=fields.get_item(i)?;
        let value=old.get_item(i)?;
        check(keys.insert(fold(&super::dynamic::key(&field)?)?))?;
        unchanged &= value.eq(steps.get_item(i)?.get_item("value")?)?;
        ordered.append(field)?;
        before.append(value)?;
    }
    if initial && unchanged {return Ok(None);}
    let structure=PyDict::new(py);
    structure.set_item("fields",ordered)?;
    structure.set_item("wizard",screens)?;
    if !initial {
        if confirmed.is_none() {return Err(PyValueError::new_err("Voor deze wijziging is geen bevestigd plan."));}
        check(before.eq(expected)? && structure.eq(confirmed.get_item("structure")?)?)?;
        let sequence=groups.call_method0("copy")?;
        sequence.call_method1("append",(pending,))?;
        check(sequence.eq(confirmed.get_item("groups")?)?)?;
        let saved=confirmed.get_item("shape")?.call_method1("get",("submissions",PyList::empty(py)))?;
        check(submissions.eq(saved.get_item(PySlice::new(py,0,-1,1))?)?)?;
    }
    let plan=PyDict::new(py);
    plan.set_item("structure",structure)?;
    plan.set_item("old",before)?;
    plan.set_item("groups",groups)?;
    Ok(Some(plan))
}

#[pyfunction]
fn site_candidate(plan:&Obj<'_>,submissions:&Obj<'_>,initial:bool,confirmed:&Obj<'_>)->PyResult<()> {
    let groups=plan.get_item("groups")?;
    let shape=plan.get_item("structure")?.call_method0("copy")?;
    let first=submissions.get_item(0)?;
    check(groups.len()?==submissions.len()?)?;
    if groups.len()?==1 {
        // Preserve the saved scope of wizards whose Next buttons are local.
        for key in first.try_iter()?{
            let key=key?;
            if !key.eq("screen")? && !key.eq("labels")? {shape.set_item(&key,first.get_item(&key)?)?;}
        }
    } else {
        shape.set_item("submissions",submissions)?;
        shape.set_item("action",first.get_item("action")?)?;
    }
    if !initial {
        check(!confirmed.is_none() && shape.eq(confirmed.get_item("shape")?)? && groups.eq(confirmed.get_item("groups")?)?)?;
    }
    plan.set_item("shape",shape)
}

#[pyfunction]
fn site_schedule<'p>(candidate:&Obj<'p>,steps:&Obj<'p>)->PyResult<Bound<'p,PyList>>{
    let visits=PyList::empty(steps.py());
    let expected=candidate.get_item("old")?.call_method0("copy")?;
    let mut previous:Option<usize>=None;
    for (position,group) in candidate.get_item("groups")?.try_iter()?.enumerate(){
        let indices=group?.extract::<Vec<usize>>()?;
        let mut unchanged=true;
        for &i in &indices {unchanged &= expected.get_item(i)?.eq(steps.get_item(i)?.get_item("value")?)?;}
        if unchanged {continue;}
        visits.append((Some(position),previous,expected.call_method0("copy")?))?;
        for i in indices {expected.set_item(i,steps.get_item(i)?.get_item("value")?)?;}
        previous=Some(position);
    }
    check(previous.is_some())?;
    visits.append((None::<usize>,previous,expected))?;
    Ok(visits)
}

pub(super) fn register(m:&Bound<'_,PyModule>)->PyResult<()>{
    m.add_function(wrap_pyfunction!(site_screen,m)?)?;
    m.add_function(wrap_pyfunction!(site_states,m)?)?;
    m.add_function(wrap_pyfunction!(site_stage,m)?)?;
    m.add_function(wrap_pyfunction!(site_candidate,m)?)?;
    m.add_function(wrap_pyfunction!(site_schedule,m)?)
}

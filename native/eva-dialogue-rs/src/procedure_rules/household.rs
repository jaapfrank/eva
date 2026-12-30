//! Selection and provenance for a single household proposal. No image bytes,
//! credentials or private model context enter the isolated execution inputs.
use super::*;
use pyo3::types::PyFloat;
use pyo3::exceptions::PyException;
use std::collections::HashMap;
pub(super) fn register(m:&Bound<'_,PyModule>)->PyResult<()>{
    m.add_function(wrap_pyfunction!(procedure_observation,m)?)?;
    m.add_function(wrap_pyfunction!(procedure_validate_current,m)?)?;
    m.add_function(wrap_pyfunction!(procedure_validate_expression,m)?)?;
    m.add_function(wrap_pyfunction!(procedure_proposal,m)?)?;
    m.add_function(wrap_pyfunction!(procedure_evaluate,m)?)?;
    Ok(())
}
const PARENT:&str="parent_observation_sha256";
const CHILD:&str="selected_observation_sha256";
fn bad(msg:&'static str)->PyErr{PyValueError::new_err(msg)}
fn now<'p>(api:&Obj<'p>)->PyResult<Obj<'p>>{api.get_item("datetime")?.call_method1("now",(api.get_item("UTC")?,))}
fn at<'p>(api:&Obj<'p>,obs:&Obj<'p>)->PyResult<Obj<'p>>{
    api.get_item("datetime")?.call_method1("fromisoformat",(obs.get_item("occurred_at")?,))
}
fn fresh(now:&Obj<'_>,time:&Obj<'_>)->PyResult<bool>{
    let age=now.call_method1("__sub__",(time,))?.call_method0("total_seconds")?.extract::<f64>()?;
    Ok((0.0..30.0).contains(&age))
}
type Candidate<'p>=(Obj<'p>,String,Option<Obj<'p>>);
#[pyfunction]
fn procedure_observation<'p>(api:&Obj<'p>,parent:&Obj<'p>,clock:&Obj<'p>)->PyResult<(Option<Obj<'p>>,Map<'p>)>{
    let py=api.py();
    let payload=parent.get_item("payload")?;
    if !parent.get_item("event_type")?.eq("household_observation_batch")?{
        return Ok((payload.contains("camera_observation")?.then(||parent.clone()),PyDict::new(py)));
    }
    let members=get(&payload,"observations")?;
    if !members.is_instance_of::<PyList>()||!(1..=16).contains(&members.len()?)||
        api.get_item("canonical_json_bytes")?.call1((&members,))?.len()?>6144{
        return Err(bad("camera proposal batch differs from shared observation bounds"));
    }
    // Supersede first, then test eligibility. A missing face in a newer
    // image, or two conflicting images in one second, invalidates the older one.
    let mut latest=HashMap::<String,Candidate<'p>>::new();
    for child in members.try_iter()?{
        let child=child?;
        let camera=get(&child.get_item("payload")?,"camera_observation")?;
        if camera.is_none(){continue;}
        let key=camera.get_item("device_id")?.extract::<String>()?;
        let time=at(api,&child)?;
        if let Some((previous,hash,stored))=latest.get_mut(&key){
            if time.lt(&*previous)?{continue;}
            if time.eq(&*previous)?{
                if stored.is_some()&&!digest(&child)?.eq(hash.as_str())?{*stored=None;}
                continue;
            }
        }
        latest.insert(key,(time,digest(&child)?.extract()?,Some(child)));
    }
    let mut winner:Option<(Obj<'p>,String,Obj<'p>)>=None;
    for (time,hash,entry) in latest.into_values(){
        let Some(child)=entry else{continue};
        if !fresh(clock,&time)?{continue;}
        let camera=child.get_item("payload")?.get_item("camera_observation")?;
        if !camera.get_item("status")?.eq("observed")?||!get(&camera,"image_sha256")?.is_truthy()?{continue;}
        let recognition=get(&camera,"recognition")?;
        if recognition.is_none()||!get(&recognition,"faces")?.is_truthy()?{continue;}
        if let Some((prev,id,_))=&winner{
            if time.lt(prev)?||(time.eq(prev)?&&hash<=*id){continue;}
        }
        winner=Some((time,hash,child));
    }
    Ok(match winner{
        Some((_,hash,child))=>(Some(child),row!(py,PARENT=>digest(parent)?,CHILD=>hash)),
        None=>(None,PyDict::new(py))
    })
}
#[pyfunction]
fn procedure_validate_current<'p>(api:&Obj<'p>,host:&Obj<'p>,context:&Obj<'p>,claim:&Obj<'p>)->PyResult<()>{
    let py=api.py();
    let guard=host.call_method("_current",(),Some(&row!(py,"admission_claim"=>claim)))?.get_item(1)?;
    let obs=context.get_item("observation")?;
    let selection=PyDict::new(py);
    let expired=||bad("camera proposal batch selection changed or expired");
    let timestamp=if context.contains(PARENT)?||context.contains(CHILD)?{
        let parent=get(context,PARENT)?;
        let child=get(context,CHILD)?;
        if !hex_digest(&parent)||!hex_digest(&child)||!child.eq(digest(&obs)?)?{return Err(expired());}
        let time=at(api,&obs)?;
        if !fresh(&now(api)?,&time)?{return Err(expired());}
        selection.set_item(PARENT,parent)?;
        selection.set_item(CHILD,child)?;
        Some(time)
    }else{None};
    let binding=host.call_method1("_binding",(&obs,))?;
    if !host.call_method1("_proposal_guard",(guard,binding,selection))?.eq(context.get_item("binding_sha256")?)?{
        return Err(bad("camera proposal source or configuration changed"));
    }
    // The health check can block across the end of the observation window.
    if let Some(time)=timestamp{if !fresh(&now(api)?,&time)?{return Err(expired());}}
    Ok(())
}
#[pyfunction]
fn procedure_validate_expression<'p>(api:&Obj<'p>,host:&Obj<'p>,event:&Obj<'p>,guard:&Obj<'p>,claim:&Obj<'p>)->PyResult<Option<bool>>{
    if guard.is_none(){return Ok(None);}
    if !host.getattr("household")?.call_method1("matches_event",(event,))?.is_truthy()?{
        return Err(bad("procedure delivery source audience differs"));
    }
    let (selected,context)=procedure_observation(api,&event.getattr("payload")?.get_item("observation")?,&now(api)?)?;
    let Some(child)=selected else{return Err(bad("camera proposal no longer has a current selected source"));};
    context.set_item("observation",child)?;
    context.set_item("binding_sha256",guard)?;
    if let Err(e)=host.call_method("validate_current",(context,),Some(&row!(api.py(),"admission_claim"=>claim))){
        if e.value(api.py()).is_instance(&api.get_item("HouseholdProvisionInactive")?)?{return Ok(Some(false));}
        return Err(e);
    }
    Ok(None)
}

#[pyfunction]
fn procedure_proposal<'p>(api:&Obj<'p>,host:&Obj<'p>,result:&Obj<'p>,inputs:&Obj<'p>,guard:&Obj<'p>,configuration:&Obj<'p>,selection:&Obj<'p>,clock:&Obj<'p>)->PyResult<Option<Obj<'p>>>{
    let py=api.py();
    let failure=||bad("isolated household proposal did not complete");
    if !get(result,"exit_code")?.eq(0)?{return Err(failure());}
    for key in ["timed_out","cancelled","stdout_truncated","stderr_truncated"]{
        if !flag(&get(result,key)?,false){return Err(failure());}
    }
    let output=api.get_item("json")?.call_method1("loads",(result.get_item("stdout")?,))?;
    let invalid=||bad("household procedure output is not a bound current proposal");
    if !output.is_instance_of::<PyDict>(){return Err(invalid());}
    let decline=||->PyResult<Option<Obj<'p>>>{host.call_method1("validate_guard",(guard,))?;Ok(None)};
    let action=get(&output,"action")?;
    if action.eq("none")?&&output.len()?==3&&output.contains("reason")?&&output.contains("version")?{return decline();}
    let fields=["action","version","text","delivery_key","camera_entity_id","source_event_id","image_sha256","expires_at_epoch",
        "capture_time_verified","identity_is_not_authentication","requires_existing_household_assessment_stop_and_durable_delivery"];
    if output.len()?!=fields.len(){return Err(invalid());}
    for key in fields{if !output.contains(key)?{return Err(invalid());}}
    let text=output.get_item("text")?;
    let obs=inputs.get_item("event")?;
    let binding=inputs.get_item("binding")?;
    let expiry=output.get_item("expires_at_epoch")?;
    if !action.eq("propose_greeting")?||!text.is_instance_of::<PyString>()||!(1..=600).contains(&text.len()?)||
        !output.get_item("source_event_id")?.eq(obs.get_item("source_event_id")?)?||
        !output.get_item("camera_entity_id")?.eq(binding.get_item("camera_entity_id")?)?||
        !output.get_item("image_sha256")?.eq(get(&obs.get_item("payload")?.get_item("camera_observation")?,"image_sha256")?)?||
        !flag(&output.get_item("identity_is_not_authentication")?,true)||
        !flag(&output.get_item("requires_existing_household_assessment_stop_and_durable_delivery")?,true)||
        !(expiry.is_exact_instance_of::<PyInt>()||expiry.is_exact_instance_of::<PyFloat>()){return Err(invalid());}
    let epoch=expiry.extract::<f64>()?;
    let deadline=at(api,&obs)?.call_method0("timestamp")?.extract::<f64>()?+30.;
    if epoch.fract()!=0.||epoch>deadline||!clock.call_method0("timestamp")?.lt(&expiry)?{return Err(invalid());}
    let context=row!(py,"proposal_text"=>text,"expires_at_epoch"=>epoch as i64,
        "binding_sha256"=>host.call_method1("_proposal_guard",(guard,&binding,selection))?,
        "source_sha256"=>sha_bytes(&inputs.get_item("source")?.call_method0("encode")?)?,
        "source_binding_sha256"=>digest(&binding)?,"observation"=>obs,"is_execution_permission"=>false);
    context.call_method1("update",(selection,))?;
    let encode=api.get_item("canonical_json_bytes")?;
    if encode.call1((&context,))?.len()?>4096{return decline();}
    host.call_method1("validate_current",(&context,))?;
    let wire=row!(py,"contract"=>"EvaHouseholdProcedureLineage/v1","context"=>&context,"source_binding"=>binding,"configuration"=>configuration);
    let lineage=api.get_item("HouseholdProcedureLineage")?.call1((encode.call1((wire,))?,))?;
    Ok(Some(api.get_item("HouseholdProcedureContext")?.call1((context,lineage))?))
}
#[pyfunction]
fn procedure_evaluate<'p>(api:&Obj<'p>,host:&Obj<'p>,event:&Obj<'p>,args:&Obj<'p>,kwargs:&Bound<'p,PyDict>)->PyResult<Obj<'p>>{
    let py=api.py();
    host.call_method0("authorize")?;
    let proposal=host.getattr("proposal")?;
    let context=proposal.call((event,),Some(&row!(py,"now"=>host.call_method0("clock")?)))?;
    let run=host.getattr("model")?.getattr("evaluate_sensory_event")?;
    let positional=PyTuple::new(py,std::iter::once(event.clone()).chain(args.cast::<PyTuple>()?.iter()).collect::<Vec<_>>())?;
    if context.is_none(){return run.call(&positional,Some(kwargs));}
    let expires=context.get_item("expires_at_epoch")?;
    let expired=||host.call_method0("clock")?.call_method0("timestamp")?.ge(&expires);
    let silence=|reason:&str,provider:&str,usage:Option<Obj<'p>>|api.get_item("FreeWillDecision")?.call(
        ("silence",reason,0,provider),Some(&row!(py,"usage"=>usage)));
    const EXPIRED:&str="eva:expired-procedure-proposal";
    if expired()?{return silence("Het voorstel is niet meer actueel.",EXPIRED,None);}
    host.call_method0("authorize")?;
    const CONTEXT:&str="household_proposal_context";
    if kwargs.contains(CONTEXT)?{return Err(PyTypeError::new_err("duplicate household_proposal_context"));}
    // Copy plain public data only. Host lineage must never reach the model.
    let public=py.get_type::<PyDict>().call1((&context,))?;
    kwargs.set_item(CONTEXT,py.import("copy")?.call_method1("deepcopy",(public,))?)?;
    let result=run.call(&positional,Some(kwargs))?;
    if let Err(e)=host.call_method0("authorize").and_then(|_|proposal.call_method1("validate_current",(&context,))){
        if !e.is_instance_of::<PyException>(py){return Err(e);}
        let usage=result.getattr("usage")?;
        if e.value(py).is_instance(&api.get_item("HouseholdProvisionInactive")?)?{
            return silence("De voorziening is niet actief.", "eva:inactive-household-provision",Some(usage));
        }
        let failure=e.value(py);
        failure.setattr("model_usage",usage)?;
        failure.setattr("validation_failure_stage","sensory_decision")?;
        failure.setattr("validation_failure_code","household_procedure_revoked_after_model")?;
        return Err(e);
    }
    if expired()?{return silence("Het voorstel is tijdens de afweging verlopen.",EXPIRED,Some(result.getattr("usage")?));}
    let lineage=if context.is_instance(&api.get_item("HouseholdProcedureContext")?)?{Some(context.getattr("lineage")?)}else{None};
    let fields=row!(py,"expression_expires_at_epoch"=>expires,"source_context_sha256"=>digest(&context)?,
        "expression_guard_sha256"=>context.get_item("binding_sha256")?,"household_procedure_lineage"=>lineage);
    py.import("dataclasses")?.call_method("replace",(result,),Some(&fields))
}

use super::*;
use pyo3::types::PyBool;

fn yes(v:&Obj<'_>)->PyResult<bool>{Ok(v.is_instance_of::<PyBool>() && v.is_truthy()?)}
fn private(store:&Obj<'_>)->PyResult<bool>{
    Ok(store.getattr("_context_reviews_only")?.is_truthy()? && store.getattr("_household_binding")?.is_none())
}
#[pyfunction]
fn sensor_contact_authority<'p>(store:&Obj<'p>)->PyResult<Obj<'p>>{
    if !private(store)? || store.getattr("_initiative_authorizer")?.is_none(){
        return Err(PyValueError::new_err("private contact requires its owner review source"))
    }
    let authority=store.call_method0("_initiative_authorizer")?;
    let policy=authority.get_item(0)?;
    let contact=get(&policy,"private_contact")?;
    if !yes(&get(&policy,"enabled")?)? || !contact.is_instance_of::<PyDict>() || contact.len()?!=3
        || !yes(&get(&contact,"enabled")?)? || !get(&contact,"channel")?.eq("telegram")?
        || !contact.contains("owner_principal_id")? || !contact.get_item("owner_principal_id")?.eq(store.getattr("_initiative_principal_id")?)?{
        return Err(PyValueError::new_err("private contact is not currently authorized"))
    }
    Ok(authority)
}
#[pyfunction]
fn sensor_capabilities(value:&Obj<'_>,policy:&Obj<'_>,mandate:&Obj<'_>,observed_at:&str)->PyResult<()>{
    let invalid=||PyValueError::new_err("private capability context binding differs");
    let mismatch=||PyValueError::new_err("private capability context content differs");
    if !value.is_instance_of::<PyDict>() || value.len()?!=9 || !value.contains("configuration_sha256")?
        || !get(value,"contract")?.eq("PrivateCapabilityContext/v1")? || !valid_sha(mandate)
        || !get(value,"source_mandate_sha256")?.eq(mandate)? || !get(value,"observed_at")?.eq(observed_at)?
        || !get(value,"classification")?.eq("declared_permitted_not_live_health_or_execution_permission")?
        || !get(value,"is_execution_permission")?.is_instance_of::<PyBool>() || get(value,"is_execution_permission")?.is_truthy()?
        || !get(value,"capabilities")?.is_instance_of::<PyList>(){return Err(invalid())}
    for key in ["omitted_schema_count","omitted_description_count"]{
        let n=get(value,key)?;
        if !n.is_exact_instance_of::<PyInt>() || n.lt(0)?{return Err(invalid())}
    }
    let names=PySet::empty(value.py())?;
    for cap in value.get_item("capabilities")?.try_iter()?{
        let cap=cap?;
        if !cap.is_instance_of::<PyDict>(){return Err(mismatch())}
        let name=get(&cap,"name")?;
        if !name.is_instance_of::<PyString>() || !name.is_truthy()? || names.contains(&name)?{return Err(mismatch())}
        names.add(name)?;
    }
    let permitted=PySet::empty(value.py())?;
    if yes(&get(policy,"enabled")?)?{
        for cap in policy.get_item("capabilities")?.try_iter()?{permitted.add(cap?.get_item("action_name")?)?;}
        let digital=get(policy,"digital_work")?;
        if digital.is_instance_of::<PyDict>() && digital.contains("capability_ids")?{
            let enabled=get(&digital,"enabled")?;
            if !enabled.is_instance_of::<PyBool>() || enabled.is_truthy()?{
                permitted.call_method1("update",(digital.get_item("capability_ids")?,))?;
            }
        }
    }
    let body=value.cast::<PyDict>()?.copy()?;
    body.del_item("observed_at")?;
    body.del_item("configuration_sha256")?;
    if !names.eq(&permitted)? || value.py().import("eva.contracts.canonical_json")?.call_method1("canonical_json_bytes",(value,))?.len()?>8192
        || !value.get_item("configuration_sha256")?.eq(digest(body.as_any())?)?{return Err(mismatch())}
    Ok(())
}
fn silence<'p>(decision:&Obj<'p>,cooldown:bool)->PyResult<Obj<'p>>{
    let py=decision.py();
    let kwargs=PyDict::new(py);
    for field in ["usage","initiative","source_context_sha256","next_attention","memory_search_context","feedback_application"]{
        kwargs.set_item(field,decision.getattr(field)?)?;
    }
    let cls=py.import("eva.application.free_will")?.getattr("FreeWillDecision")?;
    if cooldown{
        cls.call(("silence","Een recente proactieve melding dekt deze gebeurtenis; cooldown actief.",0,"eva:proactive-cooldown"),Some(&kwargs))
    }else{cls.call(("silence",decision.getattr("reason")?,0,decision.getattr("provider")?),Some(&kwargs))}
}
fn lineage<'p>(store:&Obj<'p>,event:&Obj<'p>,decision:&Obj<'p>)->PyResult<Option<Obj<'p>>>{
    let lineage=decision.getattr("household_procedure_lineage")?;
    if lineage.is_none(){return Ok(None)}
    let retained=lineage.call_method0("payload")?;
    let context=retained.get_item("context")?;
    let config=retained.get_item("configuration")?.get_item("config")?;
    let binding=store.getattr("_household_binding")?;
    if binding.is_none() || !store.call_method1("_matches_household_event",(event,))?.is_truthy()?
        || !get(&config,"household_binding")?.eq(binding.call_method0("to_payload")?)?
        || !get(&config,"source_principal_id")?.eq(store.getattr("_initiative_principal_id")?)?
        || !digest(&context)?.eq(decision.getattr("source_context_sha256")?)?
        || !context.get_item("binding_sha256")?.eq(decision.getattr("expression_guard_sha256")?)?
        || !context.get_item("expires_at_epoch")?.eq(decision.getattr("expression_expires_at_epoch")?)?{
        return Err(PyValueError::new_err("retained household procedure decision binding differs"))
    }
    let parent=event.getattr("payload")?.get_item("observation")?;
    let observation=context.get_item("observation")?;
    if parent.get_item("event_type")?.eq("household_observation_batch")?{
        if !get(&context,"parent_observation_sha256")?.eq(digest(&parent)?)? || !get(&context,"selected_observation_sha256")?.eq(digest(&observation)?)?
            || !parent.get_item("payload")?.get_item("observations")?.contains(&observation)?{
            return Err(PyValueError::new_err("retained household batch origin differs"))
        }
    }else if !observation.eq(parent)?{return Err(PyValueError::new_err("retained household origin differs"))}
    Ok(Some(retained))
}
fn attention<'p>(store:&Obj<'p>,data:&Map<'p>,payload:&Obj<'p>,decision:&Obj<'p>,now:&Obj<'p>)->PyResult<()>{
    let cause=get(payload,"review_cause")?;
    let choice=decision.getattr("next_attention")?;
    // Exchange revisits can retain a time only. Never transfer text or permission.
    if matches!(cause.extract::<&str>(),Ok("recent_private_exchange"|"private_family_moment")){
        if !choice.is_none() && choice.getattr("at")?.gt(now)? && choice.getattr("source_event_id")?.is_none()
            && decision.getattr("disposition")?.eq("silence")? && !get(payload,"exchange_revisit")?.is_truthy()?{
            let family=get(payload,"private_family_source")?;
            let at=choice.call_method0("to_payload")?.get_item("at")?;
            if family.is_none(){
                data.set_item("exchange_revisit_at",at)?;
                let source=get(payload,"private_exchange_source")?;
                if !source.is_none() && source.contains("earlier_sha256")? {
                    data.set_item("exchange_revisit_context",source.get_item("earlier_sha256")?)?;
                }
            }
            else if family.is_instance_of::<PyDict>(){
                let until=get(&family,"until")?;
                if until.is_instance_of::<PyString>() && at.lt(until)?{
                    data.set_item("exchange_revisit_at",at)?;
                    data.set_item("family_revisit_sha256",store.call_method1("_family_timing_key",(family,))?)?;
                }
            }
        }
    }else if store.getattr("_context_reviews_only")?.is_truthy()? && !cause.eq("private_draft_opportunity")?{
        let py=store.py();
        let fields=py.import("eva.adapters.postgres.initiative_attention")?.getattr("attention_fields")?.call((choice,),Some(&row!(py,"now"=>now)))?;
        data.call_method1("update",(fields,))?;
    }
    Ok(())
}

#[pyfunction]
fn sensor_decision<'p>(store:&Obj<'p>,claim:&Obj<'p>,requested:&Obj<'p>,now:&Obj<'p>)->PyResult<(Obj<'p>,Map<'p>,Obj<'p>)>{
    let py=store.py();
    let event=claim.getattr("event")?;
    let payload=event.getattr("payload")?;
    let binding=store.getattr("_household_binding")?;
    let private=private(store)?;
    if !requested.getattr("feedback_application")?.is_none() || !get(&payload,"feedback_source")?.is_none(){
        if !private{return Err(PyValueError::new_err("private feedback cannot enter a shared decision"))}
        store.call_method0("_initiative_authorizer")?;
    }
    if !requested.getattr("memory_search_context")?.is_none() && (!private || !event.getattr("source")?.eq("initiative-review")?){
        return Err(PyValueError::new_err("private memory search context cannot enter a shared decision"))
    }
    if !binding.is_none(){
        if !store.call_method1("_matches_household_event",(&event,))?.is_truthy()?{
            return Err(PyValueError::new_err("household initiative decision audience differs"))
        }
        store.call_method0("_initiative_authorizer")?;
    }
    let data=PyDict::new(py);
    let mut decision=requested.clone();
    if private && requested.getattr("disposition")?.eq("respond")?{
        if !get(&payload,"review_cause")?.eq("private_draft_opportunity")? && store.call_method0("private_contact_allowed")?.is_truthy()?{
            let authority=store.call_method0("_private_contact_authority")?;
            let thread=claim.getattr("thread_id")?;
            let original=store.call_method1("_event_from_thread",(&thread,))?;
            if !event.eq(&original)? || !original.getattr("source")?.eq("initiative-review")?
                || !original.getattr("event_type")?.eq("private_opportunity_review")? || !thread.eq(format!("sensory:{}",original.getattr("source_event_id")?))?{
                return Err(PyValueError::new_err("private expression decision source differs"))
            }
            data.set_item("private_contact",row!(py,"owner_principal_id"=>store.getattr("_initiative_principal_id")?,
                "mandate_sha256"=>authority.get_item(1)?,"source_sha256"=>store.call_method1("_private_expression_source_sha256",(original,))?))?;
        }else{decision=silence(requested,false)?;}
    }
    if decision.getattr("disposition")?.eq("respond")? && store.call_method("_cooldown_applies",(claim,&decision),Some(&row!(py,"now"=>now)))?.is_truthy()?{
        decision=silence(&decision,true)?;
    }
    attention(store,&data,&payload,&decision,now)?;
    if let Some(retained)=lineage(store,&event,&decision)?{
        if decision.getattr("disposition")?.eq("respond")?{data.set_item("household_procedure_lineage",retained)?;}
    }
    let mut cache=py.None().into_bound(py);
    if !private && binding.is_none(){
        if let Some((entity, digest)) = crate::runtime_tasks::sensory::state_key(py, &event)? {
            data.set_item("state_digest", &digest)?;
            if decision.getattr("disposition")?.eq("silence")?
                && !decision.getattr("provider")?.eq("eva:proactive-cooldown")?
            {
                cache = (entity, digest).into_pyobject(py)?.into_any();
            }
        }
    }
    let (single,ids)=evidence::sensor_entities(&event)?;
    data.set_item("entity_id",single)?;
    data.set_item("entity_ids",PyList::new(py,ids)?)?;
    for field in ["disposition","expression","provider","reason","urgency"]{data.set_item(field,decision.getattr(field)?)?;}
    for field in ["feedback_application","source_context_sha256","memory_search_context","expression_guard_sha256","expression_expires_at_epoch"]{
        let v=decision.getattr(field)?;
        if !v.is_none(){data.set_item(field,v)?;}
    }
    let usage=decision.getattr("usage")?;
    data.set_item("usage",if usage.is_none(){usage}else{py.import("dataclasses")?.call_method1("asdict",(usage,))?})?;
    data.set_item("shadow_mode",true)?;
    data.set_item("source_event_id",event.getattr("source_event_id")?)?;
    if !binding.is_none(){data.set_item("household_binding",binding.call_method0("to_payload")?)?;}
    Ok((decision,data,cache))
}

pub(super) fn register(m:&Bound<'_,PyModule>)->PyResult<()>{
    add!(m,sensor_contact_authority,sensor_capabilities,sensor_decision);
    Ok(())
}

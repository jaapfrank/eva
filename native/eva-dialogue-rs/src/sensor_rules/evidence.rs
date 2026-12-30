use super::*;

fn make_event<'p>(cls:&Obj<'p>,d:&Obj<'p>,at:Obj<'p>)->PyResult<Obj<'p>>{
    cls.call1((d.get_item("source")?,d.get_item("source_event_id")?,d.get_item("event_type")?,at,d.get_item("payload")?))
}
fn event_fields(d:&Obj<'_>)->PyResult<bool>{
    if !d.is_instance_of::<PyDict>() || !get(d,"payload")?.is_instance_of::<PyDict>(){return Ok(false)}
    for k in ["source","source_event_id","event_type"]{
        if !get(d,k)?.is_instance_of::<PyString>(){return Ok(false)}
    }
    Ok(true)
}
pub(super) fn find_last<'p>(events:&Obj<'p>,kind:&str)->PyResult<Option<Obj<'p>>>{
    for i in (0..events.len()?).rev(){
        let event=events.get_item(i)?;
        if event.getattr("event_type")?.eq(kind)?{return Ok(Some(event))}
    }
    Ok(None)
}
#[pyfunction]
fn sensor_observed<'p>(events:&Obj<'p>,latest:bool,cls:&Obj<'p>)->PyResult<Obj<'p>>{
    if !events.is_truthy()? || !events.get_item(0)?.getattr("event_type")?.eq("SENSORY_EVENT_OBSERVED")?{
        return Err(PyRuntimeError::new_err("sensory event admission is missing"))
    }
    let mut observation=events.get_item(0)?;
    if latest{if let Some(row)=find_last(events,"SENSORY_EVENT_REVALIDATED")?{observation=row}}
    let data=get(&observation.getattr("payload")?,"data")?;
    if !data.is_instance_of::<PyDict>(){return Err(PyRuntimeError::new_err("sensory event admission is malformed"))}
    if !event_fields(&data)?{return Err(PyRuntimeError::new_err("sensory event fields are malformed"))}
    make_event(cls,&data,observation.getattr("occurred_at")?)
}
#[pyfunction]
fn sensor_household_event<'p>(row:&Obj<'p>,cls:&Obj<'p>)->PyResult<Obj<'p>>{
    let payload=row.get_item("source_payload")?;
    if !digest(&payload)?.eq(hex(&row.get_item("source_sha256")?)?)?{return Err(PyRuntimeError::new_err("household observation source hash differs"))}
    let d=get(&payload,"data")?;
    if !event_fields(&d)? || !ha(&d.get_item("source")?) || !row.get_item("thread_id")?.eq(format!("sensory:{}",d.get_item("source_event_id")?))?{
        return Err(PyValueError::new_err("household observation source differs"))
    }
    make_event(cls,&d,row.get_item("source_at")?)
}
#[pyfunction]
fn sensor_prepared<'p>(events:&Obj<'p>,projection:bool)->PyResult<Obj<'p>>{
    let error=||PyRuntimeError::new_err("proactive expression preparation is missing");
    let row=find_last(events,"PROACTIVE_EXPRESSION_PREPARED")?.ok_or_else(error)?;
    checked_prepared(get(&row.getattr("payload")?,"data")?,projection)
}
pub(super) fn checked_prepared<'p>(data:Obj<'p>,projection:bool)->PyResult<Obj<'p>>{
    let error=||PyRuntimeError::new_err("proactive expression preparation is missing");
    if !data.is_instance_of::<PyDict>() || !get(&data,"expression")?.extract::<&str>().is_ok_and(|s|!s.trim().is_empty())
        || !get(&data,"source_event_id")?.is_instance_of::<PyString>() || !get(&data,"urgency")?.is_exact_instance_of::<PyInt>(){
        return Err(error())
    }
    if !projection{return Ok(data)}
    let result=PyDict::new(data.py());
    for k in ["expression","source_event_id","urgency","expression_expires_at_epoch","expression_guard_sha256","private_contact"]{
        if data.contains(k)?{result.set_item(k,data.get_item(k)?)?;}
    }
    Ok(result.into_any())
}
fn nested<'p>(payload:&Obj<'p>)->PyResult<Obj<'p>>{
    let observation=get(payload,"observation")?;
    if observation.is_instance_of::<PyDict>(){return get(&observation,"payload")}
    Ok(payload.py().None().into_bound(payload.py()))
}
fn entity(payload:&Obj<'_>)->PyResult<Option<String>>{
    if !payload.is_instance_of::<PyDict>(){return Ok(None)}
    Ok(get(payload,"entity_id")?.extract::<String>().ok())
}
#[pyfunction]
pub(super) fn sensor_entities(event:&Obj<'_>)->PyResult<(Option<String>,BTreeSet<String>)>{
    let payload=event.getattr("payload")?;
    let shared=event.getattr("source")?.eq("household-initiative")? && event.getattr("event_type")?.eq("household_observation_review")?;
    let observation=nested(&payload)?;
    let single=entity(if shared{&observation}else{&payload})?.filter(|s|!s.is_empty());
    let mut ids=BTreeSet::new();
    if let Some(id)=&single{ids.insert(id.clone());}
    else if observation.is_instance_of::<PyDict>() && observation.contains("observations")?{
        for member in observation.get_item("observations")?.try_iter()?{
            let member=member?;
            if member.is_instance_of::<PyDict>(){
                if let Some(id)=entity(&get(&member,"payload")?)?{ids.insert(id);}
            }
        }
    }
    Ok((single,ids))
}

#[pyfunction]
fn sensor_cooldown(store:&Obj<'_>,event:&Obj<'_>,urgency:&Obj<'_>,states:&Obj<'_>,now:&Obj<'_>)->PyResult<bool>{
    let (_,ids)=sensor_entities(event)?;
    let timeline=store.getattr("_timeline")?;
    for state in states.try_iter()?{
        let state=state?;
        let age=now.sub(state.getattr("updated_at")?)?.call_method0("total_seconds")?;
        if age.gt(1800)?{continue}
        let pair=(||->PyResult<_>{
            let events=timeline.call_method1("events",(state.getattr("thread_id")?,))?;
            let data=sensor_prepared(&events,false)?;
            Ok((events,data))
        })();
        let (events,data)=match pair{
            Ok(values)=>values,
            Err(e) if e.is_instance_of::<PyRuntimeError>(now.py())=>continue,
            Err(e)=>return Err(e)
        };
        let mut previous=BTreeSet::new();
        if let Some(id)=entity(&data)?{previous.insert(id);}
        if let Ok(items)=get(&data,"entity_ids")?.cast::<PyList>(){
            previous.extend(items.iter().filter_map(|v|v.extract::<String>().ok()));
        }
        if previous.is_empty(){previous=sensor_entities(&store.call_method1("_observed_event",(events,))?)?.1;}
        if !ids.is_disjoint(&previous) || (urgency.lt(3)? && age.le(300)?){return Ok(true)}
    }
    Ok(false)
}

#[pyfunction]
fn sensor_private_contacts<'p>(store:&Obj<'p>,states:&Obj<'p>,limit:usize,now:&Obj<'p>)->PyResult<Bound<'p,pyo3::types::PyTuple>>{
    let timeline=store.getattr("_timeline")?;
    let mut contacts=Vec::new();
    for state in states.try_iter()?{
        let state=state?;
        let mut at=state.getattr("updated_at")?;
        if now.sub(&at)?.call_method0("total_seconds")?.gt(604800)?{continue}
        // One immutable history read instead of separate source, preparation and delivery reads.
        let thread=state.getattr("thread_id")?;
        let events=timeline.call_method1("events",(&thread,))?;
        let prepared=sensor_prepared(&events,false)?;
        let event=store.call_method1("_observed_event",(&events,))?;
        let binding=get(&prepared,"private_contact")?;
        let id=event.getattr("source_event_id")?;
        let age=now.sub(event.getattr("occurred_at")?)?.call_method0("total_seconds")?;
        if !thread.eq(format!("sensory:{id}"))? || !event.getattr("source")?.eq("initiative-review")?
            || !event.getattr("event_type")?.eq("private_opportunity_review")? || age.lt(0)? || age.gt(604800)?
            || !prepared.get_item("source_event_id")?.eq(&id)? || !binding.is_instance_of::<PyDict>() || binding.len()?!=3
            || !binding.contains("mandate_sha256")? || !binding.contains("owner_principal_id")? || !binding.contains("source_sha256")?
            || !binding.get_item("owner_principal_id")?.eq(store.getattr("_initiative_principal_id")?)?
            || !binding.get_item("source_sha256")?.eq(store.call_method1("_private_expression_source_sha256",(&event,))?)?{
            return Err(PyValueError::new_err("private contact history source differs"))
        }
        let mut status="prepared_not_confirmed_delivered";
        let phase=state.getattr("phase")?;
        if phase.eq("expression_delivered")?{
            let Some(delivered)=find_last(&events,"PROACTIVE_EXPRESSION_DELIVERED")? else{continue};
            let data=get(&delivered.getattr("payload")?,"data")?;
            if !data.is_instance_of::<PyDict>() || !get(&data,"channel")?.eq("telegram")? || !get(&data,"source_event_id")?.eq(&id)?
                || !get(&data,"provider_message_id")?.extract::<&str>().is_ok_and(|s|s.starts_with("telegram:")&&s.chars().count()<=240){continue}
            status="delivery_confirmed_no_answer_implied";
            at=delivered.getattr("occurred_at")?;
        }
        let expression=prepared.get_item("expression")?;
        let seconds=now.sub(&at)?.call_method0("total_seconds")?.extract::<f64>()? as i64;
        contacts.push(row!(now.py(),"kind"=>"private_contact","title"=>"Earlier private contact",
            "question"=>&expression,"expression"=>&expression,"phase"=>phase,"status"=>status,
            "occurred_at"=>at.call_method0("isoformat")?,"age_seconds"=>seconds.to_string()));
        if contacts.len()==limit{break}
    }
    pyo3::types::PyTuple::new(now.py(),contacts)
}

#[pyfunction]
fn sensor_original_ids<'p>(event:&Obj<'p>)->PyResult<Bound<'p,PySet>>{
    let observation=event.getattr("payload")?.get_item("observation")?;
    let ids=PySet::empty(event.py())?;
    if observation.get_item("event_type")?.eq("household_observation_batch")?{
        for item in observation.get_item("payload")?.get_item("observations")?.try_iter()?{
            let item=item?;
            ids.add((item.get_item("source")?,item.get_item("source_event_id")?))?;
        }
    }else{ids.add((observation.get_item("source")?,observation.get_item("source_event_id")?))?;}
    Ok(ids)
}
#[pyfunction]
fn sensor_recovery_history<'p>(store:&Obj<'p>,events:&Obj<'p>,cls:&Obj<'p>)->PyResult<Obj<'p>>{
    let err=||PyValueError::new_err("household recovery history differs");
    if !events.is_truthy()? || !events.get_item(0)?.getattr("event_type")?.eq("SENSORY_EVENT_OBSERVED")?{return Err(err())}
    for (i,event) in events.try_iter()?.enumerate(){
        let event=event?;
        if !event.getattr("sequence")?.eq(i+1)? || !digest(&event.getattr("payload")?)?.eq(hex(&event.getattr("payload_sha256")?)?)?{return Err(err())}
    }
    let first=events.get_item(0)?;
    let event=make_event(cls,&first.getattr("payload")?.get_item("data")?,first.getattr("occurred_at")?)?;
    if !store.call_method1("_matches_household_event",(&event,))?.is_truthy()? || !event.getattr("event_type")?.eq("household_observation_review")?{
        return Err(PyValueError::new_err("household recovery source differs"))
    }
    Ok(event)
}

#[pyfunction]
fn sensor_failure_anchor<'p>(row:&Obj<'p>,events:&Obj<'p>,original:&Obj<'p>,authority:&Obj<'p>,policy:&Obj<'p>)->PyResult<Option<Map<'p>>>{
    let len=events.len()?;
    if len<2{return Ok(None)}
    let failed=events.get_item(len-1)?;
    let started=events.get_item(len-2)?;
    let data=failed.getattr("payload")?.get_item("data")?;
    let start=started.getattr("payload")?.get_item("data")?;
    let id=original.getattr("source_event_id")?;
    let expected=row!(row.py(),"contract"=>"SensoryLocalModelReturn/v1","source_event_id"=>&id,
        "operation_id"=>row.get_item("operation_id")?,"claim_revision"=>started.getattr("sequence")?,"error_fingerprint"=>get(&data,"failure_fingerprint")?);
    if !failed.getattr("event_type")?.eq("WILL_USAGE_UNCERTAIN")? || !failed.getattr("sequence")?.eq(row.get_item("revision")?)?
        || !failed.getattr("checkpoint_id")?.eq(row.get_item("checkpoint_id")?)?
        || !started.getattr("event_type")?.eq("WILL_MODEL_STARTED")? || !get(&data,"local_model_end")?.eq(expected)?
        || !get(&data,"usage")?.is_none() || !get(&start,"household_recovery_contract")?.eq("HouseholdProspectiveRecovery/v1")?
        || !get(&start,"owner_mandate_sha256")?.eq(authority)? || start.contains("recovery_predecessor")?{return Ok(None)}
    Ok(Some(row!(row.py(),"contract"=>"HouseholdProspectiveRecovery/v1","thread_id"=>row.get_item("thread_id")?,
        "revision"=>failed.getattr("sequence")?,"failure_sha256"=>hex(&failed.getattr("payload_sha256")?)?,
        "source_sha256"=>hex(&events.get_item(0)?.getattr("payload_sha256")?)?,"source_event_id"=>id,
        "owner_mandate_sha256"=>authority,"household_policy_sha256"=>policy,"failed_at"=>failed.getattr("occurred_at")?.call_method0("isoformat")?)))
}

#[pyfunction]
fn sensor_successor(link:&Obj<'_>,anchor:&Obj<'_>,original:&Obj<'_>,events:&Obj<'_>,source:&Obj<'_>)->PyResult<bool>{
    let payload=link.getattr("payload")?;
    if !get(&payload.get_item("data")?,"recovery_predecessor")?.eq(anchor)?
        || !digest(&payload)?.eq(hex(&link.getattr("payload_sha256")?)?)?
        || !sensor_original_ids(source)?.call_method1("isdisjoint",(sensor_original_ids(original)?,))?.is_truthy()?{return Ok(false)}
    let mut completed=None;
    for event in events.try_iter()?{
        let event=event?;
        if event.getattr("event_type")?.eq("WILL_DECIDED")? && event.getattr("sequence")?.gt(link.getattr("sequence")?)?{
            if completed.is_some(){return Ok(false)}
            completed=Some(event);
        }
    }
    let Some(event)=completed else{return Ok(false)};
    let data=event.getattr("payload")?.get_item("data")?;
    let usage=link.py().import("eva.application.conversation")?.getattr("ConversationModelUsage")?.call_method1("from_wire",(data.get_item("usage")?,))?;
    Ok(usage.getattr("measurement")?.eq("measured")? && usage.getattr("model_attempts")?.ge(1)?
        && get(&data,"source_event_id")?.eq(source.getattr("source_event_id")?)?)
}
pub(super) fn register(m:&Bound<'_,PyModule>)->PyResult<()>{
    add!(m,sensor_observed,sensor_household_event,sensor_prepared,sensor_entities,sensor_cooldown,sensor_private_contacts,
        sensor_original_ids,sensor_recovery_history,sensor_failure_anchor,sensor_successor);
    Ok(())
}

//! Only a strictly pre-dispatch failure may be reclassified. Never infer
//! provider success or an unused lease from the absence of a later receipt.
use super::*;

#[pyfunction]
fn sensor_retryable(events:&Obj<'_>,fingerprint:&str)->PyResult<bool>{
    if !events.is_truthy()? || !events.get_item(0)?.getattr("event_type")?.eq("SENSORY_EVENT_OBSERVED")?{return Ok(false)}
    for item in events.try_iter()?.skip(1){
        let item=item?;
        match item.getattr("event_type")?.extract::<&str>()?{
            "WILL_EVALUATION_CLAIMED"|"WILL_EVALUATION_RECLAIMED"=>continue,
            "RECOVERY_FAILED"|"RECOVERY_NEEDS_HELP"=>{
                let data=get(&item.getattr("payload")?,"data")?;
                if !data.is_instance_of::<PyDict>() || !get(&data,"error_fingerprint")?.eq(fingerprint)?{return Ok(false)}
            }
            _=>return Ok(false)
        }
    }
    Ok(true)
}

#[pyfunction]
fn sensor_needs_read(store:&Obj<'_>,event:&Obj<'_>,now:&Obj<'_>)->PyResult<bool>{
    if !store.getattr("_household_binding")?.is_none(){
        if !store.call_method1("_matches_household_event",(event,))?.is_truthy()?{
            return Err(PyValueError::new_err("household review source differs"))
        }
        return Ok(false)
    }
    if store.getattr("_context_reviews_only")?.is_truthy()?{
        if !event.getattr("source")?.eq("initiative-review")? || !event.getattr("event_type")?.eq("private_opportunity_review")?{
            return Err(PyValueError::new_err("private review source differs"))
        }
        return Ok(false)
    }
    let at=event.getattr("occurred_at")?;
    let restart=store.getattr("_recovery_started_at")?;
    Ok(now.sub(&at)?.gt(store.getattr("_observation_freshness")?)? || (!restart.is_none() && at.lt(restart)?))
}
#[pyfunction]
fn sensor_stale(store:&Obj<'_>,claim:&Obj<'_>,now:&Obj<'_>)->PyResult<bool>{
    if store.getattr("_context_reviews_only")?.is_truthy()? || !store.getattr("_household_binding")?.is_none(){return Ok(false)}
    let event=claim.getattr("event")?;
    if !ha(&event.getattr("source")?){return Ok(false)}
    let history=store.getattr("_timeline")?.call_method1("events",(claim.getattr("thread_id")?,))?;
    let mut reclaims=0;
    for item in history.try_iter()?{
        if item?.getattr("event_type")?.eq("WILL_EVALUATION_RECLAIMED")?{
            reclaims+=1;
            if reclaims>=2{return Ok(true)}
        }
    }
    let age=store.getattr("_max_historical_batch_age")?;
    if age.is_none(){return Ok(false)}
    let cutoff=now.sub(age)?;
    let kind=event.getattr("event_type")?;
    let payload=event.getattr("payload")?;
    let revalidated=kind.eq("observation_revalidated")?;
    let mut members=now.py().None().into_bound(now.py());
    if kind.eq("historical_observation_batch")?{members=get(&payload,"historical_observations")?;}
    else if revalidated{
        let hist=get(&payload,"historical_observation")?;
        if hist.is_instance_of::<PyDict>(){
            let prior=get(&hist,"payload")?;
            if prior.is_instance_of::<PyDict>(){members=get(&prior,"historical_observations")?;}
        }
        if members.is_none() && history.is_truthy()?{return history.get_item(0)?.getattr("occurred_at")?.lt(&cutoff)}
    }
    if members.is_instance_of::<PyList>() && members.is_truthy()?{
        let parse=now.py().import("eva.contracts.timestamps")?.getattr("parse_utc_timestamp")?;
        return now.py().import("eva_dialogue_rs")?.call_method1("stale_batch",(members,cutoff,parse))?.is_truthy()
    }
    Ok(!revalidated && event.getattr("occurred_at")?.lt(cutoff)?)
}

#[pyfunction]
pub(super) fn sensor_claim_current(state:&Obj<'_>,claim:&Obj<'_>,phase:&str,now:&Obj<'_>)->PyResult<bool>{
    let deadline=state.getattr("deadline")?;
    Ok(state.getattr("phase")?.eq(phase)? && state.getattr("status")?.eq("active")?
        && state.getattr("revision")?.eq(claim.getattr("revision")?)? && !deadline.is_none() && deadline.gt(now)?)
}

#[pyfunction]
fn sensor_review_sources(payload:&Obj<'_>)->PyResult<std::collections::BTreeMap<String,String>>{
    let mut selected=std::collections::BTreeMap::new();
    let mut add=|value:&Obj<'_>|->PyResult<()>{
        if !ha(&get(value,"source")?){return Ok(())}
        let key=value.get_item("source_event_id")?.extract::<String>()?;
        let checksum=value.get_item("source_sha256")?;
        if !valid_sha(&checksum){return Err(PyValueError::new_err("sensor inbox source differs"))}
        if let Some(previous)=selected.insert(key,checksum.extract::<String>()?){
            if !checksum.eq(previous)?{return Err(PyValueError::new_err("conflicting sensor review source hashes"))}
        }
        Ok(())
    };
    if payload.contains("life_context")?{
        let context=payload.get_item("life_context")?;
        if context.contains("observations")?{
            for source in context.get_item("observations")?.try_iter()?{add(&source?)?;}
        }
    }
    if payload.contains("attention_source_change")?{add(&payload.get_item("attention_source_change")?)?;}
    Ok(selected)
}

#[pyfunction]
fn sensor_reusable_silence<'p>(payload:&Obj<'p>,sha:&Obj<'p>)->PyResult<Option<Map<'p>>>{
    let checksum=hex(sha)?;
    if !digest(payload)?.eq(&checksum)?{return Ok(None)}
    let data=payload.get_item("data")?;
    let usage=get(&data,"usage")?;
    let provenance=get(&data,"memory_search_context")?;
    if !usage.is_instance_of::<PyDict>() || !provenance.is_instance_of::<PyDict>(){return Ok(None)}
    let input=get(&provenance,"private_review_input_sha256")?;
    if !input.is_instance_of::<PyString>() || input.len()?!=64 || !get(&data,"disposition")?.eq("silence")?
        || !get(&data,"urgency")?.eq(0)? || data.contains("initiative")? || data.contains("next_attention")?
        || data.contains("feedback_application")? || !get(&usage,"measurement")?.eq("measured")?
        || !get(&usage,"model_attempts")?.eq(1)? || !get(&usage,"tool_calls")?.eq(1)?
        || !get(&usage,"input_tokens")?.is_truthy()? || provenance.contains("reused_decision_sha256")?{return Ok(None)}
    Ok(Some(row!(payload.py(),"input_sha256"=>input,"decision_sha256"=>checksum)))
}

#[pyfunction]
fn sensor_revalidated(claim:&Obj<'_>,event:&Obj<'_>,now:&Obj<'_>)->PyResult<()>{
    let original=claim.getattr("event")?;
    if !event.getattr("source")?.eq(original.getattr("source")?)?
        || !event.getattr("source_event_id")?.eq(original.getattr("source_event_id")?)?
        || !event.getattr("event_type")?.eq("observation_revalidated")? || event.getattr("occurred_at")?.gt(now)?{
        return Err(PyValueError::new_err("revalidated observation identity or timestamp differs"))
    }
    Ok(())
}

pub(super) fn register(m:&Bound<'_,PyModule>)->PyResult<()>{
    add!(m,sensor_retryable,sensor_needs_read,sensor_stale,sensor_claim_current,sensor_review_sources,sensor_reusable_silence,sensor_revalidated);
    Ok(())
}

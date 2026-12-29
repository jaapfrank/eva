//! Canonical request and delivery evidence share the same wire contract.
use super::*;
use std::collections::HashSet;
pub(super) fn register(m:&Bound<'_,PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(fanout_validate,m)?)?;
    m.add_function(wrap_pyfunction!(fanout_payload,m)?)?;
    m.add_function(wrap_pyfunction!(fanout_parse,m)?)?;
    m.add_function(wrap_pyfunction!(fanout_matches,m)?)?;
    m.add_function(wrap_pyfunction!(fanout_result,m)?)?;
    m.add_function(wrap_pyfunction!(fanout_index,m)?)
}
const REQUEST:&str="EvaFanoutDeliveryRequest/v1";
const RECEIPT:&str="EvaFanoutRecipientReceipt/v1";
fn bounded(v:&Obj<'_>,max:usize)->PyResult<bool>{
    Ok(v.is_instance_of::<PyString>() && v.len()? <= max && v.call_method0("strip")?.is_truthy()?)
}

#[pyfunction]
fn fanout_validate(obj:&Obj<'_>,receipt:bool,utc:&Obj<'_>) -> PyResult<()> {
    if receipt {
        if !bounded(&obj.getattr("recipient")?,160)? {return Err(bad("fan-out receipt recipient is invalid"));}
        if !obj.getattr("idempotency_key")?.extract::<&str>()?.starts_with("fanout:") {return Err(bad("fan-out receipt idempotency key is invalid"));}
        let hash=obj.getattr("message_sha256")?;
        if !matches!(hash.extract::<&str>(), Ok(h) if h.len()==64 && h.bytes().all(|c| c.is_ascii_hexdigit())) {
            return Err(bad("fan-out receipt content hash is invalid"));
        }
        let provider=obj.getattr("provider_receipt_id")?;
        let reason=obj.getattr("reason_code")?;
        match obj.getattr("status")?.extract::<&str>()? {
            "accepted" => if !provider.is_truthy()? || !reason.is_none() {return Err(bad("accepted fan-out receipt is incomplete"));},
            "rejected" => if !provider.is_none() || !reason.is_truthy()? {return Err(bad("rejected fan-out receipt is incomplete"));},
            _ => return Err(bad("fan-out receipt status is invalid")),
        }
        ingress::timestamp(obj,utc,"observed_at","fan-out receipt time must be UTC","fan-out receipt time must use whole seconds")
    } else {
        for (key,n,message) in [("operation_id",240,"fan-out operation identity is invalid"),
            ("requested_by",240,"fan-out requester is invalid"),("message",4096,"fan-out message is invalid")] {
            if !bounded(&obj.getattr(key)?,n)? {return Err(bad(message));}
        }
        let recipients=obj.getattr("recipients")?;
        if !(1..=8).contains(&recipients.len()?) {return Err(bad("fan-out recipient count is outside 1..8"));}
        let mut seen=HashSet::new();
        for v in recipients.try_iter()? {
            let item=v?;
            if !bounded(&item,160)? || !seen.insert(item.extract::<String>()?) {
                return Err(bad("fan-out recipients are invalid or duplicated"));
            }
        }
        ingress::timestamp(obj,utc,"created_at","fan-out creation time must be UTC","fan-out creation time must use whole seconds")
    }
}

fn shape(receipt:bool) -> (&'static str,&'static str,&'static [&'static str]) {
    if receipt {(RECEIPT,"observed_at",&["recipient","idempotency_key","message_sha256","status","provider_receipt_id","reason_code"])}
    else {(REQUEST,"created_at",&["operation_id","requested_by","message"])}
}

#[pyfunction]
fn fanout_payload<'p>(obj:&Obj<'p>,receipt:bool) -> PyResult<Bound<'p,PyDict>> {
    let (contract,time,fields)=shape(receipt);
    let out=PyDict::new(obj.py());
    out.set_item("contract",contract)?;
    out.set_item(time,obj.getattr(time)?.call_method0("isoformat")?.call_method1("replace",("+00:00","Z"))?)?;
    for &field in fields {out.set_item(field,obj.getattr(field)?)?;}
    if !receipt {
        out.set_item("message_sha256",obj.getattr("message_sha256")?)?;
        out.set_item("recipients",obj.getattr("recipients")?.call_method0("__iter__")?.try_iter()?.collect::<PyResult<Vec<_>>>()?)?;
    }
    Ok(out)
}

#[pyfunction]
fn fanout_parse<'p>(class:&Obj<'p>,raw:&Obj<'p>,receipt:bool,dt:&Obj<'p>,err:&Obj<'p>) -> PyResult<Obj<'p>> {
    let (contract,time,fields)=shape(receipt);
    let parse=|| -> PyResult<Obj<'p>> {
        if !get(raw,"contract")?.eq(contract)? {return Err(bad("contract"));}
        let kw=PyDict::new(raw.py());
        for &field in fields {kw.set_item(field,raw.get_item(field)?)?;}
        kw.set_item(time,dt.call_method1("fromisoformat",(raw.get_item(time)?,))?)?;
        if !receipt {
            let list=raw.get_item("recipients")?;
            if !list.is_instance_of::<PyList>() {return Err(bad("recipients"));}
            kw.set_item("recipients",PyTuple::new(raw.py(),list.cast::<PyList>()?.iter())?)?;
        }
        class.call((),Some(&kw))
    };
    let value=match parse(){
        Ok(v)=>v,
        Err(_) =>return Err(PyErr::from_value(err.call1((if receipt {"fan-out receipt is malformed"} else {"fan-out request is malformed"},))?)),
    };
    if !value.call_method0("to_payload")?.eq(raw)? {
        return Err(PyErr::from_value(err.call1((if receipt {"fan-out receipt shape differs"} else {"fan-out request shape or hash differs"},))?));
    }
    Ok(value)
}

#[pyfunction]
fn fanout_matches(request:&Obj<'_>,receipt:&Obj<'_>,recipient:&Obj<'_>) -> PyResult<bool> {
    Ok(request.getattr("recipients")?.contains(recipient)? && receipt.getattr("recipient")?.eq(recipient)?
        && receipt.getattr("message_sha256")?.eq(request.getattr("message_sha256")?)?
        && receipt.getattr("idempotency_key")?.eq(request.call_method1("idempotency_key",(recipient,))?)?)
}

#[pyfunction]
fn fanout_result<'p>(request:&Obj<'p>,receipts:&Obj<'p>) -> PyResult<Bound<'p,PyDict>> {
    let mut accepted=0usize;
    let items=PyList::empty(request.py());
    for r in receipts.try_iter()? {
        let r=r?;
        accepted+=usize::from(r.getattr("status")?.eq("accepted")?);
        items.append(r.call_method0("to_payload")?)?;
    }
    let out=PyDict::new(request.py());
    out.set_item("contract","EvaFanoutDeliveryResult/v1")?;
    out.set_item("accepted_count",accepted)?;
    out.set_item("rejected_count",items.len()-accepted)?;
    out.set_item("status",if items.len()>accepted {"completed_with_rejections"}else{"completed"})?;
    out.set_item("receipts",items)?;
    out.set_item("request_sha256",request.getattr("request_sha256")?)?;
    Ok(out)
}

// Rebuild from one fresh timeline snapshot. A validly encoded receipt is not
// sufficient evidence unless its exact request and recipient were prepared.
#[pyfunction]
fn fanout_index<'p>(request:&Obj<'p>,events:&Obj<'p>,class:&Obj<'p>,err:&Obj<'p>) -> PyResult<(Bound<'p,PyDict>,Bound<'p,PyDict>)>{
    let prepared=PyDict::new(events.py());
    let recorded=PyDict::new(events.py());
    let invalid=|msg:&str| -> PyResult<PyErr>{Ok(PyErr::from_value(err.call1((msg,))?))};
    for event in events.try_iter()? {
        let event=event?;
        let kind=event.getattr("event_type")?;
        let prepare=kind.eq("FANOUT_RECIPIENT_PREPARED")?;
        if !prepare && !kind.eq("FANOUT_RECIPIENT_RECORDED")? {continue;}
        let data=get(&event.getattr("payload")?,"data")?;
        let recipient=get(&data,"recipient")?;
        if !request.getattr("recipients")?.contains(&recipient)? {return Err(invalid("fan-out recipient is outside request")?);}
        if prepare {
            if prepared.contains(&recipient)? || !get(&data,"message_sha256")?.eq(request.getattr("message_sha256")?)?
                || !get(&data,"request_sha256")?.eq(request.getattr("request_sha256")?)?
                || !get(&data,"idempotency_key")?.eq(request.call_method1("idempotency_key",(&recipient,))?)? || data.len()?!=4 {
                return Err(invalid("fan-out preparation differs")?);
            }
            prepared.set_item(recipient,data)?;
        } else {
            if recorded.contains(&recipient)? {return Err(invalid("fan-out recipient has duplicate results")?);}
            if !prepared.contains(&recipient)? {return Err(invalid("fan-out recipient was not durably prepared")?);}
            let receipt=class.call_method1("from_payload",(data,))?;
            if !fanout_matches(request,&receipt,&recipient)? {return Err(invalid("fan-out receipt authority differs")?);}
            recorded.set_item(recipient,receipt)?;
        }
    }
    Ok((prepared,recorded))
}

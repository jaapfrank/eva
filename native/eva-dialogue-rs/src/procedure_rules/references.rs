//! Persistent references contain identifiers, never execution authority.
//! Recheck the sealed receipt, live owner grant and current bytes on reuse.
use super::*;
use pyo3::exceptions::{PyKeyError,PyRecursionError};
use std::collections::HashSet;
pub(super) fn register(m:&Bound<'_,PyModule>)->PyResult<()>{
    m.add_function(wrap_pyfunction!(procedure_save_arguments,m)?)?;
    m.add_function(wrap_pyfunction!(procedure_artifact,m)?)?;
    m.add_function(wrap_pyfunction!(procedure_designate,m)?)?;
    m.add_function(wrap_pyfunction!(procedure_current,m)?)?;
    m.add_function(wrap_pyfunction!(procedure_candidates,m)?)?;
    m.add_function(wrap_pyfunction!(procedure_thread,m)?)?;
    m.add_function(wrap_pyfunction!(procedure_scopes,m)?)?;
    m.add_function(wrap_pyfunction!(procedure_find,m)?)?;
    Ok(())
}
const SCOPE:&[&str]=&["tenant_id","installation_id","principal_id","project_id"];
const TRUST:&str="model_inference_unconfirmed";
fn nonempty(v:&Obj<'_>)->PyResult<bool>{Ok(v.is_instance_of::<PyString>()&&v.is_truthy()?)}
fn default_map<'p>(d:&Obj<'p>,key:&str)->PyResult<Obj<'p>>{
    if d.contains(key)?{d.get_item(key)}else{Ok(PyDict::new(d.py()).into_any())}
}
fn reject(py:Python<'_>,msg:&str)->PyResult<PyErr>{
    Ok(PyErr::from_value(py.import("eva.application.procedure_references")?.call_method1("ProcedureReferenceRejected",(msg,))?))
}
fn parse_error(py:Python<'_>,error:PyErr,msg:&str)->PyResult<PyErr>{
    if error.is_instance_of::<PyKeyError>(py)||error.is_instance_of::<PyTypeError>(py)||
        error.is_instance_of::<PyValueError>(py)||error.is_instance_of::<PyRecursionError>(py){
        let e=reject(py,msg)?;
        e.set_cause(py,Some(error));
        return Ok(e);
    }
    Ok(error)
}
#[pyfunction]
fn procedure_save_arguments<'p>(admission:&Obj<'p>)->PyResult<Obj<'p>>{
    let py=admission.py();
    let args=default_map(admission,"action_arguments")?;
    if !get(admission,"action_name")?.eq("use_connector_tool")?{return Ok(args);}
    let output=default_map(admission,"receipt_output")?;
    let decode=||py.import("json")?.call_method1("loads",(args.get_item("arguments_json")?,));
    let decoded=match decode(){Ok(d)=>d,Err(e)=>return Err(parse_error(py,e,"invalid connector save arguments")?)};
    let tool=get(&args,"tool_id")?;
    check(py,decoded.is_instance_of::<PyDict>()&&decoded.eq(get(admission,"request_arguments")?)?&&
        tool.is_instance_of::<PyString>()&&tool.eq(get(&output,"tool_id")?)?,"connector save binding differs")?;
    Ok(decoded)
}
fn save_hash<'p>(source:&Obj<'p>)->PyResult<Obj<'p>>{
    digest(attrs(source,&["admission","proof"])?.as_any())
}
type Artifact<'p>=(Obj<'p>,Obj<'p>,Obj<'p>,Obj<'p>,Obj<'p>,Obj<'p>);
#[pyfunction]
fn procedure_artifact<'p>(scope:&Obj<'p>,call:&Obj<'p>,source:&Obj<'p>)->PyResult<Artifact<'p>>{
    let py=scope.py();
    let a=source.getattr("admission")?;
    let proof=source.getattr("proof")?;
    let output=default_map(&a,"receipt_output")?;
    let args=procedure_save_arguments(&a)?;
    let bad="not a bound verified save";
    check(py,args.is_instance_of::<PyDict>()&&proof.is_instance_of::<PyDict>()&&output.is_instance_of::<PyDict>(),bad)?;
    let observed=get(&proof,"observed")?;
    let expected=get(&proof,"expected")?;
    let path=get(&args,"path")?;
    let content=get(&args,"content")?;
    let evidence=get(&proof,"evidence")?;
    check(py,source.getattr("scope")?.eq(scope)?&&get(&a,"principal_id")?.eq(scope.getattr("principal_id")?)?&&
        get(&a,"action_call_id")?.eq(call)?&&source.getattr("terminal_event_type")?.eq("STATE_VERIFIED")?&&
        get(&output,"transport")?.eq("mcp_gateway")?&&!matches!(get(&output,"operation_kind")?.extract::<&str>(),Ok("invoke"|"read"))&&
        !flag(&get(&output,"external_state_verified")?,false)&&evidence.is_instance_of::<PyDict>()&&
        get(&evidence,"source")?.eq("mcp_gateway_readback")?&&observed.is_instance_of::<PyDict>()&&expected.eq(&observed)?&&
        content.is_instance_of::<PyString>()&&get(&observed,"content")?.eq(&content)?&&nonempty(&path)?,bad)?;
    let config=get(&a,"request_tool_configuration_sha256")?;
    let request=get(&a,"request_arguments")?;
    let observation=get(&a,"request_observation_arguments")?;
    check(py,hex_digest(&config)&&get(&output,"tool_configuration_sha256")?.eq(&config)?&&get(&a,"request_expected_proof")?.eq(&expected)?&&
        observation.is_instance_of::<PyDict>()&&get(&observation,"path")?.eq(&path)?&&request.is_instance_of::<PyDict>()&&
        get(&request,"path")?.eq(&path)?&&get(&request,"content")?.eq(&content)?,"save proof binding differs")?;
    let message=get(&a,"source_message_id")?;
    let conversation=get(&a,"conversation_id")?;
    check(py,nonempty(&message)?&&nonempty(&conversation)?,"source identity missing")?;
    Ok((args,config,message,conversation,sha_bytes(&content.call_method0("encode")?)?,save_hash(source)?))
}
fn doc_key(scope:&Obj<'_>,receipt:&Obj<'_>)->PyResult<String>{
    Ok(format!("procedure-reference:{}",digest(row!(scope.py(),"scope"=>asdict(scope)?,"receipt"=>receipt).as_any())?))
}
fn private<'p>(api:&Obj<'p>,scope:&Obj<'p>)->PyResult<Obj<'p>>{
    api.get_item("MemoryAudience")?.call_method("private_person",(),Some(&attrs(scope,&["principal_id"])?))
}
#[pyfunction]
fn procedure_designate<'p>(api:&Obj<'p>,service:&Obj<'p>,scope:&Obj<'p>,call:&Obj<'p>,usage:&Obj<'p>,now:&Obj<'p>,expiry:&Obj<'p>)->PyResult<Obj<'p>>{
    let py=api.py();
    check(py,usage.is_instance_of::<PyString>()&&usage.call_method0("strip")?.is_truthy()?&&usage.len()?<=1000,"invalid applicability description")?;
    let instant=api.get_item("_instant")?;
    check(py,instant.call1((expiry,))?.gt(instant.call1((now,))?)?,"expired reference")?;
    let source=service.getattr("_host")?.call_method1("load_save",(scope,call))?;
    let (args,config,message,conversation,hash,receipt)=procedure_artifact(scope,call,&source)?;
    let id=doc_key(scope,&receipt)?;
    let reference=api.get_item("ProcedureReference")?.call1((&id,usage.call_method0("strip")?,args.get_item("path")?,hash,call,&message,config,&receipt,expiry))?;
    procedure_current(api,service,scope,&reference,now)?;
    let wire=row!(py,"contract"=>"ProcedureReference/v1");
    wire.call_method1("update",(asdict(&reference)?,))?;
    let json=py.import("json")?.call_method("dumps",(wire,),Some(&row!(py,"sort_keys"=>true)))?;
    let fields=attrs(scope,SCOPE)?;
    fields.call_method1("update",(row!(py,"conversation_id"=>conversation,"document_id"=>id,"content"=>json,
        "occurred_at"=>now,"source_ref"=>message,"evidence_ref"=>format!("verified-save:{receipt}"),
        "privacy_class"=>"confidential","trust"=>TRUST,"audience"=>private(api,scope)?,"retention_until"=>expiry),))?;
    let document=api.get_item("ConversationMemoryDocument")?.call((),Some(&fields))?;
    service.getattr("_sources")?.call_method1("record_source",(document,))?;
    Ok(reference)
}
#[pyfunction]
fn procedure_current<'p>(api:&Obj<'p>,service:&Obj<'p>,scope:&Obj<'p>,reference:&Obj<'p>,now:&Obj<'p>)->PyResult<Obj<'p>>{
    let py=api.py();
    let instant=api.get_item("_instant")?;
    let host=service.getattr("_host")?;
    let msg=reference.getattr("source_message_id")?;
    let path=reference.getattr("path")?;
    let allowed=||->PyResult<bool>{Ok(host.call_method1("source_active",(scope,&msg))?.is_truthy()?&&
        host.call_method1("permits",(scope,&path))?.is_truthy()?)};
    check(py,instant.call1((now,))?.lt(instant.call1((reference.getattr("retention_until")?,))?)?&&allowed()?,"source expired, revoked or not permitted")?;
    let call=reference.getattr("source_call_id")?;
    let source=host.call_method1("load_save",(scope,&call))?;
    // A reference cannot point at a different permitted file with identical
    // bytes, or borrow a different call's valid receipt.
    let admission=source.getattr("admission")?;
    let args=procedure_save_arguments(&admission)?;
    check(py,source.getattr("scope")?.eq(scope)?&&source.getattr("terminal_event_type")?.eq("STATE_VERIFIED")?&&
        save_hash(&source)?.eq(reference.getattr("receipt_sha256")?)?&&
        get(&admission,"source_message_id")?.eq(&msg)?&&get(&admission,"action_call_id")?.eq(&call)?&&
        get(&admission,"request_tool_configuration_sha256")?.eq(reference.getattr("tool_configuration_sha256")?)?&&
        get(&args,"path")?.eq(&path)?,"durable save source changed")?;
    let current=host.call_method1("read_current",(scope,&path))?;
    check(py,current.is_instance_of::<PyBytes>()&&sha_bytes(&current)?.eq(reference.getattr("content_sha256")?)?,"artifact changed")?;
    check(py,allowed()?,"source revoked during read")?;
    Ok(current)
}

fn resolve_wire<'p>(api:&Obj<'p>,doc:&Obj<'p>,id:&Obj<'p>,scope:&Obj<'p>)->PyResult<Obj<'p>>{
    let wire=api.py().import("json")?.call_method1("loads",(doc.getattr("content")?,))?;
    if !wire.is_instance_of::<PyDict>()||!wire.call_method1("pop",("contract",))?.eq("ProcedureReference/v1")?{
        return Err(PyValueError::new_err("contract"));
    }
    let reference=api.get_item("ProcedureReference")?.call((),Some(wire.cast::<PyDict>()?))?;
    let receipt=reference.getattr("receipt_sha256")?;
    if !reference.getattr("document_id")?.eq(id)?||!doc.getattr("document_id")?.eq(id)?||
        !reference.getattr("retention_until")?.eq(doc.getattr("retention_until")?)?||
        !doc.getattr("source_ref")?.eq(reference.getattr("source_message_id")?)?||
        !doc.getattr("evidence_ref")?.eq(format!("verified-save:{receipt}"))?||!id.eq(doc_key(scope,&receipt)?)?{
        return Err(PyValueError::new_err("binding"));
    }
    Ok(reference)
}
#[pyfunction]
fn procedure_candidates<'p>(api:&Obj<'p>,service:&Obj<'p>,scope:&Obj<'p>,ids:&Obj<'p>,now:&Obj<'p>)->PyResult<Bound<'p,PyTuple>>{
    let py=api.py();
    let mut keys=HashSet::new();
    check(py,ids.len()?<=8,"candidate bound exceeded")?;
    for id in ids.try_iter()?{check(py,keys.insert(id?.extract::<String>()?),"candidate bound exceeded")?;}
    let mut out=Vec::new();
    let mut remaining=api.get_item("MAX_RESOLVED_CONTENT_BYTES")?.extract::<usize>()?;
    let query=attrs(scope,&["principal_id","project_id"])?;
    let sources=service.getattr("_sources")?;
    for id in ids.try_iter()?{
        let id=id?;
        let doc=sources.call_method("resolve_source",(&id,),Some(&query))?;
        if doc.is_none(){continue;}
        for k in SCOPE{check(py,doc.getattr(*k)?.eq(scope.getattr(*k)?)?,"source scope differs")?;}
        check(py,doc.getattr("audience")?.eq(private(api,scope)?)?&&doc.getattr("trust")?.eq(TRUST)?,"source scope differs")?;
        let reference=match resolve_wire(api,&doc,&id,scope){
            Ok(value)=>value,Err(e)=>return Err(parse_error(py,e,"invalid source reference")?)
        };
        let current=procedure_current(api,service,scope,&reference,now)?;
        let mut package=None;
        let mut envelope=None;
        let projected=if reference.getattr("path")?.extract::<&str>()?.ends_with(".skill.json"){
            let skills=py.import("eva.application.skill_packages")?;
            check(py,current.len()?<=skills.getattr("MAX_PACKAGE_BYTES")?.extract::<usize>()?*2,"skill package envelope exceeds bound")?;
            let decode=||skills.getattr("AgentSkillPackage")?.call_method1("from_wire",(py.import("json")?.call_method1("loads",(&current,))?,));
            let skill=match decode(){Ok(s)=>s,Err(e)=>return Err(parse_error(py,e,"invalid current skill package")?)};
            let text=skill.call_method1("resource",("SKILL.md",))?;
            package=Some(skill);
            envelope=Some(current);
            text
        }else{current};
        let size=projected.len()?;
        check(py,size<=remaining,"resolved content bound exceeded")?;
        remaining-=size;
        let text=match projected.call_method1("decode",("utf-8","strict")){
            Ok(value)=>value,Err(e)=>return Err(parse_error(py,e,"procedure is not UTF-8 text")?)
        };
        out.push(api.get_item("ResolvedProcedure")?.call1((reference,text,package,envelope))?);
    }
    PyTuple::new(py,out)
}

#[pyfunction]
fn procedure_thread(identity:&Obj<'_>)->PyResult<String>{
    let py=identity.py();
    let invalid="procedure action identity differs";
    check(py,identity.is_instance_of::<PyDict>(),invalid)?;
    let namespace=identity.contains("execution_namespace")?;
    let step=get(identity,"step_index")?;
    check(py,identity.len()?==4+usize::from(namespace)&&step.is_exact_instance_of::<PyInt>()&&step.ge(0)?,invalid)?;
    for key in ["principal_id","conversation_id","message_id"]{check(py,nonempty(&get(identity,key)?)?,invalid)?;}
    if namespace{
        let value=identity.get_item("execution_namespace")?;
        let valid=value.extract::<&str>().ok().and_then(|v|v.strip_prefix("background-work:")).is_some_and(hex_str);
        check(py,valid,"procedure execution namespace differs")?;
    }
    Ok(format!("procedure-action:{}",digest(identity)?))
}
#[pyfunction]
fn procedure_scopes<'p>(host:&Obj<'p>,turn:&Obj<'p>,scope:&Obj<'p>)->PyResult<Bound<'p,PyTuple>>{
    host.call_method1("_host",(turn,))?;
    let principal=turn.getattr("principal_id")?;
    let tenant=turn.getattr("tenant_id")?;
    let installation=turn.getattr("installation_id")?;
    let project=turn.getattr("project_id")?;
    let make=|p:&Obj<'p>|scope.call1((&tenant,&installation,p,&project));
    let mut scopes=vec![make(&principal)?];
    let resolver=host.getattr("private_owner_resolver")?;
    if !resolver.is_none(){
        let mut seen=HashSet::from([principal.extract::<String>()?]);
        for id in resolver.call_method1("aliases",(turn,))?.try_iter()?{
            let id=id?;
            if seen.insert(id.extract::<String>()?){scopes.push(make(&id)?);}
        }
    }
    PyTuple::new(turn.py(),scopes)
}

// Resolve each principal once in host preference order. The first matching
// source owns the projection. A rejected match never falls through to a
// different alias. Improvement checks ask the clock again for each host read.
#[pyfunction]
fn procedure_find<'p>(actions:&Obj<'p>,turn:&Obj<'p>,service:&Obj<'p>,id:&Obj<'p>,now:&Obj<'p>)->PyResult<(Option<Obj<'p>>,Obj<'p>)>{
    let py=actions.py();
    let ids=PyTuple::new(py,[id])?;
    for scope in actions.call_method1("_scopes",(turn,))?.try_iter()?{
        let scope=scope?;
        let current=if now.is_none(){actions.call_method0("clock")?}else{now.clone()};
        let found=service.call_method("resolve_candidates",(&scope,&ids),Some(&row!(py,"now"=>current)))?;
        if found.is_truthy()?{return Ok((Some(scope),found));}
    }
    Ok((None,PyTuple::empty(py).into_any()))
}

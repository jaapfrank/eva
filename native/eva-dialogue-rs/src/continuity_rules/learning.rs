//! Validate every revision and predecessor before projecting a single head.
use super::*;
use pyo3::types::PyBytes;

const PREFIX:&str = "human-understanding:";
const CONTENT: &str = "Eva human understanding v1\n";
const RECORD:&[&str] = &["kind","interpretation","uncertainty_reason","review_at","outcome",
    "previous_source_ref","previous_evidence_ref","version","source_text_sha256","recorded_at"];

pub(super) fn register(m:&Bound<'_,PyModule>) -> PyResult<()> {
    expose!(m, learning_feedback, learning_reference, learning_timestamp, learning_record,
        learning_encode, learning_parse, learning_document_id, learning_context, learning_entry, current_learning_chain);
    Ok(())
}

fn require(condition:bool, message:&'static str) -> PyResult<()> {
    if condition { Ok(()) } else { Err(PyValueError::new_err(message)) }
}
fn fields(d:&Obj<'_>, keys:&[&str]) -> PyResult<bool> {
    if !d.is_instance_of::<PyDict>() || d.len()? != keys.len() { return Ok(false); }
    for k in keys { if !d.contains(*k)? { return Ok(false); } }
    Ok(true)
}
use crate::valid_sha256 as hash;
fn string(o:&Obj<'_>) -> String { o.extract().unwrap_or_default() }

#[pyfunction]
pub(crate) fn learning_feedback<'p>(value:&Obj<'p>, source:&Obj<'p>) -> PyResult<Obj<'p>> {
    require(fields(value,&["intent_id","feedback_sha256","adjustment","usefulness","timing","nuisance",
        "usefulness_quote","timing_quote","nuisance_quote"])?,"feedback application fields differ")?;
    let intent = value.get_item("intent_id")?;
    let sha = value.get_item("feedback_sha256")?;
    require(is_str(&intent) && (1..=200).contains(&intent.len()?) && hash(&string(&sha))
        && (1..=400).contains(&string(&value.get_item("adjustment")?).trim().chars().count()),
        "feedback application reference differs")?;
    let mut quotes = Vec::new();
    for key in ["usefulness","timing","nuisance"] {
        let rating = string(&value.get_item(key)?);
        let q = value.get_item(format!("{key}_quote"))?;
        let quote = string(&q);
        require(matches!(rating.as_str(),"unknown"|"positive"|"negative"|"mixed")
            && is_str(&q) && q.len()?<=240 && (rating=="unknown")==quote.trim().is_empty(),
            "feedback assessment requires actual evidence or unknown")?;
        quotes.push(quote);
    }
    if !source.is_none() {
        let feedback = get(source,"owner_feedback")?;
        let s = string(&feedback);
        require(get(source,"intent_id")?.eq(intent)? && get(source,"owner_feedback_sha256")?.eq(sha)?
            && is_str(&feedback) && quotes.iter().all(|q| s.contains(q)),"feedback assessment source differs")?;
    }
    value.call_method0("copy")
}

pub(crate) fn learning_limit(py: Python<'_>) -> PyResult<usize> {
    py.import("eva.application.human_understanding")?.getattr("MAX_LEARNING_RECORDS")?.extract()
}

pub(crate) fn learning_id(value: &str) -> bool {
    value.strip_prefix(PREFIX).is_some_and(hash)
}

#[pyfunction]
pub(crate) fn learning_reference(value:&Obj<'_>) -> bool { value.extract::<&str>().is_ok_and(learning_id) }

#[pyfunction]
pub(crate) fn learning_timestamp(value:&Obj<'_>) -> PyResult<String> {
    let s = string(value);
    let valid = || -> Option<bool> {
        if s.len()!=20 || !s.is_ascii() {return None;}
        let b=s.as_bytes();
        if [b[4],b[7],b[10],b[13],b[16],b[19]] != *b"--T::Z" {return None;}
        let mut parts = [0u32;6];
        for (i,p) in [0..4,5..7,8..10,11..13,14..16,17..19].into_iter().enumerate() {
            if !s[p.clone()].bytes().all(|b| b.is_ascii_digit()) {return None;}
            parts[i]=s[p].parse().ok()?;
        }
        let [y,m,d,h,minute,second]=parts;
        let leap = y%4==0 && (y%100!=0 || y%400==0);
        let days = match m { 2=>28+u32::from(leap),4|6|9|11=>30,1..=12=>31,_=>0 };
        Some(y>=1000 && d>=1 && d<=days && h<24 && minute<60 && second<60)
    };
    require(valid()==Some(true),"learning timestamp must be canonical UTC")?;
    Ok(s)
}

#[pyfunction]
fn learning_record<'p>(p:&Obj<'p>) -> PyResult<Obj<'p>> {
    require(fields(p,RECORD)?,"learning record fields differ")?;
    let version = p.get_item("version")?;
    require(version.is_exact_instance_of::<PyInt>() && (version.eq(1)? || version.eq(2)?),"learning record version differs")?;
    let kind=string(&p.get_item("kind")?);
    require(matches!(kind.as_str(),"person_hypothesis"|"expectation"|"personality_delta"),"learning kind differs")?;
    for (key,n) in [("interpretation",1600),("uncertainty_reason",600)] {
        let value=p.get_item(key)?;
        require(!string(&value).trim().is_empty() && value.len()?<=n,"learning text is empty or too large")?;
    }
    require(kind!="personality_delta" || p.get_item("interpretation")?.len()?<=400,
        "personality adjustment must remain compact")?;
    let outcome=string(&p.get_item("outcome")?);
    let resolved=matches!(outcome.as_str(),"confirmed"|"refuted");
    require(resolved || matches!(outcome.as_str(),"open"|"unknown"),"learning outcome differs")?;
    learning_timestamp(&p.get_item("recorded_at")?)?;
    let review=p.get_item("review_at")?;
    if !review.is_none() { learning_timestamp(&review)?; }
    else { require(kind!="expectation" || resolved,"unresolved expectation review time is required")?; }
    let source=p.get_item("previous_source_ref")?;
    let evidence=p.get_item("previous_evidence_ref")?;
    require(source.is_none()==evidence.is_none(),"learning predecessor references must be paired")?;
    if source.is_none() {
        require(!resolved && (kind!="expectation" || outcome=="open"),"learning outcome requires a predecessor")?;
    } else {
        require(!string(&source).trim().is_empty() && source.len()?<=1024 && learning_reference(&evidence),
            "learning predecessor reference differs")?;
    }
    require(hash(&string(&p.get_item("source_text_sha256")?)),"learning source hash differs")?;
    p.call_method0("copy")
}

// A single canonical encoding is both the stored wire payload and the exact
// input to the evidence hash. The enclosing document has a separate identity.
fn record_bytes<'p>(record: &Obj<'p>) -> PyResult<(Bound<'p, PyBytes>, String)> {
    let py = record.py();
    let bytes = py.import("eva.contracts.canonical_json")?
        .call_method1("canonical_json_bytes", (record,))?.cast_into::<PyBytes>()?;
    let hash = py.import("hashlib")?.call_method1("sha256", (&bytes,))?.call_method0("hexdigest")?;
    Ok((bytes, format!("{PREFIX}{hash}")))
}

#[pyfunction]
fn learning_encode<'p>(payload: &Obj<'p>) -> PyResult<(Obj<'p>, String, String)> {
    let record = learning_record(payload)?;
    let (bytes, evidence) = record_bytes(&record)?;
    let text = bytes.call_method0("decode")?.extract::<String>()?;
    Ok((record, format!("{CONTENT}{text}"), evidence))
}

#[pyfunction]
pub(crate) fn learning_parse<'p>(content: &Obj<'p>, evidence: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = content.py();
    let raw = content.extract::<&str>().ok()
        .filter(|text| text.len() <= 16384 && learning_reference(evidence))
        .and_then(|text| text.strip_prefix(CONTENT))
        .ok_or_else(|| PyValueError::new_err("learning source envelope differs"))?;
    let json = py.import("json")?;
    let record = match json.call_method1("loads", (raw,)).and_then(|payload| learning_record(&payload)) {
        Err(err) if err.is_instance_of::<PyTypeError>(py) || err.matches(py, json.getattr("JSONDecodeError")?)? => {
            return Err(PyValueError::new_err("learning source JSON differs"));
        }
        other => other?,
    };
    let (bytes, expected) = record_bytes(&record)?;
    require(raw.as_bytes() == bytes.as_bytes() && evidence.eq(&expected)?,
        "learning source bytes or evidence hash differ")?;
    Ok(record)
}

#[pyfunction]
pub(crate) fn learning_document_id(
    tenant_id: &Obj<'_>, installation_id: &Obj<'_>, principal_id: &Obj<'_>,
    conversation_id: &Obj<'_>, source_ref: &Obj<'_>, evidence_ref: &Obj<'_>,
) -> PyResult<String> {
    let key = PyList::new(tenant_id.py(), [
        tenant_id, installation_id, principal_id, conversation_id, source_ref, evidence_ref,
    ])?;
    Ok(format!("{PREFIX}{}", digest(key.as_any())?))
}

fn validate<'p>(context:&Obj<'p>, source:&Obj<'p>, evidence:&Obj<'p>, maximum:usize) -> PyResult<Obj<'p>> {
    require(fields(context,&["contract","records"])? && context.get_item("contract")?.eq("EvaHumanUnderstandingContext/v1")?,
        "learning context differs")?;
    let records=context.get_item("records")?;
    require(records.is_instance_of::<PyList>() && (1..=maximum).contains(&records.len()?),"learning context differs")?;
    let mut seen=BTreeSet::new();
    let mut child:Option<Obj<'p>>=None;
    let mut selected=None;
    for item in records.try_iter()? {
        let item=item?;
        require(fields(&item,&["source_ref","evidence_ref","record"])?,"learning context reference differs")?;
        let r=learning_record(&item.get_item("record")?)?;
        let src=item.get_item("source_ref")?;
        let ev=item.get_item("evidence_ref")?;
        let (_, expected) = record_bytes(&r)?;
        require(!string(&src).trim().is_empty() && src.len()?<=1024 && ev.eq(&expected)?
            && seen.insert((string(&src),expected)),"learning context chain differs")?;
        if let Some(next)=child {
            require(src.eq(next.get_item("previous_source_ref")?)? && ev.eq(next.get_item("previous_evidence_ref")?)?
                && r.get_item("kind")?.eq(next.get_item("kind")?)? && r.get_item("recorded_at")?.lt(next.get_item("recorded_at")?)?,
                "learning context chain differs")?;
        }
        if src.eq(source)? && ev.eq(evidence)? { selected=Some(r.clone()); }
        child=Some(r);
    }
    let err=|| PyValueError::new_err("learning context dependency is absent");
    if !child.ok_or_else(err)?.get_item("previous_source_ref")?.is_none() {return Err(err());}
    selected.ok_or_else(err)
}

#[pyfunction]
pub(crate) fn learning_context<'p>(ctx:&Obj<'p>, source:&Obj<'p>, evidence:&Obj<'p>, maximum:usize) -> PyResult<Obj<'p>> {
    validate(ctx,source,evidence,maximum)?;
    Ok(ctx.clone())
}

#[pyfunction]
pub(crate) fn current_learning_chain<'p>(reference:&Obj<'p>, source:&Obj<'p>, maximum:usize) -> PyResult<Obj<'p>> {
    require(!source.is_none(),"learning source missing")?;
    let context=get(source,"learning_context")?;
    let id=reference.get_item(1)?;
    let selected=validate(&context,&id,&reference.get_item(2)?,maximum)?;
    require(selected.get_item("recorded_at")?.eq(source.get_item("occurred_at")?)?,"learning source time differs")?;
    require(!get(source,"raw_state")?.eq("compacted")?
        || selected.get_item("source_text_sha256")?.eq(source.get_item("content_sha256")?)?,
        "learning compacted source hash differs")?;
    let head=context.get_item("records")?.get_item(0)?;
    require(!head.get_item("source_ref")?.eq(id)? || !preference::unavailable_preference(&get(source,"text")?,&selected)?,
        "local adjustment cannot become a persistent preference")?;
    Ok(context)
}

#[pyfunction]
pub(crate) fn learning_entry<'p>(fact:&Obj<'p>, head:&Obj<'p>, now:&Obj<'p>) -> PyResult<Obj<'p>> {
    let py=fact.py();
    let r=head.get_item("record")?;
    let out=dict(py);
    out.set_item("fact_id",fact.getattr("fact_id")?)?;
    for k in ["kind","recorded_at","outcome","uncertainty_reason","review_at"] {out.set_item(k,r.get_item(k)?)?;}
    out.set_item("text",r.get_item("interpretation")?)?;
    out.set_item("epistemic_status","model_inference_unconfirmed")?;
    let src=dict(py);
    src.set_item("principal_id",fact.getattr("subject")?)?;
    for k in ["source_ref","evidence_ref"] {src.set_item(k,head.get_item(k)?)?;}
    src.set_item("source_text_sha256",r.get_item("source_text_sha256")?)?;
    out.set_item("source_refs",vec![src])?;
    if r.get_item("previous_source_ref")?.is_none() {out.set_item("supersedes",py.None())?;}
    else {
        let prior=dict(py);
        for k in ["source_ref","evidence_ref"] {prior.set_item(k,r.get_item(format!("previous_{k}"))?)?;}
        out.set_item("supersedes",prior)?;
    }
    let review=r.get_item("review_at")?;
    out.set_item("review_due",!review.is_none() && matches!(string(&r.get_item("outcome")?).as_str(),"open"|"unknown") && review.le(now)?)?;
    Ok(out.into_any())
}

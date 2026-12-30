//! Validate every revision and predecessor before projecting a single head.
use super::*;

const PREFIX:&str = "human-understanding:";
const RECORD:&[&str] = &["kind","interpretation","uncertainty_reason","review_at","outcome",
    "previous_source_ref","previous_evidence_ref","version","source_text_sha256","recorded_at"];

pub(super) fn register(m:&Bound<'_,PyModule>) -> PyResult<()> {
    expose!(m, learning_document, learning_parse, learning_feedback, learning_reference, learning_timestamp, learning_record,
        learning_context, learning_entry, current_learning_chain);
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
fn learning_feedback<'p>(value:&Obj<'p>, source:&Obj<'p>) -> PyResult<Obj<'p>> {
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

#[pyfunction]
fn learning_reference(value:&Obj<'_>) -> bool { string(value).strip_prefix(PREFIX).is_some_and(hash) }

#[pyfunction]
fn learning_timestamp(value:&Obj<'_>) -> PyResult<String> {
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
        let expected=format!("{PREFIX}{}",digest(&r)?);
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
fn learning_context<'p>(ctx:&Obj<'p>, source:&Obj<'p>, evidence:&Obj<'p>, maximum:usize) -> PyResult<Obj<'p>> {
    validate(ctx,source,evidence,maximum)?;
    Ok(ctx.clone())
}

#[pyfunction]
fn current_learning_chain<'p>(reference:&Obj<'p>, source:&Obj<'p>, maximum:usize) -> PyResult<Obj<'p>> {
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
fn learning_entry<'p>(fact:&Obj<'p>, head:&Obj<'p>, now:&Obj<'p>) -> PyResult<Obj<'p>> {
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

// The same canonical bytes are used for both newly constructed records and
// verification of existing journal entries, including version-one replays.
fn learning_bytes(record: &Obj<'_>) -> PyResult<(String, String)> {
    let py = record.py();
    let encoded = py.import("eva.contracts.canonical_json")?.call_method1("canonical_json_bytes", (record,))?;
    let evidence = py.import("hashlib")?.call_method1("sha256", (&encoded,))?.call_method0("hexdigest")?;
    Ok((encoded.call_method0("decode")?.extract()?, format!("{PREFIX}{evidence}")))
}

#[pyfunction]
fn learning_parse<'p>(content: &Obj<'p>, evidence: &Obj<'p>, prefix: &str) -> PyResult<Obj<'p>> {
    let raw = content.extract::<&str>().ok().filter(|s| s.len() <= 16384 && learning_reference(evidence))
        .and_then(|s| s.strip_prefix(prefix))
        .ok_or_else(|| PyValueError::new_err("learning source envelope differs"))?;
    let value = content.py().import("json")?.call_method1("loads", (raw,))
        .map_err(|_| PyValueError::new_err("learning source JSON differs"))?;
    let record = learning_record(&value)?;
    let (encoded, expected) = learning_bytes(&record)?;
    require(raw == encoded && evidence.eq(expected)?, "learning source bytes or evidence hash differ")?;
    Ok(record)
}

#[pyfunction]
fn learning_document<'p>(
    turn: &Obj<'p>, args: &Obj<'p>, version: &Obj<'p>, prefix: &str,
) -> PyResult<(Obj<'p>, String, String)> {
    let audience = turn.getattr("audience")?;
    require(audience.getattr("kind")?.eq("private_person")?
        && audience.getattr("principal_id")?.eq(turn.getattr("principal_id")?)?
        && turn.getattr("observation_binding")?.is_none() && fields(args, &RECORD[..7])?,
        "learning arguments or private source scope differ")?;
    let text = turn.getattr("text")?;
    if version.eq(2)? && preference::local_preference(&text, &args.get_item("kind")?)? {
        return Err(PyValueError::new_err("one-off adjustment is outside lasting person context"));
    }
    let payload = args.cast::<PyDict>()?.copy()?;
    payload.set_item("version", version)?;
    payload.set_item("recorded_at", turn.getattr("occurred_at")?)?;
    let sha = turn.py().import("hashlib")?.call_method1("sha256", (text.call_method0("encode")?,))?;
    payload.set_item("source_text_sha256", sha.call_method0("hexdigest")?)?;
    let record = learning_record(payload.as_any())?;
    let (encoded, evidence) = learning_bytes(&record)?;
    Ok((record, format!("{prefix}{encoded}"), evidence))
}

//! Learning over request groups. Nothing here executes or persists a rule.
use super::*;

pub(super) fn register(m:&Bound<'_,PyModule>) -> PyResult<()> {
    expose!(m, previous_exchange, screen_subject, outcome_valid, outcome_predict, outcome_evolve, outcome_validate);
    Ok(())
}

#[pyfunction]
pub(super) fn previous_exchange<'p>(turn:&Obj<'p>, recent:&Obj<'p>) -> PyResult<Option<(Obj<'p>,Obj<'p>)>> {
    local_pair(turn,recent,false)
}

// A boundary may interrupt the conversation, but cannot undo an admitted
// speaker's earlier question. This is a topic hint only, never a proposal,
// consent, a verified result or a positive signal for outcome learning.
#[pyfunction]
pub(crate) fn screen_subject(turn:&Obj<'_>, recent:&Obj<'_>) -> PyResult<Option<(String,String,String)>> {
    let py = turn.py();
    let channel = attr(turn,"conversation_id")?;
    if !(channel.starts_with("dashboard:") || channel == format!("voice:room:{}",attr(turn,"principal_id")?))
        || !py.import("eva.application.voice_context")?.call_method0("current_voice_context")?.is_none()
        || py.import("eva.application.background_execution")?.call_method0("has_background_execution")?.is_truthy()?
    { return Ok(None); }
    let Some((q,answer)) = local_pair(turn,recent,true)? else {return Ok(None)};
    let question = py.import("eva.application.direct_contact")?
        .call_method1("screen_question",(turn.getattr("text")?,q.getattr("text")?))?;
    if question.is_none() {return Ok(None);}
    Ok(Some((question.extract()?,attr(&answer,"text")?,attr(&answer,"source_turn_sha256")?)))
}

fn local_pair<'p>(turn:&Obj<'p>, recent:&Obj<'p>, topic_only:bool) -> PyResult<Option<(Obj<'p>,Obj<'p>)>> {
    let py = turn.py();
    let n = recent.len()?;
    if n < 2 || !private(turn)? || (!topic_only && py.import("eva.application.direct_contact")?
        .call_method1("after_unbound_turn",(turn.getattr("text")?,))?.is_truthy()?) { return Ok(None); }
    for key in ["observation_binding","reply_context","reply_context_sha256","media_context","media_context_sha256"] {
        if !turn.getattr(key)?.is_none() { return Ok(None); }
    }
    let id = attr(turn,"conversation_id")?;
    let pid = attr(turn,"principal_id")?;
    if ["household:","telegram:-","initiative-task:"].iter().any(|k| id.starts_with(k))
        || (pid.starts_with("telegram:") && pid != id) { return Ok(None); }
    let answer = recent.get_item(n-1)?;
    let hash = answer.getattr("source_turn_sha256")?;
    let playback = answer.getattr("playback_status")?;
    if !answer.getattr("role")?.eq("Eva")? || !hash.is_truthy()? || !(playback.is_none() || playback.eq("completed")?) { return Ok(None); }
    for i in (0..n-1).rev() {
        let q = recent.get_item(i)?;
        let source = q.getattr("source_turn_sha256")?;
        let role = attr(&q,"role")?;
        if source.is_none() && matches!(role.as_str(),"Gezinscontext"|"Eerder privégesprek"|"Eva via privé-Telegram"|"Eva via persoonlijke herinnering") { continue; }
        if role != "Gebruiker" || !q.getattr("playback_status")?.is_none() || !source.eq(&hash)?
            || q.getattr("occurred_at")?.gt(answer.getattr("occurred_at")?)? { return Ok(None); }
        let current = dict(py);
        current.set_item("conversation_id",&id)?;
        current.set_item("message_id",turn.getattr("message_id")?)?;
        let age = time(py,&attr(turn,"occurred_at")?)? - time(py,&attr(&answer,"occurred_at")?)?;
        return Ok(((0.0..=900.).contains(&age) && !hash.eq(digest(current.as_any())?)?).then_some((q,answer)));
    }
    Ok(None)
}

#[derive(Clone)]
struct Case {
    kind:String, negative:bool, fields:Vec<String>, calls:i64, limit:i64, group:Option<i64>,
}
impl Case {
    fn read(o:&Obj<'_>) -> PyResult<Self> {
        Ok(Self{kind:attr(o,"kind")?,negative:o.getattr("negative")?.extract()?,
            fields:o.getattr("fields")?.extract()?,calls:o.getattr("calls")?.extract()?,
            limit:o.getattr("limit")?.extract()?,group:o.getattr("group")?.extract()?})
    }
    fn key(&self, i:usize) -> i64 { self.group.unwrap_or(-1-i as i64) }
}

#[derive(Clone,PartialEq)]
struct Policy { fields:Vec<String>, pressure:Vec<[i64;2]> }
impl Policy {
    fn valid(&self, keys:&[String]) -> bool {
        self.fields.len() <= keys.len() && self.fields.iter().all(|f| keys.contains(f))
          && self.pressure.len() <= 16 && self.pressure.iter().all(|&[l,t]| 4 <= t && t < l && l <= 4096)
    }
    fn read(p:&Obj<'_>) -> PyResult<Self> {
        let error = || PyValueError::new_err("invalid reference");
        if !p.is_instance_of::<PyDict>() || p.len()? != 2 || !p.contains("fields")? || !p.contains("pressure")? { return Err(error()); }
        let fields = p.get_item("fields")?;
        let pressure = p.get_item("pressure")?;
        if !fields.is_instance_of::<PyList>() || !pressure.is_instance_of::<PyList>() || pressure.len()? > 16 { return Err(error()); }
        for r in pressure.try_iter()? {
            let r = r?;
            if !r.is_instance_of::<PyList>() || r.len()? != 2 || !r.get_item(0)?.is_exact_instance_of::<PyInt>()
                || !r.get_item(1)?.is_exact_instance_of::<PyInt>() { return Err(error()); }
        }
        Ok(Self{fields:fields.extract().map_err(|_| error())?,pressure:pressure.extract().map_err(|_| error())?})
    }
    fn object<'p>(&self, py:Python<'p>) -> PyResult<Obj<'p>> {
        let out = dict(py);
        out.set_item("fields",&self.fields)?;
        out.set_item("pressure",self.pressure.iter().map(|r| r.to_vec()).collect::<Vec<_>>())?;
        Ok(out.into_any())
    }
    fn predict(&self,c:&Case) -> bool {
        if c.kind == "work" { self.pressure.iter().any(|&[l,t]| c.limit == l && c.calls >= t) }
        else { c.fields.iter().any(|f| self.fields.contains(f)) }
    }
    fn correct(&self,cases:&[Case]) -> BTreeSet<usize> {
        cases.iter().enumerate().filter_map(|(i,c)| (self.predict(c)==c.negative).then_some(i)).collect()
    }
    fn supported(&self, cases:&[Case]) -> Self {
        let mut p = self.clone();
        p.fields.retain(|f| repeated(cases.iter().filter(|c| c.negative && c.fields.contains(f))));
        p.pressure.retain(|&[l,t]| {
            let rows = cases.iter().filter(|c| c.kind=="work" && c.limit==l);
            repeated(rows.clone().filter(|c| !c.negative)) && rows.clone().all(|c| c.negative || c.calls<t)
                && repeated(rows.filter(|c| c.negative && c.calls>=t))
        });
        p
    }
    fn add(&self,rule:&Rule) -> Self {
        let mut next = self.clone();
        match rule {
            Rule::Field(k) => {next.fields.push(k.clone());next.fields.sort();}
            Rule::Pressure(r) => {next.pressure.retain(|old| old[0]!=r[0]);next.pressure.push(*r);}
        }
        next
    }
}

enum Rule { Field(String), Pressure([i64;2]) }

fn repeated<'a>(rows:impl Iterator<Item=&'a Case>) -> bool {
    let mut keys = rows.enumerate().map(|(i,c)| c.key(i));
    keys.next().is_some_and(|first| keys.any(|v| v!=first))
}

fn improve(cases:&[Case], reference:&Policy, keys:&[String]) -> (Policy,usize,usize) {
    let mut best = reference.supported(cases);
    let mut covered = best.correct(cases);
    let before = covered.len();
    let mut propose = |rule:Rule| {
        let candidate = best.add(&rule);
        if !candidate.valid(keys) { return; }
        let passed = candidate.correct(cases);
        if passed.is_superset(&covered) && passed.len()>covered.len() { best=candidate; covered=passed; }
    };
    for key in keys {
        if repeated(cases.iter().filter(|c| c.negative && c.fields.contains(key))) { propose(Rule::Field(key.clone())); }
    }
    for l in cases.iter().filter(|c| c.kind=="work").map(|c| c.limit).collect::<BTreeSet<_>>() {
        let rows = cases.iter().filter(|c| c.kind=="work" && c.limit==l);
        let successes = rows.clone().filter(|c| !c.negative);
        if !repeated(successes.clone()) { continue; }
        let t = successes.map(|c| c.calls).max().unwrap_or_default().saturating_add(1).max(4);
        if repeated(rows.filter(|c| c.negative && c.calls>=t)) { propose(Rule::Pressure([l,t])); }
    }
    (best,before,covered.len())
}

#[pyfunction]
fn outcome_valid(policy:&Obj<'_>, keys:Vec<String>) -> bool {
    Policy::read(policy).is_ok_and(|p| p.valid(&keys))
}

#[pyfunction]
fn outcome_predict(case:&Obj<'_>, policy:&Obj<'_>) -> PyResult<bool> {
    Ok(Policy::read(policy)?.predict(&Case::read(case)?))
}

fn inputs(cases:&Obj<'_>, reference:&Obj<'_>, keys:&[String]) -> PyResult<(Vec<Case>,Policy)> {
    let p = Policy::read(reference)?;
    if !p.valid(keys) { return Err(PyValueError::new_err("invalid reference")); }
    Ok((cases.try_iter()?.map(|c| Case::read(&c?)).collect::<PyResult<_>>()?,p))
}

#[pyfunction]
fn outcome_evolve<'p>(cases:&Obj<'p>, reference:&Obj<'p>, keys:Vec<String>) -> PyResult<(Obj<'p>,usize,usize)> {
    let (rows,p) = inputs(cases,reference,&keys)?;
    let (best,before,after) = improve(&rows,&p,&keys);
    Ok((best.object(cases.py())?,before,after))
}

#[pyfunction]
fn outcome_validate<'p>(cases:&Obj<'p>, reference:&Obj<'p>, keys:Vec<String>) -> PyResult<(Obj<'p>,usize,usize,usize,usize,usize)> {
    let (rows,p) = inputs(cases,reference,&keys)?;
    let retained = p.supported(&rows);
    // Keep retries of a single request together. Within each family reserve the newest quarter.
    let mut buckets = BTreeMap::new();
    for (i,c) in rows.iter().enumerate() {
        let groups = buckets.entry((&c.kind,c.limit)).or_insert_with(BTreeMap::new);
        let rank = groups.len();
        groups.entry(c.key(i)).or_insert(rank);
    }
    let (holdout,training):(Vec<_>,Vec<_>) = rows.iter().enumerate().partition::<Vec<_>,_>(|(i,c)| {
        let groups = &buckets[&(&c.kind,c.limit)];
        groups[&c.key(*i)] < groups.len().div_ceil(4).max(2)
    });
    let unpack = |v:Vec<(usize,&Case)>| v.into_iter().map(|(_,c)| c.clone()).collect::<Vec<_>>();
    let (holdout,training) = (unpack(holdout),unpack(training));
    let (proposal,_,_) = improve(&training,&retained,&keys);
    let fields = proposal.fields.iter().filter(|k| !retained.fields.contains(k)).cloned().map(Rule::Field);
    let pressure = proposal.pressure.iter().filter(|r| !retained.pressure.contains(r)).copied().map(Rule::Pressure);
    let (mut selected,mut candidate) = (retained.clone(),retained.clone());
    for rule in fields.chain(pressure) {
        candidate = candidate.add(&rule);
        let trial = selected.add(&rule);
        if !trial.valid(&keys) { continue; }
        let (before,after) = (selected.correct(&holdout),trial.correct(&holdout));
        if after.is_superset(&before) && repeated(after.difference(&before).map(|&i| &holdout[i])) {
            let (before,after) = (selected.correct(&training),trial.correct(&training));
            if after.is_superset(&before) && after.len()>before.len() { selected = trial; }
        }
    }
    let assessed = if selected==retained {&candidate} else {&selected};
    Ok((selected.object(cases.py())?,retained.correct(&rows).len(),selected.correct(&rows).len(),
        holdout.len(),retained.correct(&holdout).len(),assessed.correct(&holdout).len()))
}

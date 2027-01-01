//! Only explicit repeated feedback about the same goal can suggest a preference.
use super::*;
const API: &str = "eva.application.preference_feedback";
const TIME: &str = r"\b(?:nu|vandaag|vanavond|vannacht|vanmiddag|vanochtend|morgen|voor even|voor nu|tijdelijk|eenmalig|alleen deze|(?:alleen|voor) dit|uitsluitend (?:dit|deze)|(?:voor|alleen) (?:een|één) keer|dit keer|deze keer|ditmaal|voor deze|deze (?:ochtend|middag|avond|nacht|week)|tot (?:de|het|morgen))\b";
const WITHDRAW: &str = r"\b(?:vergeet (?:die|dat|deze|dit|mijn|de|het)|trek .{0,55}in|(?:(?:ik wil|maak|toch|liever|gebruik|doe)(?: .{0,55})? niet meer)|(?:voorkeur|afspraak|regel) (?:mag weg|kan weg|mag vervallen)|(?:voorkeur|afspraak|regel) (?:vervalt|intrekken|schrappen|geldt niet meer)|(?:hoeft|hoeven|wil ik|wil je|gebruik|doe|geldt) .{0,55}niet meer|(?:hoeft|hoeven|geldt) niet meer|laat (?:die|deze|mijn) (?:voorkeur|afspraak) (?:maar )?vallen)\b";
const ADJUST: &str = r"(?:(?:dat|dit|het) is (?:me|mij) (?:toch )?te (?P<excess>[a-z]{3,24})|(?:(?:nu|vandaag|vanavond|deze keer|dit keer) )?(?:(?:toch )?liever |(?:het|dat|dit) mag (?:wel )?)(?:(?:wat|iets|een beetje) )?(?P<direction>korter|langer|rustiger|sneller|langzamer|zachter|harder|warmer|kouder|koeler|donkerder|lichter|feller|minder|meer|lager|hoger|duidelijker|uitgebreider|anders))(?: graag)?";
const ACCEPT: &str = r"(?:ja )?(?:zo (?:is het|is dat|klopt het|klopt dat|bedoel ik het|bedoelde ik het)(?: (?:wel |veel )?(?:goed|beter|prima|perfect|precies))?|dat is (?:precies wat ik bedoel(?:de)?|(?:veel )?beter|zo goed)|precies zo|zo ja|helemaal goed|nu klopt het)(?: bedankt| dank je)?";
const REJECT: &str = r"^(?:nee|nog steeds|toch niet|dat klopt niet|niet zo|dat is niet|zo niet)\b";
const REQUEST: &str = r"^(?:(?:hé |hey )?eva[ ,]+)?(?:(?:kun|kan|wil|zou) (?:je|jij) )?(?:graag )?";
const POLITE_END: &str = r" (?:alsjeblieft|aub|graag)$";
const NOW_REQUEST: &str = r"^(?:nu |ik (?:wil|zou|heb) nu |(?:kun|kan|wil|zou) je (?:me |mij )?nu |(?:geef|zet|speel|maak|toon|lees|kies|draai|schakel|doe) .{0,32}\bnu\b)|\b(?:alleen nu|nu even|nu liever|nu graag|nu alleen|nu voor even|nu zin in)\b";

pub(super) fn register(m:&Bound<'_,PyModule>) -> PyResult<()> {
    expose!(m, reuse_allowed, adjustment, withdrawn, local_only, feedback_history, eligible_query,
        possible_reuse, preference_hint, current_cue, local_preference, unavailable_preference, without_local_adjustments);
    Ok(())
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn reuse_allowed(private:bool, same_person:bool, same_goal:bool, sources_current:bool,
    temporary:bool, withdrawn:bool, rejected:bool, accepted_count:i64) -> bool {
    private && same_person && same_goal && sources_current && !temporary && !withdrawn && !rejected && accepted_count >= 2
}

fn folded(py:Python<'_>, s:&str) -> PyResult<String> {
    PyString::new(py,s).call_method0("casefold")?.extract()
}
fn words(py:Python<'_>, s:&str) -> PyResult<String> {
    let lower = folded(py,s)?;
    Ok(lower.split(|c:char| c != '_' && !c.is_alphanumeric()).filter(|w| !w.is_empty()).collect::<Vec<_>>().join(" "))
}
fn goal(py:Python<'_>, s:&str) -> PyResult<String> {
    if s.is_empty() || s.chars().nth(320).is_some() { return Ok(String::new()); }
    let s = folded(py,s)?.split_whitespace().collect::<Vec<_>>().join(" ");
    let re = py.import("re")?;
    let request = re.call_method1("sub",(REQUEST,"",s.trim_end_matches(['?','.','!'])))?;
    Ok(re.call_method1("sub",(POLITE_END,"",request))?.extract::<String>()?.trim().to_owned())
}
fn test(py:Python<'_>, pattern:&str, s:&str) -> PyResult<bool> {
    py.import("re")?.call_method1("search",(pattern,s))?.is_truthy()
}

#[derive(PartialEq)]
struct Change { assumption:String, direction:String, temporary:bool }

fn change(py:Python<'_>, s:&str) -> PyResult<Option<Change>> {
    if s.is_empty() || s.chars().nth(128).is_some() || s.contains('?') { return Ok(None); }
    let raw = words(py,s)?;
    let w = raw.strip_prefix("nee ").unwrap_or(&raw);
    let m = py.import("re")?.call_method1("fullmatch",(ADJUST,w))?;
    if m.is_none() { return Ok(None); }
    let (assumption,direction) = match m.get_item("excess")?.extract::<Option<String>>()? {
        Some(x) => (format!("te {x}"),format!("vermijd te {x}")),
        None => ("vorige keuze paste mogelijk niet".into(),m.get_item("direction")?.extract()?),
    };
    Ok(Some(Change{assumption,direction,temporary:test(py,TIME,w)?}))
}

impl Change {
    fn object<'p>(&self, py:Python<'p>) -> PyResult<Obj<'p>> {
        py.import(API)?.call_method1("Adjustment",(&self.assumption,&self.direction,self.temporary))
    }
}

#[pyfunction]
fn adjustment<'p>(py:Python<'p>, text:Option<&str>) -> PyResult<Option<Obj<'p>>> {
    change(py,text.unwrap_or_default())?.map(|c| c.object(py)).transpose()
}

#[pyfunction]
fn withdrawn(py:Python<'_>, text:&str) -> PyResult<bool> {
    let s = words(py,trim(text,512))?;
    Ok(!(s.starts_with("vergeet ") && s.ends_with(" niet")) && test(py,WITHDRAW,&s)?)
}

#[pyfunction]
fn local_only(py:Python<'_>, text:&str) -> PyResult<bool> {
    if change(py,text)?.is_some() { return Ok(true); }
    let s = words(py,text)?;
    for m in py.import("re")?.call_method1("finditer",(TIME,&s))?.try_iter()? {
        if !m?.get_item(0)?.eq("nu")? { return Ok(true); }
    }
    Ok(test(py,NOW_REQUEST,&s)? && !test(py,r"\b(?:vanaf nu|voortaan|in het vervolg|standaard|altijd)\b",&s)?)
}

fn linked(before:&Obj<'_>, after:&Obj<'_>) -> PyResult<bool> {
    if !before.getattr("channel")?.eq(after.getattr("channel")?)?
        || !before.getattr("principal_id")?.eq(after.getattr("principal_id")?)?
        || before.getattr("message_id")?.eq(after.getattr("message_id")?)?
        || !before.getattr("text")?.is_truthy()? || !before.getattr("reply")?.is_truthy()?
        || !after.getattr("text")?.is_truthy()? || before.getattr("replied_at")?.is_none() {
        return Ok(false);
    }
    let reply = at(before,"replied_at")?;
    let gap = at(after,"at")? - reply;
    Ok(at(before,"at")? <= reply && gap > 0. && gap <= 900.)
}

struct Feedback { goal:String, change:Change, outcome:&'static str, evidence:Vec<String> }

fn history(py:Python<'_>, rows:&[Obj<'_>]) -> PyResult<Vec<Feedback>> {
    let mut result = Vec::new();
    for (i,pair) in rows.windows(2).enumerate() {
        let (prior,current) = (&pair[0],&pair[1]);
        if !current.getattr("text")?.is_truthy()? { continue; }
        let Some(change) = change(py,&attr(current,"text")?)? else { continue; };
        if !linked(prior,current)? { continue; }
        let text = attr(prior,"text")?;
        let goal = goal(py,&text)?;
        if goal.is_empty() || local_only(py,&text)? { continue; }
        let mut outcome = "unknown";
        let mut evidence = vec![attr(prior,"message_id")?,attr(current,"message_id")?];
        if let Some(next) = rows.get(i+2) {
            if linked(current,next)? && !attr(next,"text")?.contains('?') {
                let w = words(py,&attr(next,"text")?)?;
                if test(py,REJECT,&w)? || withdrawn(py,&w)? { outcome = "rejected"; }
                else if !attr(current,"reply")?.contains('?') &&
                    py.import("re")?.call_method1("fullmatch",(ACCEPT,&w))?.is_truthy()? { outcome = "accepted"; }
                if outcome != "unknown" { evidence.push(attr(next,"message_id")?); }
            }
        }
        result.push(Feedback{goal,change,outcome,evidence});
    }
    Ok(result)
}

#[pyfunction]
fn feedback_history<'p>(py:Python<'p>, rows:Vec<Obj<'p>>) -> PyResult<Bound<'p,PyTuple>> {
    let api = py.import(API)?;
    let mut results = Vec::new();
    for f in history(py,&rows)? {
        let goal = PyTuple::new(py,f.goal.split_whitespace().collect::<Vec<_>>())?;
        results.push(api.call_method1("Feedback",(goal,f.change.object(py)?,f.outcome,PyTuple::new(py,f.evidence)?))?);
    }
    PyTuple::new(py,results)
}

#[pyfunction]
fn eligible_query(q:&Obj<'_>) -> PyResult<bool> {
    let Some(purpose) = q.getattr_opt("query_purpose")? else { return Ok(false); };
    if !purpose.eq("conversation_reply")? || !private(q)? { return Ok(false); }
    let pid = q.getattr("principal_id")?;
    let scope = dict(q.py());
    scope.set_item("kind","person")?;
    scope.set_item("principal_id",&pid)?;
    if !q.getattr("subject_ids")?.eq((&pid,))? || !q.getattr("scope")?.eq(scope)?
        || !q.getattr("conversation_id")?.is_truthy()? { return Ok(false); }
    let id = attr(q,"conversation_id")?;
    Ok(!["household:","telegram:-","initiative-task:"].iter().any(|k| id.starts_with(k)))
}

fn utterance(s:&str) -> &str { s.split("\nSemantische zoekconcepten:").next().unwrap_or_default() }

#[pyfunction]
fn possible_reuse(texts:&Obj<'_>, query_text:Option<&str>) -> PyResult<bool> {
    let py = texts.py();
    let target = query_text.filter(|s| !s.is_empty()).map(|s| goal(py,utterance(s))).transpose()?;
    if target.as_deref() == Some("") { return Ok(false); }
    let (mut previous,mut count) = (false,0);
    for text in texts.try_iter()? {
        let text = text?;
        let s = text.extract::<String>().ok();
        if previous && change(py,s.as_deref().unwrap_or_default())?.is_some_and(|c| !c.temporary) {
            count += 1;
            if count == 2 { return Ok(true); }
        }
        previous = match &target { None => true, Some(t) => goal(py,s.as_deref().unwrap_or_default())? == *t };
    }
    Ok(false)
}

#[pyfunction]
pub(crate) fn preference_hint(q:&Obj<'_>, rows:Vec<Obj<'_>>, principals:&Obj<'_>) -> PyResult<Option<String>> {
    if !eligible_query(q)? { return Ok(None); }
    let py = q.py();
    let raw = attr(q,"query_text")?;
    let text = utterance(&raw);
    if withdrawn(py,text)? {
        return Ok(Some("De gebruiker kan een eerdere keuze intrekken. Laat die keuze los binnen het genoemde doel. Controleer de precieze verwijzing. Meld wissen alleen na een bevestigd resultaat.".into()));
    }
    let target = goal(py,text)?;
    if target.is_empty() || local_only(py,text)? { return Ok(None); }
    let now = time(py,&attr(q,"requested_valid_at")?)?;
    // A missing source may itself have been a withdrawal.
    let mut start = 0;
    for (i,r) in rows.iter().enumerate() {
        let age = now - at(r,"at")?;
        if !principals.contains(r.getattr("principal_id")?)? || !r.getattr("text")?.is_truthy()? || age <= 0. || age > 14.*86400. {
            start = i+1;
            continue;
        }
        let text = attr(r,"text")?;
        if withdrawn(py,&text)? || (i > start && test(py,REJECT,&words(py,&text)?)?
            && linked(&rows[i-1],r)? && goal(py,&attr(&rows[i-1],"text")?)? == target && change(py,&text)?.is_none()) {
            start = i+1;
        }
    }
    let feedback = history(py,&rows[start..])?;
    let mut matches = feedback.iter().rev().filter(|f| f.goal == target && !f.change.temporary);
    let Some(latest) = matches.next() else { return Ok(None); };
    let mut used = BTreeSet::new();
    let mut count = 0;
    for f in std::iter::once(latest).chain(matches) {
        if f.change != latest.change || f.outcome != "accepted" { break; }
        if f.evidence.iter().all(|id| !used.contains(id)) {
            used.extend(f.evidence.iter().cloned());
            count += 1;
        }
    }
    if !reuse_allowed(true,true,true,true,false,false,latest.outcome=="rejected",count) { return Ok(None); }
    Ok(Some(format!("Voor ditzelfde doel gaf deze persoon {count} keer aan dat de aanpassing ‘{}’ beter paste. Houd daar voorlopig rekening mee als het nu past. De huidige vraag gaat voor. Dit is geen toestemming, opdracht of bewijs van uitvoering.",latest.change.direction)))
}

#[pyfunction]
fn current_cue<'p>(turn:&Obj<'p>, recent:&Obj<'p>) -> PyResult<Bound<'p,PyTuple>> {
    let py = turn.py();
    let text = py.import("eva.application.direct_contact")?.call_method1("current_utterance",(turn.getattr("text")?,))?.extract::<String>()?;
    let cue = if let Some(c) = change(py,&text)? {
        if outcome::previous_exchange(turn,recent)?.is_none() { return Ok(PyTuple::empty(py)); }
        let duration = if c.temporary {"Alleen voor het genoemde moment."} else {"Voorlopig alleen voor deze keuze."};
        format!("Mogelijke correctie van jouw vorige antwoord of keuze ({}). {duration} Pas alleen het bedoelde onderdeel aan. Het resultaat is nog niet bevestigd. Maak er geen vaste voorkeur van. Controleer bij een handeling de huidige toestand en bevoegdheid. Herhaal geen uitgevoerd of onzeker effect.",c.assumption)
    } else {
        let signal = py.import("eva.application.outcome_learning")?.call_method1("revisit",(turn,recent))?.extract::<Option<String>>()?;
        if !matches!(signal.as_deref(),Some("dispute"|"misunderstanding"|"rephrase")) {return Ok(PyTuple::empty(py));}
        "Controleer wat de ander in jouw laatste antwoord betwist of verduidelijkt. Laat een betwiste aanname los. Een oud bericht of je eigen eerdere antwoord bewijst de huidige situatie niet. Controleer die alleen bij een actuele bron als dat nodig is. Een correctie geeft geen toestemming. Herhaal geen uitgevoerde of onzekere handeling.".to_owned()
    };
    PyTuple::new(py,[cue])
}

fn preference(kind:&Obj<'_>) -> PyResult<bool> { Ok(kind.eq("personality_delta")? || kind.eq("person_hypothesis")?) }

#[pyfunction]
pub(super) fn local_preference(text:&Obj<'_>, kind:&Obj<'_>) -> PyResult<bool> {
    Ok(preference(kind)? && is_str(text) && local_only(text.py(),&text.extract::<String>()?)?)
}

#[pyfunction]
pub(super) fn unavailable_preference(text:&Obj<'_>, record:&Obj<'_>) -> PyResult<bool> {
    let kind = record.get_item("kind")?;
    Ok(local_preference(text,&kind)? || (text.is_none() && preference(&kind)? && record.get_item("version")?.eq(1)?))
}

#[pyfunction]
pub(crate) fn without_local_adjustments<'p>(sources:&Obj<'p>) -> PyResult<Obj<'p>> {
    let py = sources.py();
    let blocked = PySet::empty(py)?;
    let mut entries = Vec::new();
    for item in sources.try_iter()? {
        let item = item?;
        let key = (|| -> PyResult<_> {
            let context = get(&item,"learning_context")?;
            if !context.is_instance_of::<PyDict>() || !get(&context,"records")?.is_truthy()? { return Ok(None); }
            let head = context.get_item("records")?.get_item(0)?;
            let id = (item.get_item("principal_id")?,head.get_item("source_ref")?,head.get_item("evidence_ref")?);
            if item.get_item("source_ref")?.eq(&id.1)? && unavailable_preference(&get(&item,"text")?,&head.get_item("record")?)? {
                blocked.add(&id)?;
            }
            Ok(Some(id))
        })();
        let key = match key {
            Err(e) if e.is_instance_of::<PyKeyError>(py) || e.is_instance_of::<PyIndexError>(py) || e.is_instance_of::<PyTypeError>(py) => None,
            result => result?,
        };
        entries.push((item,key));
    }
    if blocked.is_empty() { return Ok(sources.clone()); }
    let mut keep = Vec::new();
    for (item,key) in entries {
        if let Some(id) = key { if blocked.contains(id)? { continue; } }
        keep.push(item);
    }
    Ok(PyTuple::new(py,keep)?.into_any())
}

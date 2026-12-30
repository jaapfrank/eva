//! Deferred schemas for a private *follow-up* only. The caller has already
//! built the ordinary prompt and grants. Nothing here changes the instructions,
//! authorized names, history, receipts, or the definitions of retained tools.
use super::*;
use regex::Regex;
use std::sync::LazyLock;

fn words(item:&Obj<'_>, key:&str)->PyResult<String>{
    item.getattr(key)?.extract()
}

fn style_exchange(request:&str, answer:&str)->bool{
    static STYLE:LazyLock<Regex>=LazyLock::new(||Regex::new(concat!(
        r"(?ix)\A(?:",
        r"(?:(?:praat|spreek|antwoord|reageer|schrijf)(?:\s+(?:voortaan|altijd|vanaf\s+nu))?\s+in",
        r"|(?:zet|vertaal)\s+(?:al\s+)?mijn\s+(?:volgende\s+)?(?:vragen|berichten|antwoorden)\s+(?:om\s+)?naar)",
        r"\s+(?:het\s+)?(?:nederlands|engels|duits|frans|spaans|italiaans|portugees)",
        r"|(?:antwoord|reageer)(?:\s+(?:voortaan|altijd|vanaf\s+nu))?\s+",
        r"(?:kort|beknopt|in\s+(?:één|een|twee|drie|[1-3])\s+(?:zin(?:nen)?|woord(?:en)?))",
        r")[.!]?\z"
    )).unwrap());
    STYLE.is_match(request)&&matches!(answer.trim_end_matches(['.','!']).to_lowercase().as_str(),
        "ja"|"ok"|"oké"|"goed"|"begrepen"|"afgesproken"|"prima"|"in orde"|"is goed"|"dat is goed")
}

fn fact_answer(answer:&str)->bool{
    // One closed name, symbol or number, not a clause, acknowledgement,
    // follow-up question, action receipt or a promise to look something up.
    static FACT:LazyLock<Regex>=LazyLock::new(||Regex::new(
        r"\A(?:\p{Lu}[\p{Ll}\p{M}]{0,40}(?:[- ]\p{Lu}[\p{Ll}\p{M}]{1,40}){0,2}|-?[0-9]{1,16}(?:[.,][0-9]+)?)\.?\z"
    ).unwrap());
    FACT.is_match(answer)&&!matches!(answer.trim_end_matches('.').to_lowercase().as_str(),
        "gedaan"|"klaar"|"uitgevoerd"|"gestopt"|"verstuurd"|"opgeslagen"|"afgesproken"|"ok"|"oké"|"prima"|"begrepen"|"ja"|"nee")
}

fn clock_pair(py:Python<'_>,request:&str,answer:&str)->PyResult<bool>{
    // A previous unbound utterance cannot transfer a preference or a grant.
    // Recognize only a closed clock exchange, never arbitrary labelled text.
    let direct=py.import("eva.application.direct_contact")?;
    let request=direct.call_method1("current_utterance",(request,))?.extract::<String>()?;
    let clock=matches!(request.trim_end_matches('?').to_lowercase().as_str(),
        "hoe laat is het"|"hoe laat is het nu"|"hoe laat is het hier"|"wat is de tijd");
    static TIME:LazyLock<Regex>=LazyLock::new(||Regex::new(concat!(
        r"(?i)\A(?:het is )?(?:(?:[01]?[0-9]|2[0-3])[:.][0-5][0-9](?: uur)?|",
        r"(?:een|één|twee|drie|vier|vijf|zes|zeven|acht|negen|tien|elf|twaalf|[01]?[0-9]|2[0-3]) uur)\.?\z"
    )).unwrap());
    Ok(clock&&TIME.is_match(answer))
}

fn closed_pairs(recent:&Obj<'_>)->PyResult<bool>{
    let n=recent.len()?;
    // A full journal window can begin halfway through earlier commitments.
    if !(4..12).contains(&n)||n%2!=0{return Ok(false);}
    let mut ids=HashSet::new();
    for index in (0..n).step_by(2){
        let user=recent.get_item(index)?;
        let reply=recent.get_item(index+1)?;
        let id=user.getattr("source_turn_sha256")?;
        let Some(key)=id.extract::<String>().ok() else{return Ok(false);};
        let status=reply.getattr("playback_status")?;
        if key.len()!=64||!key.bytes().all(|b|b.is_ascii_hexdigit())||!ids.insert(key)
            ||!id.eq(reply.getattr("source_turn_sha256")?)?
            ||!user.getattr("playback_status")?.is_none()
            ||(!status.is_none()&&!status.eq("completed")?)
            ||!user.getattr("occurred_at")?.le(reply.getattr("occurred_at")?)?
            ||!matches!(words(&user,"role")?.to_lowercase().as_str(),"gebruiker"|"user")
            ||!matches!(words(&reply,"role")?.to_lowercase().as_str(),"eva"|"assistant"){return Ok(false);}
        let raw=words(&user,"text")?;
        let response=words(&reply,"text")?;
        if raw.chars().chain(response.chars()).any(char::is_control){return Ok(false);}
        let (question,answer)=(raw.trim(),response.trim());
        if crate::prompt_rules::independent(question)&&fact_answer(answer){continue;}
        if index+2==n||!(style_exchange(question,answer)||clock_pair(user.py(),question,answer)?){
            return Ok(false);
        }
    }
    Ok(true)
}

// An inference can be prompt evidence, never authority. Give the full
// catalogue to direct memories, preferences, incomplete records, and any
// source that might carry an instruction. Only passive labels and nominal
// descriptions are admitted here; this is intentionally not an NLP fallback.
fn passive_label(raw:&str)->bool{
    static LABEL:LazyLock<Regex>=LazyLock::new(||Regex::new(concat!(
        r"(?i)\A(?:(?:een|de|het|a|an|the) (?:\p{L}{2,25} ){0,3}\p{L}{2,30}",
        r"|(?:(?:voorlopig|voorlopige|possible|provisional|preliminary|tentative|mogelijk|mogelijke) )?",
        r"(?:observatie|observation|event|gebeurtenis|patroon|pattern|fragment|notitie|note|item|meting|sample|label) #?[0-9]{1,6})\z"
    )).unwrap());
    static OBLIGATION:LazyLock<Regex>=LazyLock::new(||Regex::new(concat!(
        r"(?i)\b(?:agenda|calendar|mail|email|bron\w*|source\w*|voorkeur\w*|prefer\w*|",
        r"actie\w*|action\w*|taak\w*|task\w*|gebruik\w*|raadpleeg\w*|vraag\w*|voortaan|",
        r"altijd|steeds|iedere?|elke?|moet\w*|wil\w*|lees|zet|zoek|stuur|antwoord\w*|",
        r"every|always|never|use|check|read|send|lookup|must|should|tool\w*|connector\w*)\b"
    )).unwrap());
    let body=raw.trim().trim_end_matches('.');
    !body.is_empty()&&body.len()<=4096&&!OBLIGATION.is_match(body)&&body.split(". ").all(|v|LABEL.is_match(v))
}

fn passive_memory(memory:&Obj<'_>)->PyResult<bool>{
    if memory.getattr("preference_hint")?.is_truthy()?||memory.getattr("style_mirror")?.is_truthy()?{
        return Ok(false);
    }
    let principal=memory.getattr("recall")?.getattr("principal_id")?;
    for fact in memory.getattr("confirmed_facts")?.try_iter()?{
        let fact=fact?;
        if !fact.getattr("predicate")?.eq("memory.observation")?||!fact.getattr("trust")?.eq("host_policy")?
            ||!fact.getattr("subject")?.eq(&principal)?{return Ok(false);}
        let data=fact.getattr("value")?;
        if !data.get_item("semantic_trust")?.eq("model_inference_unconfirmed")?
            ||!passive_label(&data.get_item("text")?.extract::<String>()?){return Ok(false);}
        for key in data.try_iter()?{
            if !matches!(key?.extract::<&str>()?,"text"|"semantic_trust"|"source_observed_at"|"observation_sources"|"observation_source_refs"){return Ok(false);}
        }
        let sources=data.get_item("observation_sources")?;
        if !sources.is_truthy()?{return Ok(false);}
        for source in sources.try_iter()?{
            let source=source?;
            if !source.get_item("principal_id")?.eq(&principal)?||!source.get_item("project_id")?.is_none()
                ||!source.get_item("truncated")?.is(pyo3::types::PyBool::new(source.py(),false))
                ||!passive_label(&source.get_item("text")?.extract::<String>()?){return Ok(false);}
        }
    }
    Ok(true)
}

fn passive_context(ctx:&Obj<'_>)->PyResult<bool>{
    let py=ctx.py();
    let cues=py.import("eva.application.conversation_guidance")?;
    let skills=py.import("eva.application.skill_guidance")?;
    let mut fixed=Vec::new();
    for key in ["CONTACT","DIRECT","FRESH","PUBLIC","TELEGRAM","NO_TELEGRAM","RESEARCH"]{
        fixed.push(cues.getattr(key)?);
    }
    for key in ["SKILL_GUIDANCE","DEVELOPMENT_GUIDANCE","PUBLIC_CONNECTION_GUIDANCE","PRIVATE_LOGIN_GUIDANCE"]{
        fixed.push(skills.getattr(key)?);
    }
    fixed.push(py.import("eva.application.independent_work")?.getattr("DIGITAL_WORK_GUIDANCE")?);
    static STATUS:LazyLock<Regex>=LazyLock::new(||Regex::new(concat!(
        r"(?i)\A(?:lopend|actief|openstaand) werk: (?:taak|opdracht|project) [\p{L}\d_-]{1,40} ",
        r"(?:wacht op (?:akkoord|goedkeuring|bevestiging|antwoord)|is (?:afgerond|gepauzeerd|gestopt))\.?\z"
    )).unwrap());
    for line in ctx.try_iter()?{
        let line=line?;
        if !line.is_exact_instance_of::<pyo3::types::PyString>(){return Ok(false);}
        if !fixed.iter().any(|v|v.eq(&line).unwrap_or(false))&&!STATUS.is_match(line.extract()?) {return Ok(false);}
    }
    Ok(true)
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub(super) fn model_followup_tools<'p>(
    catalog:&Obj<'p>,names:&Obj<'p>,discoverable:HashSet<String>,preferred:BTreeSet<String>,
    question:&str,recent:&Obj<'p>,memory:&Obj<'p>,context:&Obj<'p>,
)->PyResult<Obj<'p>>{
    if !crate::prompt_rules::independent(question)||!names.contains("discover_tools")?
        ||!closed_pairs(recent).unwrap_or(false)||!passive_context(context).unwrap_or(false)
        ||!passive_memory(memory).unwrap_or(false){return Ok(catalog.clone());}
    // Reuse ordinary ranking, but intersect *only* its schema names with
    // the already admitted phase. Do not feed the expansion into policy,
    // instructions, tool execution, the memory search, or the user's text.
    let empty=PyTuple::empty(catalog.py());
    let (projected,_)=relevance::compact_catalog(names,discoverable,empty.as_any(),Some(preferred.clone()),false,Some(question))?;
    let keep=projected.extract::<Vec<String>>()?.into_iter().collect::<HashSet<_>>();
    let offered=names.extract::<Vec<String>>()?.into_iter().collect::<HashSet<_>>();
    if !keep.contains("discover_tools")||!keep.is_subset(&offered){return Ok(catalog.clone());}
    let mut retained=Vec::new();
    for item in catalog.try_iter()?{
        let item=item?;
        let key=item.get_item("name")?.extract::<String>()?;
        if keep.contains(&key)||!offered.contains(&key)||preferred.contains(&key)
            ||key.starts_with("stop_")||key.starts_with("cancel_")||key.starts_with("revoke_")
            ||matches!(key.as_str(),"search_public_info"|"search_personal_memory"|"discover_tools"){
            retained.push(item);
        }
    }
    Ok(PyTuple::new(catalog.py(),retained)?.into_any())
}

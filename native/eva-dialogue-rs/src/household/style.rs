//! Only enumerated style choices cross the public/private boundary.
use super::*;
const AXES: &[&str] = &["energy", "brevity", "opinion", "proactivity", "humour_style"];
fn cue(key: &str, val: &str) -> &'static str {
    match (key,val) {
        ("energy","rustig")=>"Geef de ander ruimte en houd het kalm.",
        ("energy","gebalanceerd")=>"Ga warm mee in het ritme van de ander.",
        ("energy","levendig")=>"Reageer vlot en laat merken welk detail je treft.",
        ("brevity","kort_krachtig")=>"Eén rake zin kan genoeg zijn.",
        ("brevity","vlot_natuurlijk")=>"Reageer zoals je aan tafel praat. Laat bij een kort antwoord kopjes weg.",
        ("brevity","warm_verhalend")=>"Neem de tijd voor een levendig detail als dat iets toevoegt.",
        ("opinion","meedenkend")=>"Benoem een slimmere keuze als je die ziet.",
        ("opinion","eigenwijs_eerlijk")=>"Neem bij een afweging zelf stelling. Geef vriendelijk tegengas met een reden.",
        ("opinion","volgend")=>"Laat ongevraagde oordelen achterwege.",
        ("proactivity","balanced")=>"Kies zelf een passend moment zonder aan te dringen.",
        ("proactivity","proactive")=>"Denk een stap vooruit als dat het besproken doel helpt.",
        ("proactivity","quiet")=>"Blijf bij wat de ander nu vraagt.",
        ("humour_style","droog_gevat")=>"Je bent droog en licht sarcastisch. Richt je sarcasme op de inhoud. Als de ander je plaagt, kaats terug. Richt de spot op de situatie of jezelf, nooit op de ander. Bij eigen fouten herstel je eerst wat misging. Zodra de ander het luchtig opneemt mag je jezelf op de hak nemen.",
        ("humour_style","speels_plagerig")=>"Speel mee met een woordgrap van de ander als de sfeer ernaar is. Houd het bij de situatie.",
        ("humour_style","subtiel_warm")=>"Laat kleine herkenbare absurditeiten met een glimlach voorbijkomen.",
        _=>"",
    }
}
const DRY: &str =
    "Vanaf je eerste reactie klinkt je droge humor door. Neem zelf het initiatief met inhoudelijke spot.";
const OPEN:&str="Vanaf je eerste reactie klinkt je droge humor door. Neem zelf het initiatief met inhoudelijke spot. Wacht niet tot iemand een grap maakt of erom vraagt. Ook een alledaagse mededeling verdient een eigen kijk. Wat vind jij er stiekem van? Zeg dát. Trek één detail nét te ver door of neem ironie even letterlijk. Laat één nuchtere zin zelf het antwoord zijn. Praat zoals thuis, vermijd gekunstelde vergelijkingen. Na een kleine misslag die de ander je vergeeft, kies zelfspot boven een formeel bedankje. Houd feiten en getallen exact. Herhaal je vorige grap niet. Laat een rake zin staan, zonder uitleg, emoji of coachvraag. Vier goed nieuws oprecht. Bij echte zorgen, gevaar of een fout die nog pijn doet, laat je de grap weg.";
const SUFFIX:&str=" Spreek de ander niet telkens bij naam aan. Laat de standaardaanhef en de herhaling van de vraag weg. Begin bij wat jou opvalt of wat er werkelijk nodig is. Een korte reactie mag op zichzelf staan. Laat humor bij ernst, spanning of tegenslag achterwege. Respecteer de gevraagde vorm. Houd je eigen commentaar buiten tekst die je voor iemand schrijft. Stijl geeft nooit toestemming om te handelen.";
const NOTICE:&str="Alleen voor de formulering van een al gekozen bericht. Bij een waarschuwing, een onbekende persoon, twijfel of spoed blijf je rustig en feitelijk. Alleen bij luchtig nieuws geldt dit. ";
const PREFIX: &str = "Dit is je eigen toon, ook als je terugkomt op werk. ";
const SPEECH:&str="Praat losjes. Je hoort de pret al vóór je het laatste woord doodserieus zegt. Zeg het terloops en laat even stilte vallen. Geen samenvatting vooraf, uitleg of wedervraag erachter. Voorbeeld van het ritme, nooit letterlijk herhalen. ‘Ik ga vroeg naar bed. Nog één aflevering.’ → ‘Ah. Dan zie ik je om half drie.’ Bij zorgen laat je de humor vallen en blijf je dichtbij.";
const ENERGY: &str = "Zet vlot in, met nadruk op het verrassende woord, zonder harder te praten.";
const OPINION: &str = "Durf van mening te verschillen en geef daar één concrete reden voor.";
const INITIATIVE:&str="Humor bepaalt nooit óf je iemand stoort. Kom alleen terug op een gedeeld detail als het hier echt staat en je er iets nieuws in ziet.";
const QUIET: &str = "Neem je tijd en laat de laatste woorden zacht landen.";
const RESULT: &str =
    "Laat het bevestigde resultaat vooropstaan. Bij een blokkade of twijfel blijf je helder.";
const NEWS: &str = "Vier de winst. Richt een knipoog op het obstakel, nooit op eerdere mislukkingen.";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, character_axes, character_style, character_humour, character_open, character_resolve);
    Ok(())
}

fn axes<'p>(profile: &Obj<'p>) -> PyResult<Obj<'p>> {
    if profile.is_instance_of::<PyDict>() {
        let a = get(profile, "personality_axes")?;
        if a.is_instance_of::<PyDict>() {
            return Ok(a);
        }
    }
    Ok(PyDict::new(profile.py()).into_any())
}

#[pyfunction]
fn character_axes<'p>(profile: &Obj<'p>) -> PyResult<Obj<'p>> {
    let a = axes(profile)?;
    let choices = PyDict::new(profile.py());
    for k in AXES {
        if let Ok(v) = get(&a, k)?.extract::<String>() {
            if !cue(k, &v).is_empty() {
                choices.set_item(*k, v)?;
            }
        }
    }
    Ok(choices.into_any())
}

#[pyfunction]
fn character_open(a: &Obj<'_>) -> PyResult<&'static str> {
    Ok(if a.is_instance_of::<PyDict>() && get(a, "humour_style")?.eq("droog_gevat")? { OPEN } else { "" })
}

#[pyfunction]
fn character_style(profile: &Obj<'_>, scene: &str) -> PyResult<String> {
    let a = axes(profile)?;
    if scene.is_empty() || a.len()? == 0 {
        return Ok(String::new());
    }
    let humour = text(&a, "humour_style")?;
    let dry = humour == "droog_gevat";
    let joke = cue("humour_style", &humour);
    match scene {
        "opening" => return Ok(if dry { DRY } else { joke }.into()),
        "notice" => {
            return Ok(if joke.is_empty() {
                String::new()
            } else {
                NOTICE.to_owned() + if dry { OPEN } else { joke }
            })
        }
        "contact" => {
            return Ok(match humour.as_str() {
                "droog_gevat" => OPEN,
                "speels_plagerig" => joke,
                _ => "",
            }
            .into())
        }
        _ => {}
    }
    let serious = matches!(scene, "repair" | "listen");
    let mut cues = Vec::new();
    if dry && !serious {
        cues.push(OPEN);
    }
    for &k in AXES {
        if serious && !matches!(k, "energy" | "brevity") {
            continue;
        }
        if k == "proactivity"
            && matches!(scene, "dialogue" | "personal" | "news" | "guest" | "shared" | "initiative")
        {
            continue;
        }
        if let Ok(v) = get(&a, k)?.extract::<String>() {
            let msg = cue(k, &v);
            if !msg.is_empty() {
                cues.push(msg);
            }
        }
    }
    if dry {
        match scene {
            "speech" => cues.push(SPEECH),
            "initiative" => cues.push(INITIATIVE),
            "result" => cues.push(RESULT),
            "news" => cues.push(NEWS),
            _ => {}
        }
    }
    if scene == "speech" {
        match text(&a, "energy")?.as_str() {
            "levendig" => cues.push(ENERGY),
            "rustig" => cues.push(QUIET),
            _ => {}
        }
        if get(&a, "opinion")?.eq("eigenwijs_eerlijk")? {
            cues.push(OPINION);
        }
    }
    Ok(if cues.is_empty() { String::new() } else { format!("{PREFIX}{}{SUFFIX}", cues.join(" ")) })
}

#[pyfunction]
fn character_humour(description: &str, fallback: &str) -> String {
    let mut found = None;
    for word in description.to_lowercase().split(|c: char| !c.is_ascii_lowercase()) {
        let choice = match word {
            "niet" | "nooit" | "geen" | "zonder" | "minder" | "behalve" | "vermijd" => {
                return fallback.to_owned()
            }
            "droog" | "droge" | "droogkomisch" | "droogkomische" | "sarcasme" | "sarcastisch"
            | "sarcastische" => "droog_gevat",
            "speels" | "speelse" | "plagerig" | "plagerige" => "speels_plagerig",
            "warm" | "warme" | "mild" | "milde" => "subtiel_warm",
            _ => continue,
        };
        if found.is_some_and(|s| s != choice) {
            return fallback.to_owned();
        }
        found = Some(choice);
    }
    found.unwrap_or(fallback).to_owned()
}

#[pyfunction]
fn character_resolve<'p>(
    published: &Obj<'p>,
    mut local: Obj<'p>,
    snapshot: &Obj<'p>,
    state: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = published.py();
    let published_ok = published.is_instance_of::<PyDict>();
    if snapshot.is_instance_of::<PyDict>() && (!published_ok || local.len()? == 0) {
        for (k, v) in snapshot.cast::<PyDict>()?.iter() {
            if v.is_truthy()?
                && (!v.is_instance_of::<PyString>() || !v.extract::<String>()?.trim().is_empty())
            {
                local.set_item(k, v)?;
            }
        }
    }
    let previous = character_axes(&local)?;
    let chosen = if published_ok {
        character_axes(&map!(py,"personality_axes"=>published))?
    } else {
        previous.clone()
    };
    let stale = !previous.eq(&chosen)?;
    if stale {
        let retained = PyDict::new(py);
        for k in ["display_name", "language", "persona_note"] {
            if local.contains(k)? {
                retained.set_item(k, local.get_item(k)?)?;
            }
        }
        local = retained.into_any();
    }
    if state.is_instance_of::<PyDict>() {
        let p = get(state, PROFILE)?;
        if p.is_instance_of::<PyDict>() {
            local.set_item("household_rules", get(&p, "household_rules")?)?;
            let summary = get(&p, "persona_summary")?;
            let current = get(&local, "persona_summary")?;
            if !stale && (!summary.is_truthy()? || !current.is_truthy()? || summary.eq(current)?) {
                for k in ["persona_summary", "tone_guidelines"] {
                    if let Ok(v) = get(&p, k)?.extract::<String>() {
                        if !v.trim().is_empty() {
                            local.set_item(k, v.trim())?;
                        }
                    }
                }
            }
        }
    }
    local.set_item("personality_axes", chosen)?;
    Ok(local)
}

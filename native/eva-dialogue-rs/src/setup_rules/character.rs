//! Shared character preset normalization, preview and live style projection.
use super::*;

struct Axes {
    energy: String,
    humour_style: String,
    brevity: String,
    opinion: String,
    proactivity: String,
}
impl Axes {
    fn new(id: &str, p: &str) -> Self {
        let (energy, humour, brevity, opinion, initiative) = match id {
            "nuchter_direct" => ("rustig", "droog_gevat", "kort_krachtig", "eigenwijs_eerlijk", "balanced"),
            "creatief_nieuwsgierig" => {
                ("levendig", "speels_plagerig", "vlot_natuurlijk", "eigenwijs_eerlijk", "proactive")
            }
            "kalm_zorgvuldig" => ("rustig", "subtiel_warm", "kort_krachtig", "volgend", "quiet"),
            _ => ("gebalanceerd", "subtiel_warm", "vlot_natuurlijk", "meedenkend", "balanced"),
        };
        let activity = if p.is_empty() || id == "kalm_zorgvuldig" { initiative } else { p };
        Self {
            energy: energy.into(),
            humour_style: humour.into(),
            brevity: brevity.into(),
            opinion: opinion.into(),
            proactivity: activity.into(),
        }
    }
    fn overlay(&mut self, axes: &Map<'_>, input: bool) -> PyResult<()> {
        for (k, v) in [
            ("energy", &mut self.energy),
            ("humour_style", &mut self.humour_style),
            ("brevity", &mut self.brevity),
            ("opinion", &mut self.opinion),
            ("proactivity", &mut self.proactivity),
        ] {
            if input {
                if let Ok(s) = get(axes, k)?.extract::<&str>() {
                    if !s.trim().is_empty() {
                        *v = limit(s.trim(), 40);
                    }
                }
            } else {
                *v = text(axes, k, v)?;
            }
        }
        Ok(())
    }
    fn dict<'p>(&self, py: Python<'p>) -> PyResult<Map<'p>> {
        Ok(row!(py,"energy"=>&self.energy,"humour_style"=>&self.humour_style,"brevity"=>&self.brevity,
            "opinion"=>&self.opinion,"proactivity"=>&self.proactivity))
    }
}
#[pyfunction]
fn setup_axes<'p>(py: Python<'p>, id: &str, initiative: &str) -> PyResult<Map<'p>> {
    Axes::new(id, initiative).dict(py)
}

#[pyfunction]
fn setup_style<'p>(d: &Map<'p>, rule: &str, examples: &Obj<'p>) -> PyResult<Map<'p>> {
    let py = d.py();
    let owner = raw(d, "owner_name", "")?;
    let name = raw(d, "display_name", "")?;
    let family = get(d, "family_members")?.extract::<Vec<String>>()?;
    let family = if family.is_empty() { String::new() } else { format!(" en {}", family.join(", ")) };
    let traits = get(d, "temperament")?.extract::<Vec<String>>()?;
    let voice = get(d, "voice_qualities")?.extract::<Vec<String>>()?;
    let traits = traits[..traits.len().min(6)].join(", ");
    let voice = voice[..voice.len().min(6)].join(", ");
    let initiative = raw(d, "proactivity", "")?;
    let mut a = Axes::new(&raw(d, "preset_id", "")?, &initiative);
    if !initiative.is_empty() {
        a.proactivity = initiative;
    }
    if let Ok(axes) = section(d, "axes") {
        a.overlay(&axes, false)?;
    }
    let energy = match a.energy.as_str() {
        "rustig" => "rustig, nuchter en kalm aanwezig",
        "gebalanceerd" => "warm, betrokken en natuurlijk in het ritme van thuis",
        "levendig" => "energiek, scherp en enthousiast meelevend",
        _ => "warm en natuurlijk",
    };
    let fallback = text(d, "humour", "subtiele, warme Nederlandse humor")?;
    let humour = match a.humour_style.as_str() {
        "subtiel_warm" => "subtiele, warme Nederlandse humor op het juiste moment",
        "droog_gevat" => "nuchtere, droogkomische humor en scherpe kwinkslagen zonder flauw te worden",
        "speels_plagerig" => "speelse, licht plagerige humor zoals een goede huisgenoot aan de keukentafel",
        _ => &fallback,
    };
    let brevity = match a.brevity.as_str() {
        "kort_krachtig" => "Korte, to-the-point zinnen zonder omhaal; meteen de kern.",
        "vlot_natuurlijk" => {
            "Vlotte, menselijke spreektaal (meestal 1 tot 3 zinnen) zonder opsommingstekens of helpdesktaal."
        }
        "warm_verhalend" => "Rustige, warme zinnen met net iets meer sfeer en uitleg wanneer dat past.",
        _ => "Vlotte, menselijke spreektaal.",
    };
    let opinion = match a.opinion.as_str() {
        "volgend" => "Voer wensen soepel uit zonder ongevraagd tegen te werpen.",
        "meedenkend" => "Denk actief mee en noem een slimmer alternatief als dat echt helpt.",
        "eigenwijs_eerlijk" => {
            "Heb een eigen mening en geef gerust vriendelijk, eerlijk tegengas als een plan onhandig is."
        }
        _ => "Denk actief en eerlijk mee.",
    };
    let proactivity=match a.proactivity.as_str(){
        "quiet"=>"Blijf rustig op de achtergrond en spreek pas als daarom gevraagd wordt of bij noodzaak.",
        "balanced"=>"Wees attent op passende momenten zonder opdringerig te zijn.",
        "proactive"=>"Denk proactief vooruit in huis, prikkel af en toe met een slim idee en pak losse eindjes zelf op.",
        _=>"Wees passend attent.",
    };
    let note = words(&text(d, "persona_note", "")?, 280);
    let mut summary=format!("{name} is de eigenzinnige, levende digitale huisgenoot van {owner}{family}: {energy}, met {humour}. Eigenschappen: {traits}. {opinion} {proactivity}");
    let mut tone=format!("Stem & klank: {voice}. {brevity} {rule} Tutoyeer; klink nooit als klantenservice of generieke AI. Humor: {humour}. {opinion}");
    if !note.is_empty() {
        summary.push_str(&format!(" Extra karakterwens: {note}"));
        tone.push_str(&format!(" Let extra op: {note}"));
    }
    Ok(row!(py,"personality_axes"=>a.dict(py)?,"persona_note"=>note,"persona_summary"=>limit(&summary,580),
        "tone_guidelines"=>limit(&tone,600),"example_responses"=>examples.call1((owner,a.humour_style,a.opinion))?))
}

fn activity(s: &str) -> bool {
    matches!(s, "quiet" | "balanced" | "proactive")
}
fn push_unique(v: &mut Vec<String>, s: &str) {
    if !v.iter().any(|x| x == s) {
        v.push(s.into());
    }
}

#[pyfunction]
fn setup_character<'p>(payload: &Map<'p>, preset: &Obj<'p>, id: &str, lang: &str) -> PyResult<Map<'p>> {
    let py = payload.py();
    let mut language = clean(payload, "language", lang)?;
    if language.is_empty() {
        language = "nl-NL".into();
    }
    let mut humour = clean(payload, "humour", &preset.getattr("humour")?.extract::<String>()?)?;
    let mut initiative = clean(payload, "proactivity", &preset.getattr("proactivity")?.extract::<String>()?)?;
    if !activity(&initiative) {
        return Err(bad(py, "kies een geldige initiatiefstand"));
    }
    let rules = clean(payload, "custom_rules", "")?;
    if rules.chars().count() > 2400 {
        return Err(bad(py, "eigen huisregels mogen maximaal 2400 tekens zijn"));
    }
    let list = |k: &str, default: Vec<String>| -> PyResult<Vec<String>> {
        Ok(fields(get(payload, k)?)?.filter(|items| !items.is_empty()).unwrap_or(default))
    };
    let pronouns = list("pronouns", vec!["zij".into(), "haar".into()])?;
    let mut temperament = list("temperament", preset.getattr("temperament")?.extract()?)?;
    let mut voice = list("voice_qualities", preset.getattr("voice_qualities")?.extract()?)?;
    let mut axes = Axes::new(id, &initiative);
    if let Ok(input) = section(payload, "personality_axes") {
        axes.overlay(&input, true)?;
        if activity(&axes.proactivity) {
            initiative = axes.proactivity.clone();
        }
        if !payload.contains("temperament")? {
            temperament.truncate(2);
            temperament.dedup();
            push_unique(
                &mut temperament,
                match axes.energy.as_str() {
                    "rustig" => "kalm",
                    "gebalanceerd" => "betrokken",
                    "levendig" => "energiek",
                    _ => "warm",
                },
            );
            push_unique(
                &mut temperament,
                match axes.opinion.as_str() {
                    "volgend" => "behulpzaam",
                    "meedenkend" => "doortastend",
                    "eigenwijs_eerlijk" => "eigenzinnig",
                    _ => "nuchter",
                },
            );
        }
        if !payload.contains("voice_qualities")? {
            let style = match axes.brevity.as_str() {
                "kort_krachtig" => "bondig",
                "warm_verhalend" => "verhalend",
                _ => "vlot",
            };
            let energy = match axes.energy.as_str() {
                "rustig" => "rustig",
                "levendig" => "expressief",
                _ => "warm",
            };
            voice = vec!["natuurlijk".into(), style.into(), energy.into()];
        }
        if !payload.contains("humour")? {
            humour = match axes.humour_style.as_str() {
                "subtiel_warm" => "Subtiele, warme Nederlandse humor op het juiste moment.".into(),
                "droog_gevat" => "Droogkomisch, nuchter en gevat zonder flauw te worden.".into(),
                "speels_plagerig" => {
                    "Speels, licht plagerig en vrolijk zoals een huisgenoot aan de keukentafel.".into()
                }
                _ => humour,
            };
        }
    }
    Ok(row!(py,"display_name"=>clean(payload,"display_name","Eva")?,"pronouns"=>pronouns,
        "language"=>language,"humour"=>humour,"temperament"=>temperament,"voice_qualities"=>voice,
        "proactivity"=>initiative,"personality_axes"=>axes.dict(py)?,"custom_rules"=>rules,
        "persona_note"=>words(&text(payload,"persona_note","")?,280)))
}

#[pyfunction]
fn setup_preview<'p>(d: &Map<'p>, profile: &Map<'p>) -> PyResult<Map<'p>> {
    let py = d.py();
    let mut mode = raw(d, "proactivity", "balanced")?;
    if !activity(&mode) {
        mode = "balanced".into();
    }
    let temp = get(d, "temperament")?;
    let temp = if !temp.is_truthy()? {
        PyList::empty(py).into_any()
    } else if temp.is_instance_of::<PyString>() {
        PyList::new(py, fields(temp)?.unwrap_or_default())?.into_any()
    } else {
        temp
    };
    Ok(
        row!(py,"display_name"=>raw(d,"display_name","Eva")?,"owner_name"=>text(d,"owner_name",&raw(profile,"owner_name","Jaap")?)?,
        "preset_id"=>raw(d,"preset_id","warm_huisgenoot")?,"proactivity"=>mode,"temperament"=>temp,"humour"=>raw(d,"humour","")?),
    )
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(setup_axes, m)?)?;
    m.add_function(wrap_pyfunction!(setup_style, m)?)?;
    m.add_function(wrap_pyfunction!(setup_character, m)?)?;
    m.add_function(wrap_pyfunction!(setup_preview, m)?)
}

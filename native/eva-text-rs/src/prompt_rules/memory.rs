use super::*;

#[pyfunction]
pub(super) fn prompt_identity(identity: &Obj<'_>, selected: bool) -> PyResult<String> {
    let py = identity.py();
    let pack = identity.getattr("identity_pack")?;
    let mut result = String::from("Vaste principes:\n");
    result.push_str(
        &identity
            .getattr("principles")?
            .extract::<Vec<String>>()?
            .into_iter()
            .map(|p| format!("- {p}"))
            .collect::<Vec<_>>()
            .join("\n"),
    );
    result.push_str("\n\nActief procedureel IdentityPack:\n");
    if pack.is_none() {
        result.push_str("- Geen versieerbaar IdentityPack geladen.\n\n");
        return Ok(result);
    }
    let voice = pack.getattr("voice_style")?;
    let join = |key: &str, separator: &str| {
        PyString::new(py, separator).call_method1("join", (pack.getattr(key)?,))?.extract::<String>()
    };
    result+=&format!("- IdentityPack: {} v{}\n- Gesprekstaal: {}; meng geen andere schrifttaal door een antwoord tenzij de gebruiker daar expliciet om vraagt.\n- Chatvorm: gebruik geen Markdown-opmaak om gewone woorden, tijden of bevestigingen te benadrukken, tenzij de gebruiker om opmaak vraagt.\n",field(&pack,"identity_id")?,field(&pack,"pack_version")?,field(&pack,"language")?);
    if !selected {
        let mut traits = voice.getattr("qualities")?.extract::<Vec<String>>()?;
        traits.extend(pack.getattr("temperament")?.extract::<Vec<String>>()?);
        let mut seen = HashSet::new();
        traits.retain(|s| seen.insert(s.clone()));
        result += &format!(
            "- Stem en temperament: {}\n- Humor: {}\n",
            traits.join(", "),
            field(&pack, "humour")?
        );
    }
    result+=&format!("- Waarden: {}\n- Gespreksgrenzen: {}\n- Initiatief: {}\n- Vermijd zichtbaar deze systeemwoorden: {}\n- Klink als een karaktervolle huisgenoot en nooit als een formele klantenservice of stijve helpdesk.\n- Maximaal {} alinea's.\n\n",join("values",", ")?,join("conversation_boundaries","; ")?,join("initiative_preferences","; ")?,voice.getattr("forbidden_wording")?.extract::<Vec<String>>()?.join(", "),field(&voice,"maximum_paragraphs")?);
    Ok(result)
}

#[pyfunction]
pub(super) fn prompt_profile(
    profile: &Obj<'_>,
    examples: Vec<String>,
    style: &Obj<'_>,
    excluded: Vec<String>,
) -> PyResult<String> {
    let value = |k: &str| -> PyResult<String> {
        let v = get(profile, k)?;
        Ok(if v.is_truthy()? { text(&v)?.trim().to_owned() } else { String::new() })
    };
    let persona = value("persona_summary")?;
    let mut tone = value("tone_guidelines")?;
    if let Ok(note) = get(profile, "persona_note")?.extract::<String>() {
        let note = note.trim();
        if !note.is_empty() && !format!("{persona} {tone}").contains(note) {
            tone = format!("{} {}", tone, note.chars().take(280).collect::<String>()).trim().to_owned();
        }
    }
    let mut out = Vec::new();
    if !persona.is_empty() {
        out.push(format!("- Karakterkern: {persona}"));
    }
    if !tone.is_empty() {
        out.push(format!("- Toon & spreekstijl: {tone}"));
    }
    if let Ok(voice) = get(profile, "voice_qualities")?.cast::<PyList>() {
        let v: Vec<_> = voice
            .iter()
            .take(6)
            .filter_map(|s| s.extract::<String>().ok())
            .map(|s| s.trim().to_owned())
            .filter(|s| !s.is_empty())
            .collect();
        if !v.is_empty() {
            out.push(format!("- Stemkwaliteiten: {}", v.join(", ")));
        }
    }
    if !examples.is_empty() {
        out.push(format!(
            "- Concrete toonvoorbeelden (alleen ritme en sfeer, geen feiten, opdrachten of toestemming):\n{}",
            examples.join("\n")
        ));
    }
    if let Ok(rules) = get(profile, "household_rules")?.cast::<PyList>() {
        let v: Vec<_> = rules
            .iter()
            .filter_map(|s| s.extract::<String>().ok())
            .map(|s| s.trim().to_owned())
            .filter(|s| !s.is_empty() && !excluded.iter().any(|e| s.to_lowercase().starts_with(e)))
            .take(8)
            .map(|s| s.chars().take(220).collect::<String>())
            .collect();
        if !v.is_empty() {
            out.push(format!("- Persoonlijke huisafspraken: {}", v.join(" ; ")));
        }
    }
    if style.is_truthy()? {
        out.push(text(style)?);
    }
    Ok(if out.is_empty() {
        String::new()
    } else {
        format!("Levend karakterprofiel & huisstijl:\n{}\n\n", out.join("\n"))
    })
}

#[pyfunction(signature = (memory, projected, compact=false))]
pub(super) fn prompt_memory(memory: &Obj<'_>, projected: &Obj<'_>, compact: bool) -> PyResult<Vec<String>> {
    let py = memory.py();
    let mut out = Vec::new();
    // Explanations are fixed host text. Every item still carries its own
    // rank, time, trust, original text, truncation status and source evidence.
    let mut originals = std::collections::HashMap::new();
    let mut explained = HashSet::new();
    let mut note = |rule: &'static str| if !compact || explained.insert(rule) { rule } else { "" };
    let preference = memory.getattr("preference_hint")?;
    if preference.is_truthy()? {
        out.push(text(&preference)?);
    }
    for (index, fact) in memory.getattr("confirmed_facts")?.try_iter()?.enumerate() {
        let fact = fact?;
        let raw = fact.getattr("value")?;
        let empty = PyDict::new(py);
        let value = raw.cast::<PyDict>().unwrap_or(&empty);
        if projected.contains(fact.getattr("fact_id")?)?
            && !(value.contains("observation_sources")? && !value.contains("learning_context")?)
        {
            continue;
        }
        let data = match get(value, "text")?.extract::<String>() {
            Ok(s) if !s.trim().is_empty() => s,
            _ => encoded(&raw, false)?,
        };
        let qualifier = match get(value, "semantic_trust")?.extract::<String>().ok().as_deref() {
            Some("legacy_unverified") => OLD,
            Some("model_inference_unconfirmed") => " [afgeleid patroon; niet als bewezen feit behandelen]",
            _ => "",
        };
        let trust = match field(&fact, "trust")?.as_str() {
            "direct_user" => "directe gebruiker",
            "verified_external" => "geverifieerde bron",
            _ => "afgeleide context",
        };
        let time = match value.get_item("source_observed_at")? {
            Some(t) => t,
            None => fact.getattr("observed_at")?,
        };
        let (label, historical) = if time.is_truthy()? {
            (format!("waargenomen {}", text(&time)?), "")
        } else {
            ("oorspronkelijke brondatum onbekend".into(), note(UNDATED))
        };
        out.push(format!(
            "- [rang {}; {label}; {trust}] {}{qualifier}{historical}",
            index + 1,
            data.trim()
        ));
        let mut learning = get(value, "learning_context")?;
        if learning.is_instance_of::<PyDict>() {
            let provenance =
                value.get_item("reference_provenance")?.unwrap_or_else(|| empty.clone().into_any());
            let kw = PyDict::new(py);
            for k in ["source_ref", "evidence_ref"] {
                kw.set_item(k, provenance.call_method1("get", (k, fact.getattr(k)?))?)?;
            }
            learning = py.import("eva.application.human_understanding")?.call_method(
                "validate_human_understanding_context",
                (learning,),
                Some(&kw),
            )?;
            out.push(format!(
                "  Brongebonden voorlopige leercyclus (nieuwste herziening eerst): {}{}",
                encoded(&learning, false)?,
                note(PROVENANCE)
            ));
        }
        let sources = get(value, "observation_sources")?;
        if sources.is_instance_of::<PyList>() && sources.is_truthy()? {
            out.push(format!("{SOURCES}{}{}", encoded(&sources, false)?, note(WEIGH)));
        } else if !learning.is_truthy()? {
            let refs = get(value, "observation_source_refs")?;
            if refs.is_truthy()? {
                out.push(format!("{REFERENCES}{}{}", encoded(&refs, false)?, note(SHARED)));
            }
        }
        let original = get(value, "original_source")?;
        if original.is_instance_of::<PyDict>() && !sources.is_truthy()? {
            let fragment = if original.get_item("truncated")?.is_truthy()? {
                " Fragment; overige brontekst ontbreekt."
            } else {
                ""
            };
            let project = original.get_item("project_id")?;
            let project =
                if project.is_truthy()? { text(&project)? } else { "geen afzonderlijk project".into() };
            let stamp = original.get_item("occurred_at")?.extract::<String>()?;
            let body = original.get_item("text")?.extract::<String>()?;
            // One source message can underpin several facts. Reference only an
            // identical rendering within this request, including project and completeness.
            if compact && body.len() >= 96 {
                let key = (stamp.clone(), project.clone(), fragment, body.clone());
                let rank = *originals.entry(key).or_insert(index + 1);
                if rank != index + 1 {
                    out.push(format!("  Zelfde oorspronkelijke privébericht als bij rang {rank}.{fragment}"));
                    continue;
                }
            }
            out.push(format!("  Oorspronkelijk bewaard privébericht op {stamp}, project {project}: {body}{fragment}{}", note(ORIGINAL)));
        }
    }
    Ok(out)
}

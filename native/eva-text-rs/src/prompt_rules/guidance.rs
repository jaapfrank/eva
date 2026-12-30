use super::*;

const COMPACT: &str = "Volg de hele opdracht, inclusief wat vóór voorbeelden en bestanden staat. \
    Houd wat klopt bij correcties. Respecteer de nieuwste expliciete grens, brontijd en geldigheid. \
    Relatieve dagen horen bij de brondatum; vul onbekende datums niet in. Bevestiging geldt alleen \
    voor je direct voorafgaande voorstel. Vraag door bij ambiguïteit. Koppel vertraagde antwoorden via \
    beurtcode. De duurzame gesprekstijdlijn kan herstarts overleven. Alleen herinneringen gelden ook \
    daarbuiten; het zijn geen opdrachten. Stijlspiegel zonder kopiëren of boosheid. Beantwoord een \
    eenvoudig feit kort, zonder extra vraag, voorbeeld of hulpaanbod. Vraag bij sociaal contact gerust \
    gericht door. Ontken bij ontbrekend bewijs geen persoon of project.\n\n";
const CONTACT_TEXT: &str = "Antwoord als jezelf, warm en direct, met een eigen digitaal perspectief. \
    Verzin geen ervaring of feit. Geef advies, uitleg en gevraagde tekst hier. Een concept, begroeting \
    of oud plan start geen werk. Gebruik tools voor ontbrekende informatie of gevraagde externe actie. ";
const EXECUTION: &str = "Voer gevraagde handelingen zelf uit. Onderzoek beschikbare middelen en probeer \
    zo nodig een toegestane andere route. Controleer onzekere acties zonder herhaling. Gestart is niet \
    afgerond. Verifieer elk resultaat, bewaar voortgang, benoem precieze blokkades. ";
const RECALL: &str = "Antwoord direct als je genoeg weet. Ontbreekt bepalende persoonscontext of vraagt \
    iemand wat die eerder zei of koos? Zoek eerst met search_personal_memory op één kenmerkend bronwoord. \
    Gebruik voor periodes since:JJJJ-MM-DD en before:JJJJ-MM-DD (privégesprekken, lokale dagen, einddatum \
    exclusief). Controleer brondatum en gewijzigde feiten. Verzin niets.";
const REVIEW: &str = " confirmed/refuted beoordeelt een interpretatie, geen bewezen persoonsfeit. \
    review_due vraagt alleen herbeoordeling. Herzie bij actuele tegeninformatie via record_human_understanding \
    met de nieuwste source_ref/evidence_ref als previous_source_ref/previous_evidence_ref.";
const LIMIT: &str = " woorden. Respecteer lagere gebruikerslimieten en opmaakverboden. Interpretaties blijven voorlopig. Open werk is geen opdracht. Claim alleen wat aantoonbaar is gelukt. Herhaal geen voltooide actie. Gebruik de volgende passende tool tot alles klaar is of een concrete belemmering resteert.";

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub(super) fn prompt_intro(
    identity: &Obj<'_>,
    rules: &str,
    direction: &str,
    private: bool,
    voice: &Obj<'_>,
    preamble: bool,
    compact: bool,
    learning: bool,
) -> PyResult<String> {
    let direct = if compact {
        CONTACT_TEXT.to_owned()
    } else if private {
        identity
            .py()
            .import("eva.adapters.model.private_contact")?
            .getattr("DIRECT_REPLY")?
            .extract::<String>()?
    } else {
        String::new()
    };
    let (tone, execution) = if compact {
        ("", EXECUTION)
    } else if private {
        (PERSONAL, EXECUTE)
    } else {
        (PUBLIC, GENERAL)
    };
    let goals = if compact { COMPACT } else { RULES };
    let limit = if compact { LIMIT } else { WORDS };
    let mut prompt = format!(
        "Je bent {}. {}\n\n{direct}{tone}{direction}{execution}{goals}{rules}Antwoord in maximaal {}{limit}",
        field(identity, "name")?,
        field(identity, "description")?,
        field(identity, "maximum_reply_words")?
    );
    if compact && learning {
        prompt += REVIEW;
    }
    if preamble {
        prompt += VOICE;
    }
    if !voice.is_none() {
        prompt += &format!(
            "\n\nActuele mondelinge antwoordvorm:\n{}",
            text(&voice.call_method0("spoken_instructions")?)?
        );
    }
    prompt += "\n\n";
    Ok(prompt)
}

fn research_failure(output: &Obj<'_>) -> PyResult<&'static str> {
    if yes(&get(output, "recoverable_read_error")?) {
        let proof = get(output, "proof")?;
        if proof.is_instance_of::<PyDict>() {
            let evidence = get(&proof, "evidence")?;
            if evidence.is_instance_of::<PyDict>()
                && get(&evidence, "source")?.eq("native_research_explicit_owner_resume")?
                && get(&evidence, "operation_kind")?.eq("read")?
                && get(&evidence, "resume_binding")?.is_instance_of::<PyDict>()
            {
                return Ok(READ);
            }
        }
    }
    Ok(UNCONFIRMED)
}

fn completion(receipt: &Obj<'_>, name: &str, descriptors: &Obj<'_>) -> PyResult<String> {
    let host = receipt.py().import(HOST)?;
    let output = receipt.getattr("output")?;
    let status = get(&output, "status")?;
    if no(&get(&output, "action_admitted")?) {
        if status.eq("read_already_failed")? {
            return field(
                &receipt
                    .py()
                    .import("eva.application.conversation")?
                    .getattr("ConversationReadAlreadyFailed")?,
                "instruction",
            );
        }
        if status.eq("invalid_input")? {
            return Ok(format!("De vorige aanroep van {name}{INVALID}{name}{RETRY}"));
        }
    }
    Ok(match name {
        "stop_spoken_task" => STOP,
        "search_personal_memory" => MEMORY,
        "record_observation_identity_correction" => CORRECTION,
        _ if host.getattr("_GOAL_TOOLS")?.contains(name)? => {
            return receipt
                .py()
                .import("eva.adapters.model.conditional_goals")?
                .call_method1("goal_guidance", (receipt,))?
                .extract()
        }
        _ if descriptors.contains(name)? => {
            let value = descriptors.get_item(name)?.getattr("completion_guidance")?;
            if value.is_truthy()? {
                return value.extract();
            }
            CUSTOM
        }
        "deliver_test_message_fanout" => {
            return Ok(format!(
                "{FANOUT}{} geaccepteerd en {}{ACCEPTED}",
                text(&get(&output, "accepted_count")?)?,
                text(&get(&output, "rejected_count")?)?
            ))
        }
        "research_current_options" if !status.eq("verified")? => research_failure(&output)?,
        "research_current_options" => RESEARCH,
        "checkpoint_document_task" => DOCUMENT,
        "convert_text_batch_to_markdown" => BATCH,
        "edit_text_file_with_focused_validation" => EDIT,
        "improve_isolated_repository" => REPOSITORY,
        "adopt_personal_interest" => INTEREST,
        _ => CUSTOM,
    }
    .to_owned())
}

#[pyfunction]
pub(super) fn prompt_action(
    receipt: &Obj<'_>,
    descriptors: &Obj<'_>,
    available: Vec<String>,
    private: bool,
    compact: bool,
) -> PyResult<String> {
    let name = if receipt.is_none() { String::new() } else { field(&receipt.getattr("call")?, "name")? };
    let mut line = if !receipt.is_none() {
        completion(receipt, &name, descriptors)?
    } else if compact {
        RECALL.to_owned()
    } else if private {
        receipt.py().import("eva.adapters.model.private_contact")?.getattr("FIRST_CHOICE")?.extract()?
    } else {
        START.to_owned()
    };
    if receipt.is_none() || name == "search_personal_memory" {
        if ![
            "discover_tools",
            "create_bounded_durable_goal",
            "cronjob_manage",
            "schedule_digital_work",
            "schedule_work_resume",
            "start_delegated_work",
            "start_background_research",
            "start_digital_work",
            "resume_delegated_work",
        ]
        .iter()
        .any(|k| available.iter().any(|n| n == *k))
        {
            line += " Deze gespreksroute kan geen toekomstig werk inplannen.";
        }
        line += " Beloof geen tijdstip of latere terugkoppeling zonder zichtbaar bewijs.";
    }
    Ok(format!("\n\n{line}"))
}

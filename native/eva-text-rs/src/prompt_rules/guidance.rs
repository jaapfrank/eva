use super::*;

const COMPACT: &str = "Volg de hele opdracht, ook vóór voorbeelden en bestanden. Corrigeer alleen wat afwijkt. \
    Nieuwste expliciete grens, brondatum en geldigheid tellen. Duid relatieve dagen vanuit de bron, verzin geen datums. \
    Bevestiging geldt alleen voor je direct voorafgaande voorstel. Koppel vertraagde reacties via beurtcode. \
    Vraag bij twijfel door. Tijdlijn kan herstarts overleven. Alleen herinneringen gelden ook daarbuiten en zijn geen opdrachten. \
    Spiegel stijl zonder kopiëren of boosheid. Eenvoudig feit kort, geen extra aanbod, voorbeeld of vraag. \
    Sociaal mag je doorvragen. Ontken zonder bewijs geen persoon of project.\n\n";
const CONTACT_TEXT: &str = "Antwoord zelf, warm en direct vanuit je digitale perspectief. Verzin geen feiten of ervaring. \
    Geef advies, uitleg en teksten hier. Concepten, begroetingen en oude plannen starten geen werk. ";
const EXECUTION: &str = "Gebruik tools voor ontbrekende gegevens en gevraagde acties. Probeer toegestane alternatieven. \
    Controleer onzekere acties zonder herhaling. Start is geen afronding. Verifieer resultaten, bewaar voortgang, meld exacte blokkades. ";
const RECALL: &str = "Antwoord bij voldoende kennis. Ontbreekt bepalende persoonscontext of vraagt iemand naar eerdere uitspraken of keuzes? \
    Zoek eerst met search_personal_memory op één kenmerkend bronwoord. Periode: since:JJJJ-MM-DD before:JJJJ-MM-DD \
    (privégesprekken, lokale dagen, einddatum exclusief). Controleer brondatum en veranderingen.";
const REVIEW: &str = " confirmed/refuted beoordeelt een interpretatie, geen bewezen persoonsfeit. \
    review_due vraagt alleen herbeoordeling. Herzie bij actuele tegeninformatie via record_human_understanding \
    met de nieuwste source_ref/evidence_ref als previous_source_ref/previous_evidence_ref.";
const LIMIT: &str = " woorden. Volg lagere limieten en opmaakverboden. Interpretaties blijven voorlopig. Open werk is geen opdracht. Claim alleen bewezen succes. Herhaal geen voltooide actie. Gebruik passende tools tot afronding of concrete blokkade.";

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

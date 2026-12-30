//! Classify owner commands once. Probing a turn never invokes an operation.
use super::*;

enum Command {
    Start(String),
    List,
    Get,
    Result,
}
fn classify(
    service: &Obj<'_>,
    turn: &Obj<'_>,
    binding: &Obj<'_>,
    pattern: &Obj<'_>,
) -> PyResult<Option<Command>> {
    if binding.ne(service.getattr("principal_binding_id")?)?
        || !service.call_method1("available_for", (turn,))?.is_truthy()?
    {
        return Ok(None);
    }
    let text = turn.getattr("text")?.call_method0("strip")?;
    let matched = pattern.call_method1("fullmatch", (&text,))?;
    if !matched.is_none() {
        return Ok(Some(Command::Start(
            matched.call_method1("group", (1,))?.call_method0("strip")?.extract()?,
        )));
    }
    Ok(
        match text.call_method0("casefold")?.call_method1("rstrip", (".?! ",))?.extract::<String>()?.as_str()
        {
            "toon mijn onderzoeken" | "toon mijn onderzoekstaken" => Some(Command::List),
            "hoe staat mijn onderzoek" | "hoe staat mijn onderzoek ervoor" | "status van mijn onderzoek" => {
                Some(Command::Get)
            }
            "toon het resultaat van mijn onderzoek" | "wat is het resultaat van mijn onderzoek" => {
                Some(Command::Result)
            }
            _ => None,
        },
    )
}

fn describe(work: &Obj<'_>) -> PyResult<String> {
    work.get_item("delivery")?.get_item("description")?.extract()
}
fn response(work: &Obj<'_>, result: bool, reply: bool) -> PyResult<String> {
    let description = describe(work)?;
    if result && work.get_item("result_available")?.is_truthy()? {
        let output = work.get_item("result")?.get_item("output")?;
        let text: String = work
            .py()
            .import("eva.application.work_result_presentation")?
            .call_method1("readable_work_result", (output,))?
            .extract()?;
        return Ok(format!("{text}\n\n{description}"));
    }
    let state: String = work.get_item("state")?.extract()?;
    let mut text = if result {
        format!("Er is nog geen afgerond resultaat. De status is {state}.\n{description}")
    } else {
        let label = match state.as_str() {
            "admitted" => "ingepland",
            "call_started" if work.get_item("stop_requested")?.is_truthy()? => {
                "stopopdracht bewaard; het resultaat wordt niet geleverd"
            }
            "call_started" => "gestart; er is nog geen bevestigde uitkomst",
            "stopped" => "gestopt; wordt alleen op jouw verzoek hervat",
            "succeeded" => "klaar; je kunt het resultaat opvragen",
            "verified" => "klaar en gecontroleerd; je kunt het resultaat opvragen",
            "failed" => "mislukt; er is geen geslaagd resultaat",
            "needs_help" => "vraagt aandacht; er is geen geslaagd resultaat",
            "ambiguous" => "uitkomst onzeker; wordt niet automatisch opnieuw uitgevoerd",
            "expired" => "verlopen; wordt niet automatisch opnieuw uitgevoerd",
            other => other,
        };
        let subject = if reply { "Dit onderzoek" } else { "Je laatste onderzoek" };
        let task = clipped(&work.get_item("task")?, 240)?;
        format!(
            "{subject} is {label}.\nOpdracht: {task}\nTaaknummer: {} (poging {}).\n{description}",
            work.get_item("work_id")?,
            work.get_item("generation")?
        )
    };
    let failure = get(work, "failure_description")?;
    if failure.is_truthy()? {
        text.push('\n');
        text.push_str(failure.cast::<PyString>()?.to_str()?)
    }
    Ok(text)
}

#[pyfunction]
fn delegation_matches(
    service: &Obj<'_>,
    turn: &Obj<'_>,
    binding: &Obj<'_>,
    pattern: &Obj<'_>,
) -> PyResult<bool> {
    Ok(classify(service, turn, binding, pattern)?.is_some())
}

#[pyfunction]
fn delegation_command<'p>(
    service: &Obj<'p>,
    turn: &Obj<'p>,
    binding: &Obj<'p>,
    pattern: &Obj<'p>,
) -> PyResult<Option<String>> {
    const EMPTY: &str = "Er staat nog geen onderzoekstaak op je werkbord.";
    let Some(command) = classify(service, turn, binding, pattern)? else { return Ok(None) };
    let execute = |operation: &str, values: Dict<'p>| {
        values.set_item("request_key", service.call_method1("command_key", (turn,))?)?;
        service.call_method("execute", (operation, turn), Some(&values))
    };
    Ok(Some(match command {
        Command::Start(task) => {
            if task.is_empty() || task.len() > 8192 {
                "Die onderzoeksopdracht is leeg of te lang. Geef één concrete taak.".into()
            } else {
                execute("start", dict!(turn.py(),"task"=>task))?;
                "Ik heb één afgeschermde onderzoeker ingepland. Je ziet de taak op het werkbord.".into()
            }
        }
        Command::List => {
            let mut rows = Vec::new();
            for job in service.call_method1("list_research", (turn,))?.try_iter()? {
                let job = job?;
                rows.push(format!(
                    "{}: {} — {}\n{}",
                    job.get_item("work_id")?,
                    job.get_item("state")?,
                    job.get_item("task_preview")?,
                    describe(&job)?
                ))
            }
            if rows.is_empty() {
                EMPTY.into()
            } else {
                rows.join("\n")
            }
        }
        Command::Get | Command::Result => {
            let id = service.call_method1("research_id", (turn,))?;
            let reply = turn.getattr("reply_context")?.is_truthy()?;
            if id.is_none() {
                if reply {
                    "Welk onderzoek bedoel je? Bij dit bericht vind ik geen eenduidige taak.".into()
                } else {
                    EMPTY.into()
                }
            } else {
                let result = matches!(command, Command::Result);
                let work = execute(if result { "result" } else { "get" }, dict!(turn.py(),"work_id"=>id))?
                    .get_item("work")?;
                response(&work, result, reply)?
            }
        }
    }))
}
register!(delegation_matches, delegation_command);

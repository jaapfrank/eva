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

// Keep the plan local to a single ingress. There is no global cache of
// personal commands, and preparing a plan cannot start an external effect.
#[pyclass(frozen, module = "eva_dialogue_rs")]
struct PreparedCommand {
    command: Command,
    service: Py<PyAny>,
    turn: Py<PyAny>,
}

#[pyfunction]
fn delegation_prepare(
    service: &Obj<'_>, turn: &Obj<'_>, binding: &Obj<'_>, pattern: &Obj<'_>,
) -> PyResult<Option<PreparedCommand>> {
    Ok(classify(service, turn, binding, pattern)?.map(|command| PreparedCommand {
        command,
        service: service.clone().unbind(),
        turn: turn.clone().unbind(),
    }))
}

#[pymethods]
impl PreparedCommand {
    fn __call__(&self, py: Python<'_>) -> PyResult<String> {
        let service = self.service.bind(py);
        let turn = self.turn.bind(py);
        service.call_method1("validate_authority", (turn,))?;
        run(service, turn, &self.command)
    }
}

fn run<'p>(service: &Obj<'p>, turn: &Obj<'p>, command: &Command) -> PyResult<String> {
    const EMPTY: &str = "Er staat nog geen onderzoekstaak op je werkbord.";
    let execute = |operation: &str, values: Dict<'p>| {
        values.set_item("request_key", service.call_method1("command_key", (turn,))?)?;
        service.call_method("execute", (operation, turn), Some(&values))
    };
    Ok(match command {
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
    })
}

/// Select the current attempt per execution, independent of database order.
/// A separate assignment from the same message is never a retry. The caller
/// keeps the database transaction and the original source retention guard.
#[pyfunction]
fn delegation_current_attempts<'p>(rows: &Obj<'p>, turn: &Obj<'p>) -> PyResult<Bound<'p, PyTuple>> {
    let py = rows.py();
    let empty = || Ok(PyTuple::empty(py));
    if rows.len()? >= 9 { return empty(); }
    let digital = py.import(CONTRACT)?.getattr("DelegatedDigitalWorkSpec")?;
    let parse = py.import("datetime")?.getattr("datetime")?.getattr("fromisoformat")?;
    let at = parse.call1((turn.getattr("occurred_at")?,))?;
    let mut items = Vec::new();
    for row in rows.try_iter()? {
        let row = row?;
        let spec = row.getattr("spec")?;
        if !spec.get_type().is(&digital) || row.getattr("updated_at")?.gt(&at)? {
            return empty();
        }
        items.push((spec.getattr("generation")?.extract::<usize>()?, spec, row));
    }
    items.sort_by_key(|item| item.0);
    let mut latest = std::collections::BTreeMap::<String, (usize, Obj<'p>, Obj<'p>)>::new();
    for (generation, spec, work) in items {
        let key = spec.getattr("execution_id")?.extract::<String>()?;
        if let Some((n, prior, row)) = latest.get(&key) {
            if n.checked_add(1) != Some(generation)
                || spec.getattr("parent_task_id")?.ne(prior.getattr("work_id")?)? {
                return empty();
            }
            for field in ["source", "source_ingress_sha256", "task"] {
                if spec.getattr(field)?.ne(prior.getattr(field)?)? { return empty(); }
            }
            match row.getattr("state")?.extract::<&str>()? {
                "failed" | "ambiguous" | "needs_help" | "stopped" => (),
                // Expiry alone cannot exclude an effect after a call started.
                "admitted" if work.getattr("created_at")?.gt(parse.call1((prior.getattr("deadline")?,))?)? => (),
                _ => return empty(),
            }
        }
        latest.insert(key, (generation, spec, work));
    }
    PyTuple::new(py, latest.into_values().map(|(_, _, row)| row))
}

#[pyfunction]
fn delegation_status_text(work: &Obj<'_>) -> PyResult<String> {
    let outcome = crate::work_completion::delivery_outcome(work, true)?;
    if outcome.is_truthy()? {
        return work.py().import("eva.application.work_result_presentation")?
            .call_method1("readable_work_result", (outcome.getattr("output")?,))?.extract();
    }
    Ok(match work.getattr("state")?.extract::<&str>()? {
        "stopped" => "De opdracht is gestopt. Ik heb geen afgerond resultaat.",
        _ if !work.getattr("stop_requested_at")?.is_none() =>
            "Ik heb je stopverzoek ontvangen. De stop is nog niet bevestigd. Een begonnen stap kan nog afronden.",
        "admitted" => "De opdracht staat in de wachtrij. Ik heb nog geen resultaat.",
        "call_started" => "De opdracht is gestart. Ik heb nog geen bevestigde uitkomst.",
        _ => "Ik heb voor deze opdracht geen bevestigde uitkomst.",
    }.to_owned())
}

register!(delegation_prepare, delegation_current_attempts, delegation_status_text);

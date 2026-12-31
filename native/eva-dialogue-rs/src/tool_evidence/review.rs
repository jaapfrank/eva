//! One review per admitted turn. Keep the decision state here, never a draft,
//! a dispatch callback or a new grant. Only the cycle may execute a new call.
use super::*;
use pyo3::types::PySet;

const HOST: &str = "eva.application.tool_followthrough";
const DISCOVERY: &str = "eva.application.tool_discovery";
const SOURCES: &str = "eva.application.skill_sources";
const EVIDENCE: &str = "eva.application.skill_evidence";
const BUILD: &str = "build_and_run_capability";
const FIND: &str = "discover_tools";
const WAIT: &str = "public_current_required";

#[pyclass(module = "eva_dialogue_rs")]
#[derive(Default)]
pub(super) struct ToolReview {
    #[pyo3(get)]
    enabled: bool,
    #[pyo3(get)]
    explain: bool,
    #[pyo3(get)]
    denied: bool,
    #[pyo3(get)]
    promised: bool,
    #[pyo3(get)]
    read_context: bool,
    promise_source: Option<Py<PyAny>>,
    #[pyo3(get)]
    checked: bool,
    #[pyo3(get)]
    listing: bool,
    gap: Option<Py<PyAny>>,
    #[pyo3(get)]
    reconsidered: bool,
    #[pyo3(get)]
    source_retry: bool,
    #[pyo3(get)]
    rejected_checks: bool,
    pending_calculation: Option<Py<PyAny>>,
    #[pyo3(get)]
    rejected_at: usize,
    #[pyo3(get)]
    empty_lookup: bool,
    #[pyo3(get)]
    reconsider_lookup: bool,
    #[pyo3(get)]
    storage_notice: String,
    #[pyo3(get)]
    check_changes: bool,
    #[pyo3(get)]
    failed_change: bool,
    #[pyo3(get)]
    change_claim: bool,
    #[pyo3(get)]
    block_retry: bool,
}

fn replace<'p>(draft: &Obj<'p>, message: &str, discard: bool) -> PyResult<Obj<'p>> {
    let py = draft.py();
    let kw = PyDict::new(py);
    kw.set_item("text", message)?;
    if discard {
        kw.set_item("action_call", py.None())?;
        kw.set_item("text_phase", py.None())?;
    }
    py.import("dataclasses")?
        .call_method("replace", (draft,), Some(&kw))
}

fn empty_list<'p>(completed: &Obj<'p>, rows: &Obj<'p>) -> PyResult<bool> {
    let call = completed.getattr("call")?;
    if !call.getattr("name")?.eq(BUILD)? || !get(&call.getattr("arguments")?, "action")?.eq("list")? {
        return Ok(false);
    }
    let output = completed.getattr("output")?;
    let result = get(&output, "result")?;
    if !get(&output, "status")?.eq("verified")?
        || !yes(&get(&result, "ok")?)
        || !get(&result, "capabilities")?.eq(PyList::empty(rows.py()))?
        || !get(&result, "count")?.eq(0)?
    {
        return Ok(false);
    }
    let n = rows.len()?;
    Ok(n <= 1
        || tool_discovery_only(&rows.get_item(pyo3::types::PySlice::new(
            rows.py(),
            0,
            (n - 1) as isize,
            1,
        ))?)?)
}

fn confirmed_change<'p>(completed: &Obj<'p>, rows: &Obj<'p>) -> PyResult<bool> {
    if !get(&completed.getattr("output")?, "status")?.eq("verified")? || failed(completed)? {
        return Ok(false);
    }
    let py = rows.py();
    let policies = PySet::empty(py)?;
    let policy = py
        .import("eva.providers.receipt_policies")?
        .getattr("receipt_policy")?;
    for row in rows.try_iter()? {
        let row = row?;
        if tool_change(&row)? {
            policies.add(policy.call1((row.getattr("call")?.getattr("name")?,))?)?;
            if policies.len() > 1 {
                return Ok(false);
            }
        }
    }
    if policies.len() != 1 {
        return Ok(false);
    }
    let item = policies.call_method0("pop")?;
    if !item.hasattr("rest_change_verified")? {
        return Ok(false);
    }
    let verify = item.getattr("rest_change_verified")?;
    Ok(verify.is_callable() && yes(&verify.call1((rows,))?))
}

impl ToolReview {
    fn reason(&self, py: Python<'_>) -> PyResult<String> {
        match &self.gap {
            Some(gap) => gap.bind(py).getattr("reason")?.extract(),
            None => Ok(String::new()),
        }
    }
    fn safe(&self, py: Python<'_>) -> PyResult<bool> {
        match &self.gap {
            Some(gap) => gap.bind(py).getattr("retry_safe")?.is_truthy(),
            None => Ok(false),
        }
    }
    fn inspect(&mut self, completed: &Obj<'_>, rows: &Obj<'_>) -> PyResult<()> {
        self.gap = None;
        self.storage_notice.clear();
        self.empty_lookup = false;
        self.listing = false;
        self.read_context = false;
        self.failed_change = false;
        if completed.is_none() {
            return Ok(());
        }
        // A proven read supersedes change suspicion. Avoid rescanning every
        // earlier receipt for writes on the common read-only path.
        if self.check_changes || self.enabled && !self.explain {
            self.read_context = tool_read_context(completed, rows)?;
        }
        if self.check_changes && !self.read_context {
            let d = completed.getattr("output")?;
            self.failed_change = matches!(
                text(&get(&d, "status")?).as_str(),
                "conflict" | "timed_out" | "failed" | "rejected"
            ) || yes(&get(&d, "verification_conflict")?)
                || failed(completed)?;
            if !self.failed_change {
                for row in rows.try_iter()? {
                    if tool_change(&row?)? {
                        self.failed_change = true;
                        break;
                    }
                }
            }
        }
        let count = rows.len()?;
        if !self.enabled || count == 0 || !completed.is(rows.get_item(count - 1)?) {
            return Ok(());
        }
        if !self.explain {
            let py = rows.py();
            self.gap = py
                .import(EVIDENCE)?
                .call_method1("skill_gap", (rows,))?
                .extract()?;
            if let Some(target) = &self.pending_calculation {
                if self.gap.is_none() {
                    let sources = py.import(SOURCES)?;
                    let mut proved = false;
                    for index in self.rejected_at..count {
                        let call = rows.get_item(index)?.getattr("call")?;
                        if sources
                            .call_method1("calculation_target", (call,))?
                            .eq(target.bind(py))?
                        {
                            proved = true;
                            break;
                        }
                    }
                    if proved {
                        self.pending_calculation = None
                    } else {
                        self.gap = Some(sources.call_method1("SkillGap", (WAIT, true))?.unbind())
                    }
                }
            }
            self.empty_lookup = empty_list(completed, rows)?;
        }
        self.listing = !self.empty_lookup && self.gap.is_none() && tool_discovery_only(rows)?;
        Ok(())
    }
    fn gap_guidance(&mut self, rows: &Obj<'_>) -> PyResult<String> {
        let py = rows.py();
        let reason = self.reason(py)?;
        if reason == "uncertain_effect" && self.pending_calculation.is_none() {
            let evidence = py.import(EVIDENCE)?;
            let check = |method: &str| evidence.call_method1(method, (rows,))?.is_truthy();
            if check("storage_confirmed")? {
                self.storage_notice="Ik heb de voorgestelde code teruggelezen. Voor je invoer heb ik nog geen gecontroleerde uitkomst.".into()
            } else if check("rejected_skill_input")? {
                self.storage_notice =
                    "De berekening is niet gestart. Ik had de invoer verkeerd opgemaakt.".into()
            } else if check("storage_inspection")? {
                return Ok("Controleer alleen de lokale opslag via dezelfde tool en dezelfde capability_id. Gebruik action=inspect, params_json='{}' en lege strings voor alle overige velden. Herhaal de uitvoering niet. Opslag bewijst geen uitkomst.".into());
            }
            if !self.storage_notice.is_empty() {
                return Ok(format!(
                    "{} Geef alleen deze stand van zaken.",
                    self.storage_notice
                ));
            }
        }
        let guidance = crate::skills::recovery_guidance(&reason);
        if std::mem::take(&mut self.rejected_checks) {
            return Ok(format!("De nieuwe poging is lokaal tegengehouden vóór uitvoering. Herstel eerst de proefgegevens. {guidance}"));
        }
        Ok(guidance)
    }
}

#[pymethods]
impl ToolReview {
    #[new]
    #[pyo3(signature=(enabled,explain=false,*,gap=None,check_changes=false,block_retry=false))]
    fn new(
        enabled: bool,
        explain: bool,
        gap: Option<Py<PyAny>>,
        check_changes: bool,
        block_retry: bool,
    ) -> Self {
        Self {
            enabled,
            explain,
            gap,
            check_changes,
            block_retry,
            ..Self::default()
        }
    }
    #[getter]
    fn gap(&self, py: Python<'_>) -> Option<Py<PyAny>> {
        self.gap.as_ref().map(|g| g.clone_ref(py))
    }
    #[getter]
    fn pending_calculation(&self, py: Python<'_>) -> Option<Py<PyAny>> {
        self.pending_calculation.as_ref().map(|g| g.clone_ref(py))
    }
    #[getter]
    fn promise_source(&self, py: Python<'_>) -> Option<Py<PyAny>> {
        self.promise_source.as_ref().map(|g| g.clone_ref(py))
    }
    #[staticmethod]
    #[pyo3(signature=(turn,*,private,voice=None))]
    fn for_turn(turn: &Obj<'_>, private: bool, voice: Option<&Obj<'_>>) -> PyResult<Self> {
        let py = turn.py();
        let audience = turn.getattr("audience")?;
        let channel = turn.getattr("conversation_id")?.extract::<String>()?;
        let active = private
            && audience.getattr("kind")?.eq("private_person")?
            && audience
                .getattr("principal_id")?
                .eq(turn.getattr("principal_id")?)?
            && (channel.starts_with("dashboard:")
                || channel.starts_with("telegram:") && !channel.starts_with("telegram:-")
                || voice.is_some() && channel.starts_with("voice:"))
            && turn.getattr("project_id")?.is_none()
            && turn.getattr("media_context")?.is_none()
            && turn.getattr("observation_binding")?.is_none()
            && turn.getattr("reply_context")?.is_none()
            && py
                .import("eva.application.background_execution")?
                .call_method1("background_execution_namespace", (turn,))?
                .is_none();
        let enabled = active
            && match voice {
                None => true,
                Some(v) => {
                    v.getattr("request_identity")?.is_none()
                        && !v.getattr("active_work")?.is_truthy()?
                        && !v.getattr("known_results")?.is_truthy()?
                }
            };
        let request = turn.getattr("text")?;
        let explain = active
            && py
                .import(HOST)?
                .call_method1("_explanation_only", (&request,))?
                .is_truthy()?;
        let block = explain
            || py
                .import("eva.application.direct_contact")?
                .call_method1("after_unbound_turn", (request,))?
                .is_truthy()?;
        Ok(Self::new(enabled, enabled && explain, None, enabled, block))
    }
    fn authorized<'p>(&self, names: &Obj<'p>) -> PyResult<Obj<'p>> {
        let allowed: &[&str] = if self.explain {
            &[FIND, "find_codex_sessions"]
        } else if self.reconsider_lookup && self.empty_lookup {
            &[BUILD]
        } else {
            return Ok(names.clone());
        };
        let mut selected = Vec::new();
        for name in names.try_iter()? {
            let name = name?;
            if allowed.contains(&name.extract::<&str>()?) {
                selected.push(name)
            }
        }
        Ok(PyTuple::new(names.py(), selected)?.into_any())
    }
    fn stream<'p>(
        &self,
        sink_var: &Obj<'p>,
        parts_var: &Obj<'p>,
        completed: &Obj<'p>,
        names: &Obj<'p>,
    ) -> PyResult<Obj<'p>> {
        let py = names.py();
        let denial = completed.is_none() && !self.denied && !self.promised && names.contains(FIND)?;
        if (self.check_changes || self.enabled && (denial || !self.explain))
            && !sink_var.call_method0("get")?.is_none()
        {
            let read = self.read_context || self.failed_change || tool_admission_failed(completed)?;
            if completed.is_none() || read {
                return py.import(HOST)?.call_method1(
                    "_hold_draft",
                    (
                        sink_var,
                        parts_var,
                        self.enabled && denial,
                        self.enabled && !self.explain,
                        read,
                        self.check_changes,
                    ),
                );
            }
        }
        py.import("contextlib")?.call_method0("nullcontext")
    }
    fn allows<'p>(&mut self, receipts: &Obj<'p>, call: &Obj<'p>) -> PyResult<bool> {
        let py = call.py();
        let name = call.getattr("name")?;
        if self.reconsider_lookup && self.empty_lookup {
            let args = call.getattr("arguments")?;
            return Ok(name.eq(BUILD)?
                && matches!(text(&get(&args, "action")?).as_str(), "create_or_update" | "run")
                && !get(&args, "service_id")?.is_truthy()?);
        }
        if self.gap.is_none()
            && (!self.enabled
                || !receipts.is_truthy()?
                || !(name.eq(BUILD)? || name.eq("use_connector_tool")?))
        {
            return Ok(true);
        }
        let target = py.import(SOURCES)?.call_method1("calculation_target", (call,))?;
        if let Some(pending) = &self.pending_calculation {
            if target.is_truthy()? && !target.eq(pending.bind(py))? {
                return Ok(false);
            }
        }
        let reason = self.reason(py)?;
        let recovering = self.reconsidered && self.gap.is_some() && reason != WAIT;
        if crate::recovery::skill_followup_allowed(py, receipts, call, recovering)? {
            return Ok(true);
        }
        if self.enabled
            && !self.explain
            && self.pending_calculation.is_none()
            && reason == "uncertain_effect"
        {
            return py
                .import(EVIDENCE)?
                .call_method1("storage_inspection", (receipts, call))?
                .is_truthy();
        }
        if self.enabled
            && !self.block_retry
            && !self.reconsidered
            && matches!(
                reason.as_str(),
                "fixture_input" | "fixture_output" | "fixture_both" | "checks_required"
            )
            && self.safe(py)?
            && py
                .import(EVIDENCE)?
                .call_method1("invalid_build_checks", (call,))?
                .is_truthy()?
        {
            self.rejected_checks = true
        }
        if target.is_truthy()? && (self.gap.is_none() || reason == "public_schema_changed") {
            self.pending_calculation = Some(target.unbind());
            self.rejected_at = receipts.len()?;
        }
        Ok(false)
    }
    fn retry_source(&mut self, py: Python<'_>) -> PyResult<bool> {
        if self.rejected_checks && !self.reconsidered {
            self.reconsidered = true;
            return Ok(true);
        }
        if self.source_retry
            || self.pending_calculation.is_none()
            || self.gap.is_some() && !self.safe(py)?
        {
            return Ok(false);
        }
        self.source_retry = true;
        Ok(true)
    }
    fn unconfirmed<'p>(&self, draft: &Obj<'p>) -> PyResult<Obj<'p>> {
        let message = if !self.storage_notice.is_empty() {
            &self.storage_notice
        } else if self.pending_calculation.is_some() || self.reason(draft.py())?.starts_with("public_") {
            "Ik heb nog geen betrouwbare actuele waarde voor deze berekening."
        } else if self.safe(draft.py())? {
            "De berekening heeft de controle voor je opdracht nog niet doorstaan. Ik heb geen betrouwbare uitkomst voor deze invoer."
        } else {
            "Ik heb geen bevestiging van de uitvoering. Ik heb de handeling niet opnieuw gestart."
        };
        replace(draft, message, true)
    }

    fn instructions<'p>(
        &mut self,
        completed: &Obj<'p>,
        receipts: &Obj<'p>,
    ) -> PyResult<Bound<'p, PyTuple>> {
        let py = completed.py();
        self.inspect(completed, receipts)?;
        let one = |line: String| PyTuple::new(py, [line]);
        if self.empty_lookup {
            return one("Er is geen passende opgeslagen vaardigheid gevonden. Bij een gevraagde herbruikbare berekening kun je die nu zelf maken, testen en toepassen via create_or_update. Een inventaris, uitleg of bezwaar is geen toestemming om iets uit te voeren.".into());
        }
        if self.gap.is_some() {
            return one(self.gap_guidance(receipts)?);
        }
        if self.listing {
            let discovery = py.import(DISCOVERY)?;
            if self.explain {
                let marker = discovery.getattr("INVENTORY_MARKER")?;
                return one(format!("Je mag alleen uitleg geven. Als de gebruiker een lijst vroeg, antwoord met exact {marker}. Voer geen handelingen uit."));
            }
            let host = py.import(HOST)?;
            let mut advice = Vec::<String>::new();
            if self.checked {
                advice.push(host.getattr("_CHECK")?.extract()?)
            }
            advice.push(format!(
                "{}{}",
                discovery.getattr("DISCOVERY_GUIDANCE")?,
                host.getattr("_DETAIL")?
            ));
            advice.extend(
                discovery
                    .call_method1("missing_tool_guidance", (completed,))?
                    .extract::<Vec<String>>()?,
            );
            return PyTuple::new(py, advice);
        }
        if self.promised
            && self
                .promise_source
                .as_ref()
                .map_or_else(|| completed.is_none(), |source| completed.is(source.bind(py)))
        {
            return one(if self.change_claim{
                "Er is in deze beurt nog niets gewijzigd. Beoordeel alleen de oorspronkelijke vraag. Een conceptantwoord is geen toestemming. Voer alleen een expliciet gevraagde en toegestane wijziging uit. Controleer het juiste object en de gewenste waarde, sla een al uitgevoerde wijziging over en lees het resultaat terug. Ontbreekt een keuze, vraag ernaar. Beantwoord een informatievraag zonder wijziging."
            }else{
                "In deze beurt is geen nieuwe taak gestart. Lezen is geen uitvoering. Herlees de oorspronkelijke vraag. Bij uitleg, een voorstel of een statusvraag geef je alleen het antwoord. Eerder werk niet opnieuw starten. Gebruik bij een expliciete opdracht de passende aangeboden tool. Kies voor langer werk een beschikbare achtergrondtaak en voor uitgesteld werk de planning. Zeg pas na bevestigde toelating dat je ermee doorgaat. Herhaal geen eerdere stappen. Vraag bij twijfel om verduidelijking."
            }.into());
        }
        if self.denied && completed.is_none() {
            return one(py.import(HOST)?.getattr("_RECHECK")?.extract()?);
        }
        Ok(PyTuple::empty(py))
    }

    fn revalidated<'p>(
        &self,
        offered: &Obj<'p>,
        current: &Obj<'p>,
        actions: &Obj<'p>,
        turn: &Obj<'p>,
    ) -> PyResult<Bound<'p, PyTuple>> {
        let py = turn.py();
        let mut current = current.clone();
        if current.is_none() {
            if let Some(source) = &self.promise_source {
                if !source
                    .bind(py)
                    .getattr("call")?
                    .getattr("name")?
                    .eq("search_personal_memory")?
                {
                    return Ok(PyTuple::empty(py));
                }
            }
            if !actions.hasattr("available_action_names")? {
                return Ok(PyTuple::empty(py));
            }
            let select = actions.getattr("available_action_names")?;
            if !select.is_callable() {
                return Ok(PyTuple::empty(py));
            }
            current = select.call1((turn,))?;
        }
        if !current.is_instance_of::<PyTuple>() {
            return Ok(PyTuple::empty(py));
        }
        // Preserve the offered order and intersect it with current authority.
        let now = current
            .extract::<Vec<String>>()?
            .into_iter()
            .collect::<HashSet<_>>();
        let visible = offered
            .extract::<Vec<String>>()?
            .into_iter()
            .filter(|n| now.contains(n))
            .collect::<Vec<_>>();
        self.retry_options(PyTuple::new(py, visible)?.as_any())
    }
    fn retry_options<'p>(&self, names: &Obj<'p>) -> PyResult<Bound<'p, PyTuple>> {
        retry_candidates(
            names,
            self.change_claim,
            self.block_retry,
            self.promised,
            self.promise_source.is_some(),
        )
    }
    fn unavailable<'p>(&self, draft: &Obj<'p>) -> PyResult<Obj<'p>> {
        let message = match (self.change_claim, self.promised, self.read_context) {
            (true, _, true) => "Ik heb alleen gekeken. Ik heb niets gewijzigd.",
            (true, _, false) => "Ik heb nog niets gewijzigd.",
            (_, true, true) => "Ik heb het alleen nagekeken en geen vervolgtaak gestart.",
            (_, true, false) => "Ik heb voor dit bericht geen opdracht gestart.",
            _ => return Ok(draft.clone()),
        };
        replace(draft, message, false)
    }

    /// None requests a bounded reconsideration. It never authorizes or
    /// dispatches an action. The caller must intersect fresh grants first.
    #[pyo3(signature=(draft,completed,receipts,available,*,published))]
    fn assess<'p>(
        &mut self,
        draft: &Obj<'p>,
        completed: &Obj<'p>,
        receipts: &Obj<'p>,
        available: &Obj<'p>,
        published: usize,
    ) -> PyResult<Option<Obj<'p>>> {
        let py = draft.py();
        let host = py.import(HOST)?;
        let raw = draft.getattr("text")?;
        let answer = if raw.is_truthy()? {
            raw.call_method0("strip")?.extract::<String>()?
        } else {
            String::new()
        };
        let message = |s: &str| replace(draft, s, false).map(Some);
        let keep = || Ok(Some(draft.clone()));
        let promise = |after: bool| {
            let kw = PyDict::new(py);
            kw.set_item("after_read", after)?;
            host.call_method("commitment", (&answer,), Some(&kw))?.is_truthy()
        };
        let active = self.enabled && !self.explain;
        if active && tool_admission_failed(completed)? && promise(true)? {
            return message("Die vervolgopdracht is niet gestart.");
        }
        let change = self.check_changes && host.call_method1("change_claim", (&answer,))?.is_truthy()?;
        if change && self.failed_change && self.gap.is_none() {
            if confirmed_change(completed, receipts)? {
                return keep();
            }
            let output = completed.getattr("output")?;
            return message(
                if yes(&get(&output, "verification_conflict")?) || get(&output, "status")?.eq("conflict")? {
                    "De teruggelezen waarde wijkt af van wat je vroeg."
                } else {
                    "Ik heb de gevraagde wijziging niet kunnen bevestigen bij de bron."
                },
            );
        }
        let first = completed.is_none() && !receipts.is_truthy()?;
        let retry = published == 0 && !self.denied && !self.promised;
        if !self.listing
            && self.gap.is_none()
            && !self.empty_lookup
            && !self.failed_change
            && (self.read_context || first)
            && (change || active && promise(self.read_context)?)
        {
            self.change_claim |= change;
            self.promised = true;
            self.promise_source = completed.extract()?;
            if retry && !self.retry_options(available)?.is_empty() {
                return Ok(None);
            }
            return self.unavailable(draft).map(Some);
        }
        let denied = self.enabled && retry && first && available.contains(FIND)?;
        let empty =
            self.empty_lookup && !self.reconsider_lookup && published == 0 && available.contains(BUILD)?;
        if (denied || empty)
            && host
                .getattr("_DENIAL")?
                .call_method1("match", (answer.chars().take(200).collect::<String>(),))?
                .is_truthy()?
        {
            if denied {
                self.denied = true
            } else {
                self.reconsider_lookup = true
            }
            return Ok(None);
        }
        if self.gap.is_none() && !self.listing && !self.enabled {
            return keep();
        }
        let marker = py
            .import(DISCOVERY)?
            .getattr("INVENTORY_MARKER")?
            .extract::<String>()?;
        let has_marker = answer.contains(marker.as_str());
        if (self.gap.is_some() || self.listing)
            && self.storage_notice.is_empty()
            && !has_marker
            && host
                .getattr("_QUESTION")?
                .call_method1("fullmatch", (&answer,))?
                .is_truthy()?
        {
            return keep();
        }
        if self.gap.is_some() {
            if !self.reconsidered
                && published == 0
                && self.safe(py)?
                && (available.contains(BUILD)?
                    || available.contains("use_connector_tool")?
                    || available.contains("use_vault_service")?)
            {
                self.reconsidered = true;
                return Ok(None);
            }
            return self.unconfirmed(draft).map(Some);
        }
        if !self.listing {
            if self.enabled && has_marker {
                let cleaned = answer.replace(marker.as_str(), "");
                return message(if cleaned.trim().is_empty() {
                    "Welke mogelijkheden wil je bekijken?"
                } else {
                    cleaned.trim()
                });
            }
            return keep();
        }
        // Render at most once and only when a final reply needs inventory.
        let exact = answer == marker;
        if !exact && !self.explain && !self.checked && available.is_truthy()? {
            self.checked = true;
            return Ok(None);
        }
        let inventory = tool_inventory(receipts)?;
        if exact {
            if let Some(line) = &inventory {
                return message(line);
            }
        }
        if self.explain {
            return message(
                inventory
                    .as_deref()
                    .unwrap_or("Ik heb alleen gekeken welke mogelijkheden er zijn. Er is niets gestart."),
            );
        }
        if !self.checked && available.is_truthy()? {
            self.checked = true;
            return Ok(None);
        }
        let prefix = inventory.map(|s| format!("{s} ")).unwrap_or_default();
        message(&format!(
            "{prefix}Ik heb alleen de mogelijkheden bekeken. De uitvoering is nog niet bevestigd."
        ))
    }
}

//! Inspect durable evidence without calling pending() or dispatching a tool.
//! Only reads with a full proof in the first generation can resume after STOP.
use super::*;
const EXTERNAL: &str = "eva.adapters.postgres.external_conversation_tools";
const LEARNING: &str = "eva.application.outcome_learning";
const NOTICE: &str = "eva.application.work_failure_notice";
const JOURNAL: &str = "eva.adapters.postgres.connector_results";
fn identify(py: Python<'_>) -> PyResult<Obj<'_>> {
    py.import(EXTERNAL)?.getattr("PostgresExternalConversationTools")?.getattr("_historical_operation_id")
}
fn data<'p>(row: &Obj<'p>) -> PyResult<Obj<'p>> {
    get(&row.getattr("payload")?, "data")
}
fn valid_hash(row: &Obj<'_>, body: &str, key: &str) -> PyResult<bool> {
    let raw = row.py().import("builtins")?.call_method1("bytes", (row.getattr(key)?,))?;
    raw.call_method0("hex")?.eq(canonical(&row.getattr(body)?)?)
}
fn event(row: &Obj<'_>, index: usize) -> PyResult<bool> {
    Ok(row.getattr("sequence")?.eq(index + 1)?
        && valid_hash(row, "payload", "payload_sha256")?
        && data(row)?.is_instance_of::<PyDict>())
}
fn bound(d: &Obj<'_>, identity: &Dict<'_>) -> PyResult<bool> {
    for (k, v) in identity.iter() {
        if d.call_method1("get", (k,))?.ne(v)? {
            return Ok(false);
        }
    }
    Ok(true)
}
fn binding<'p>(source: &Obj<'p>, namespace: &Obj<'p>) -> PyResult<Dict<'p>> {
    Ok(dict!(source.py(),"execution_namespace"=>namespace,"source_message_id"=>source.getattr("message_id")?,
        "principal_id"=>source.getattr("principal_id")?,"conversation_id"=>source.getattr("conversation_id")?))
}
fn namespace<'p>(spec: &Obj<'p>) -> PyResult<Obj<'p>> {
    Ok(PyString::new(spec.py(), &format!("background-work:{}", digest(&spec.getattr("execution_id")?)?))
        .into_any())
}
#[pyfunction]
fn delegation_read<'p>(
    timeline: &Obj<'p>,
    source: &Obj<'p>,
    namespace: &Obj<'p>,
    slot: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let py = source.py();
    let step = slot.get_item(0)?;
    let name = slot.get_item(1)?;
    let operation =
        identify(py)?.call1((source, &name, dict!(py,"execution_namespace"=>namespace), &step))?;
    let result = timeline.call_method1("load_with_events", (format!("tool:{operation}"),))?;
    let head = result.get_item(0)?;
    let events = result.get_item(1)?;
    if head.getattr("phase")?.ne("state_verified")?
        || head.getattr("status")?.ne("completed")?
        || head.getattr("operation_id")?.ne(&operation)?
        || events.len()? != 4
    {
        return Ok(None);
    }
    for (i, t) in
        ["TOOL_REQUEST_ADMITTED", "TOOL_PREPARED", "TOOL_EXECUTED", "STATE_VERIFIED"].into_iter().enumerate()
    {
        let event = events.get_item(i)?;
        if event.getattr("event_type")?.ne(t)?
            || event.getattr("operation_id")?.ne(&operation)?
            || !data(&event)?.is_instance_of::<PyDict>()
        {
            return Ok(None);
        }
    }
    let admitted = data(&events.get_item(0)?)?;
    let required = binding(source, namespace)?;
    required.set_item("action_name", name)?;
    required.set_item("action_call_id", slot.get_item(2)?)?;
    if !bound(&admitted, &required)?
        || admitted.call_method1("get", ("step_index", 0))?.ne(step)?
        || !get(&admitted, "action_arguments")?.is_instance_of::<PyDict>()
    {
        return Ok(None);
    }
    let output = get(&admitted, "receipt_output")?;
    let expected = get(&admitted, "request_expected_proof")?;
    let prepared = data(&events.get_item(1)?)?;
    let dispatch = get(&data(&events.get_item(2)?)?, "dispatch")?;
    let proof = get(&data(&events.get_item(3)?)?, "proof")?;
    if !output.is_instance_of::<PyDict>()
        || !expected.is_instance_of::<PyDict>()
        || !expected.is_truthy()?
        || !proof.is_instance_of::<PyDict>()
        || !dispatch.is_instance_of::<PyDict>()
        || !flag(&get(&dispatch, "accepted")?, true)
        || !get(&prepared, "tool_name")?.is_instance_of::<PyString>()
        || !get(&prepared, "arguments")?.is_instance_of::<PyDict>()
    {
        return Ok(None);
    }
    for key in ["tool_name", "arguments", "expected_proof"] {
        if canonical(&get(&prepared, key)?)? != canonical(&get(&admitted, &format!("request_{key}"))?)? {
            return Ok(None);
        }
    }
    let digest = canonical(&expected)?;
    for key in ["expected", "observed"] {
        if canonical(&get(&proof, key)?)? != digest {
            return Ok(None);
        }
    }
    let evidence = get(&proof, "evidence")?;
    if !evidence.is_instance_of::<PyDict>() {
        return Ok(None);
    }
    let observation = get(&evidence, "observation")?;
    let key = get(&admitted, "observation_output_key")?;
    if !key.is_none()
        && (!key.is_instance_of::<PyString>()
            || !key.call_method0("isidentifier")?.is_truthy()?
            || key.len()? > 80
            || output.contains(&key)?
            || matches!(key.extract::<String>()?.as_str(), "contract" | "durable" | "proof" | "status")
            || !observation.is_instance_of::<PyDict>())
    {
        return Ok(None);
    }
    let negative = py.import(LEARNING)?.getattr("negative_fields")?;
    for value in [
        expected,
        evidence,
        observation,
        get(&dispatch, "details")?,
        output.clone(),
        get(&output, "result")?,
        get(&output, "operation_result")?,
    ] {
        if negative.call1((value,))?.is_truthy()? {
            return Ok(None);
        }
    }
    Ok(Some(events.get_item(3)?.getattr("payload_sha256")?))
}
#[pyfunction]
fn delegation_resumable(service: &Obj<'_>, work: &Obj<'_>) -> PyResult<Option<usize>> {
    let spec = work.getattr("spec")?;
    let count = super::runner::default_attr(&work.getattr("usage")?, "tool_calls")?;
    if work.getattr("state")?.ne("stopped")?
        || !count.is_exact_instance_of::<PyInt>()
        || count.lt(1)?
        || work.getattr("stop_requested_at")?.is_none()
        || work.getattr("completed_at")?.is_none()
        || !work.getattr("call_id")?.is_truthy()?
        || work.getattr("call_started_at")?.is_none()
        || !work.getattr("lease_owner")?.is_none()
        || !work.getattr("lease_expires_at")?.is_none()
        || spec.getattr("generation")?.ne(1)?
        || spec.getattr("execution_id")?.ne(spec.getattr("work_id")?)?
        || count.gt(spec.getattr("grant")?.getattr("maximum_tool_calls")?)?
        || work.getattr("retention_until")?.le(service.call_method0("now")?)?
        || !service.getattr("digital_profile")?.is_truthy()?
        || !service
            .getattr("digital_profile")?
            .call_method1("accepts_grant", (spec.getattr("grant")?,))?
            .is_truthy()?
    {
        return Ok(None);
    }
    Ok(Some(count.extract()?))
}
#[pyfunction]
fn delegation_proofs<'p>(
    timeline: &Obj<'p>,
    source: &Obj<'p>,
    namespace: &Obj<'p>,
    spec: &Obj<'p>,
    profile: &Obj<'p>,
    slots: &Obj<'p>,
    count: usize,
) -> PyResult<Option<Dict<'p>>> {
    let py = source.py();
    if slots.len()? != count {
        return Ok(None);
    }
    let mut keys = HashSet::new();
    let mut indices = HashSet::new();
    let granted = spec.getattr("grant")?.getattr("capability_ids")?;
    let installed = profile.getattr("capability_ids")?;
    for slot in slots.try_iter()? {
        let slot = slot?;
        let name = slot.get_item(1)?;
        let step = slot.get_item(0)?;
        if !matches!(
            name.extract::<String>().as_deref(),
            Ok("discover_connector_tools"
                | "read_home_assistant_inventory"
                | "read_home_assistant_state"
                | "read_home_assistant_history")
        ) || !granted.contains(&name)?
            || !installed.contains(&name)?
            || !step.is_exact_instance_of::<PyInt>()
            || step.lt(0)?
            || step.ge(count)?
            || !indices.insert(step.extract::<usize>()?)
            || !keys.insert(slot.get_item(2)?.extract::<String>()?)
        {
            return Ok(None);
        }
    }
    let proofs = PyList::empty(py);
    for slot in slots.try_iter()? {
        let Some(value) = delegation_read(timeline, source, namespace, &slot?)? else { return Ok(None) };
        if !value.is_truthy()? {
            return Ok(None);
        }
        proofs.append(value)?;
    }
    Ok(Some(dict!(py,"kind"=>"verified_reads_before_stop","work_id"=>spec.getattr("work_id")?,
        "spec_sha256"=>spec.getattr("sha256")?,"verified_reads"=>count,"proofs_sha256"=>canonical(&proofs)?)))
}

#[pyfunction]
fn delegation_history_keys<'p>(spec: &Obj<'p>, source: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = spec.py();
    let original = spec.getattr("source")?;
    for k in IDS {
        if source.getattr(k)?.ne(original.getattr(k)?)? {
            return conflict(py, "background recovery original source differs");
        }
    }
    let id = spec.getattr("execution_id")?;
    let wire = wire(&original)?;
    let identity = dict!(py,"execution_id"=>&id,"source"=>&wire,"source_ingress_sha256"=>spec.getattr("source_ingress_sha256")?);
    let namespace = py
        .import("eva.application.background_execution")?
        .call_method1("BackgroundExecutionScope", (source, &id))?
        .getattr("namespace")?;
    let workspace = canonical(&identity)?;
    let local = dict!(py,format!("work-progress:{workspace}")=>("save_work_progress","WORK_PROGRESS_SAVED"));
    let grant = spec.getattr("grant")?;
    if grant.getattr("capability_ids")?.contains("save_private_draft")? {
        local.set_item(
            py.import("eva.adapters.postgres.private_work_draft")?.call_method1("_thread", (spec,))?,
            ("save_private_draft", "PRIVATE_WORK_DRAFT_SAVED"),
        )?;
    }
    let limit =
        spec.getattr("generation")?.add(1)?.mul(grant.getattr("maximum_tool_calls")?)?.extract::<usize>()?;
    let reader = py.import(JOURNAL)?.call_method1("selection_owner", (source, &namespace))?;
    let connector = py.import("eva.application.connector_receipts")?.getattr("CONNECTOR_ACTION_NAME")?;
    let identify = identify(py)?;
    let selections = PyDict::new(py);
    let opaque = PyDict::new(py);
    let programming = dict!(py,"workspace"=>workspace);
    let draft = dict!(py,"execution"=>id,"source"=>wire);
    let program = identity.copy()?;
    let procedure = attrs(source, &["principal_id", "conversation_id", "message_id"])?;
    procedure.set_item("execution_namespace", &namespace)?;
    for step in 0..limit {
        let operation =
            identify.call1((source, &connector, dict!(py,"execution_namespace"=>&namespace), step))?;
        selections.set_item(format!("tool:{operation}"), step)?;
        for (prefix, key, map) in [
            ("programming-action", "step", &programming),
            ("component-draft", "step", &draft),
            ("tool-program", "step", &program),
            ("procedure-action", "step_index", &procedure),
        ] {
            map.set_item(key, step)?;
            opaque.set_item(format!("{prefix}:{}", canonical(map)?), step)?;
        }
    }
    Ok(dict!(py,"identity"=>identity,"namespace"=>namespace,"reader_owner"=>reader,"local_actions"=>local,
        "selections"=>selections,"opaque"=>opaque,"bound"=>limit))
}
#[pyfunction]
fn delegation_slots<'p>(rows: &Obj<'p>, keys: &Obj<'p>) -> PyResult<Bound<'p, PyTuple>> {
    let py = rows.py();
    let local = keys.get_item("local_actions")?;
    let opaque = keys.get_item("opaque")?;
    let limit = keys.get_item("bound")?;
    let mut selection = false;
    let mut unique = true;
    let mut indices = HashSet::new();
    let slots = PyList::empty(py);
    for row in rows.try_iter()? {
        let row = row?;
        if !integrity(&row)? {
            return conflict(py, "background recovery journal hash differs");
        }
        let value = row.get_item("payload")?.get_item("data")?;
        let thread = row.get_item("thread_id")?;
        let event = row.get_item("event_type")?;
        if event.eq("CONNECTOR_SELECTION_ADMITTED")? {
            let step = get(&value, "step_index")?;
            if step.is_exact_instance_of::<PyInt>() && step.ge(1_u64 << 40)? {
                continue;
            }
            py.import(JOURNAL)?.call_method1(
                "check_selection_slot",
                (&row, keys.get_item("reader_owner")?, keys.get_item("selections")?),
            )?;
            selection = true;
        }
        let (step, name, call, order) = if local.contains(&thread)? {
            let route = local.get_item(&thread)?;
            if get(&value, "identity")?.ne(keys.get_item("identity")?)? || event.ne(route.get_item(1)?)? {
                return conflict(py, "background recovery progress identity differs");
            }
            (
                get(&value, "step_index")?,
                route.get_item(0)?,
                get(&value, "call_id")?,
                row.get_item("occurred_at")?,
            )
        } else {
            let step =
                opaque.call_method1("get", (&thread, value.call_method1("get", ("step_index", 0))?))?;
            if step.is_exact_instance_of::<PyInt>() && step.ge(1_u64 << 40)? {
                continue;
            }
            let name = if get(&value, "execution_mode")?.eq("completed_contribution")? {
                PyString::new(py, "register_own_contribution").into_any()
            } else {
                value.call_method1("get", ("action_name", get(&value, "name")?))?
            };
            (
                step,
                name,
                value.call_method1("get", ("action_call_id", get(&value, "call_id")?))?,
                row.get_item("terminal_at")?,
            )
        };
        if !step.is_exact_instance_of::<PyInt>()
            || step.lt(0)?
            || step.ge(&limit)?
            || !name.is_instance_of::<PyString>()
            || !name.is_truthy()?
            || !call.is_instance_of::<PyString>()
            || !call.is_truthy()?
        {
            return conflict(py, "background recovery action binding differs");
        }
        unique &= indices.insert(step.extract::<usize>()?);
        slots.append((order, thread, row.get_item("sequence")?, step, name, call))?;
    }
    if selection && unique {
        let key = py.import("operator")?.call_method1("itemgetter", (3,))?;
        slots.call_method("sort", (), Some(&dict!(py,"key"=>key)))?;
    } else {
        slots.call_method0("sort")?;
    }
    let mut output = Vec::new();
    for row in slots.iter() {
        output.push((row.get_item(3)?, row.get_item(4)?, row.get_item(5)?))
    }
    PyTuple::new(py, output)
}

#[pyfunction]
fn delegation_interrupted(rows: &Obj<'_>, identity: &Dict<'_>) -> PyResult<bool> {
    if rows.len()? != 3 {
        return Ok(false);
    }
    for (i, t) in
        ["PROGRAM_STARTED", "PROGRAM_SANDBOX_STARTED", "PROGRAM_SANDBOX_RECORDED"].into_iter().enumerate()
    {
        let row = rows.get_item(i)?;
        if row.getattr("event_type")?.ne(t)? || !event(&row, i)? {
            return Ok(false);
        }
    }
    let start = data(&rows.get_item(0)?)?;
    let ran = data(&rows.get_item(1)?)?;
    let returned = data(&rows.get_item(2)?)?;
    Ok(bound(&start, identity)?
        && get(&start, "name")?.eq("run_tool_program")?
        && integer(&get(&ran, "round")?, 0)?
        && integer(&get(&returned, "round")?, 0)?
        && sha(&get(&ran, "source_sha256")?)
        && sha(&get(&ran, "input_sha256")?)
        && sha(&get(&returned, "report_sha256")?))
}
fn integer(v: &Obj<'_>, n: usize) -> PyResult<bool> {
    Ok(v.is_exact_instance_of::<PyInt>() && v.eq(n)?)
}
#[pyfunction]
fn delegation_subcall<'p>(
    spec: &Obj<'p>,
    rows: &Obj<'p>,
    thread: &Obj<'p>,
    step: &Obj<'p>,
) -> PyResult<Option<(Obj<'p>, Dict<'p>, Obj<'p>)>> {
    let py = spec.py();
    let n = rows.len()?;
    if n < 5 || (n - 1) % 4 != 0 {
        return Ok(None);
    }
    for i in 3..n {
        if !event(&rows.get_item(i)?, i)? {
            return Ok(None);
        }
    }
    for i in 0..(n - 1) / 4 {
        for (j, kind) in [
            "PROGRAM_SANDBOX_STARTED",
            "PROGRAM_SANDBOX_RECORDED",
            "PROGRAM_SUBCALL_REQUESTED",
            "PROGRAM_SUBCALL_RECORDED",
        ]
        .into_iter()
        .enumerate()
        {
            let row = rows.get_item(1 + 4 * i + j)?;
            let payload = data(&row)?;
            if row.getattr("event_type")?.ne(kind)?
                || !integer(&get(&payload, if j < 2 { "round" } else { "index" })?, i)?
            {
                return Ok(None);
            }
            if j == 2 {
                let id = dict!(py,"thread"=>thread,"index"=>i);
                if get(&payload, "call_id")?.ne(format!("program:{}", canonical(&id)?))? {
                    return Ok(None);
                }
            }
            if j == 3 && !sha(&get(&payload, "receipt_sha256")?) {
                return Ok(None);
            }
        }
    }
    let last = data(&rows.get_item(-2)?)?;
    let index = last.get_item("index")?;
    let name = get(&last, "name")?;
    if !spec.getattr("grant")?.getattr("capability_ids")?.contains(&name)?
        || !get(&last, "arguments")?.is_instance_of::<PyDict>()
    {
        return Ok(None);
    }
    let slot = py
        .import("eva.adapters.postgres.tool_program_actions")?
        .getattr("ToolProgramActions")?
        .call_method1("_substep", (step, &index))?;
    let source = spec.getattr("source")?;
    let map = binding(&source, &namespace(spec)?)?;
    map.set_item("step_index", &slot)?;
    map.set_item("action_call_id", last.get_item("call_id")?)?;
    map.set_item("action_name", &name)?;
    map.set_item("action_arguments", last.get_item("arguments")?)?;
    let op = identify(py)?.call1((source, name, &map, slot))?;
    Ok(Some((op, map, index)))
}
#[pyfunction]
fn delegation_refusal<'p>(
    rows: &Obj<'p>,
    events: &Obj<'p>,
    binding: &Dict<'p>,
    index: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let py = events.py();
    if events.len()? != 3 {
        return Ok(None);
    }
    for (i, t) in ["TOOL_REQUEST_ADMITTED", "TOOL_PREPARED", "RECOVERY_FAILED"].into_iter().enumerate() {
        let row = events.get_item(i)?;
        if row.getattr("event_type")?.ne(t)? || !event(&row, i)? {
            return Ok(None);
        }
    }
    let at = events.get_item(1)?.getattr("occurred_at")?;
    let end = events.get_item(2)?.getattr("occurred_at")?;
    if !rows.get_item(-2)?.getattr("occurred_at")?.le(&at)?
        || !at.le(&end)?
        || !end.le(rows.get_item(-1)?.getattr("occurred_at")?)?
        || !bound(&data(&events.get_item(0)?)?, binding)?
        || get(&data(&events.get_item(2)?)?, "error_fingerprint")?.ne(digest(
            PyString::new(py, "_DigitalBudgetExceeded: background dispatch budget exhausted").as_any(),
        )?)?
    {
        return Ok(None);
    }
    Ok(Some(py.import(NOTICE)?.call_method1("step_limit_notice", (index,))?))
}
#[pyfunction]
fn delegation_services<'p>(spec: &Obj<'p>) -> PyResult<(Obj<'p>, Dict<'p>, Vec<String>)> {
    let py = spec.py();
    let source = spec.getattr("source")?;
    let grant = spec.getattr("grant")?;
    let namespace = namespace(spec)?;
    let map = binding(&source, &namespace)?;
    let identify = identify(py)?;
    let mut ids = Vec::new();
    for name in grant.getattr("capability_ids")?.try_iter()? {
        ids.push(format!("tool:{}", identify.call1((&source, name?, &map, 0))?))
    }
    for i in 1..grant.getattr("maximum_tool_calls")?.extract::<usize>()? {
        ids.push(format!("tool:{}", identify.call1((&source, "use_connector_tool", &map, i))?))
    }
    Ok((namespace, map, ids))
}
#[pyfunction]
fn delegation_observations(spec: &Obj<'_>, rows: &Obj<'_>, binding: &Dict<'_>) -> PyResult<Option<String>> {
    let py = spec.py();
    let source = spec.getattr("source")?;
    let grant = spec.getattr("grant")?;
    let maximum = grant.getattr("maximum_tool_calls")?.extract::<usize>()?;
    if rows.len()? == 0 || rows.len()? > maximum {
        return Ok(None);
    }
    let identify = identify(py)?;
    let mut seen = HashSet::new();
    let (mut positive, mut failures, mut conflicts) = (0, false, false);
    for row in rows.try_iter()? {
        let row = row?;
        let admitted = data(&row)?;
        if !valid_hash(&row, "payload", "payload_sha256")?
            || !valid_hash(&row, "reply", "digest")?
            || !admitted.is_instance_of::<PyDict>()
            || !bound(&admitted, binding)?
        {
            return Ok(None);
        }
        let name = get(&admitted, "action_name")?;
        let slot = admitted.call_method1("get", ("step_index", 0))?;
        if !grant.getattr("capability_ids")?.contains(&name)?
            || !slot.is_exact_instance_of::<PyInt>()
            || slot.lt(0)?
            || slot.ge(maximum)?
            || !seen.insert(slot.extract::<usize>()?)
            || row
                .getattr("thread_id")?
                .ne(format!("tool:{}", identify.call1((&source, name, binding, slot))?))?
        {
            return Ok(None);
        }
        if row.getattr("event_type")?.eq("STATE_VERIFICATION_CONFLICT")? {
            conflicts = true;
            continue;
        }
        let result = get(&row.getattr("reply")?, "data")?;
        if !result.is_instance_of::<PyDict>() {
            continue;
        }
        let proof = get(&result, "proof")?;
        if !proof.is_instance_of::<PyDict>() {
            continue;
        }
        let evidence = get(&proof, "evidence")?;
        if !evidence.is_instance_of::<PyDict>() {
            continue;
        }
        let origin = get(&evidence, "source")?;
        if !matches!(
            origin.extract::<String>().as_deref(),
            Ok("home_assistant_api_response" | "mcp_gateway_invocation_response" | "mcp_gateway_read")
        ) {
            continue;
        }
        let observed = get(&evidence, "observation")?;
        if origin.ne("home_assistant_api_response")?
            && get(&evidence, "observation_sha256")?.ne(canonical(&observed)?)?
        {
            return Ok(None);
        }
        let case = py.import(LEARNING)?.call_method1("service_case", (observed,))?;
        if !case.is_none() {
            if case.getattr("negative")?.is_truthy()? {
                failures = true
            } else {
                positive += 1
            }
        }
    }
    if conflicts {
        return Ok(Some(
            "Bij het teruglezen kon ik de verwachte uitkomst niet bevestigen. De opdracht staat nog open."
                .into(),
        ));
    }
    if failures {
        return Ok(Some(
            "Ik heb de terugmeldingen nagekeken. Een dienst meldde een fout. De opdracht staat nog open."
                .into(),
        ));
    }
    if positive == 0 {
        return Ok(None);
    }
    let count = if positive == 1 {
        "één positieve terugmelding".into()
    } else {
        format!("{positive} positieve terugmeldingen")
    };
    Ok(Some(format!("Ik heb {count} van de gebruikte diensten teruggelezen. Voor de opdracht als geheel ontbreekt nog de eindcontrole.")))
}
register!(
    delegation_read,
    delegation_resumable,
    delegation_proofs,
    delegation_history_keys,
    delegation_slots,
    delegation_interrupted,
    delegation_subcall,
    delegation_refusal,
    delegation_services,
    delegation_observations
);

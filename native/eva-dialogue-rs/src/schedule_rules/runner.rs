//! Durable owner scheduler. Separate passes deliberately release the SQL
//! transaction before browser or connector observation. Recheck every binding
//! under the original lock, including the reserved work identity after restart.
use super::*;
use crate::scheduling::{schedule_annotate, schedule_expired, schedule_next, schedule_receipt};
use pyo3::exceptions::PyLookupError;
const WORK: &str = "eva.adapters.postgres.scheduled_work";
const INACTIVE: &str = "De privékoppeling is niet meer geldig.";
const MISSING: &str = "De vorige stap is niet meer beschikbaar.";
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        schedule_chain,
        schedule_cancel,
        schedule_finish_stop,
        schedule_related,
        schedule_pick,
        schedule_apply_watch,
        schedule_launch,
        schedule_ready,
        schedule_replay
    )
}

fn login_error(py: Python<'_>, msg: &str) -> PyResult<PyErr> {
    Ok(custom(&py.import(LOGIN)?.getattr("UnverifiedLogin")?, msg))
}

#[pyfunction]
fn schedule_replay(retained: &Dict<'_>, incoming: &Dict<'_>) -> PyResult<()> {
    let modern = retained.contains("return_binding")?;
    let filtered = |source: &Dict<'_>| -> PyResult<Py<PyDict>> {
        let d = source.copy()?;
        for key in ["watch_pin", "login", "website", "single_dashboard_summary", "return_binding"] {
            if key != "return_binding" || !modern {
                d.call_method1("pop", (key, source.py().None()))?;
            }
        }
        Ok(d.unbind())
    };
    let py = retained.py();
    if !filtered(retained)?.bind(py).as_any().eq(filtered(incoming)?)? {
        if incoming.contains("after_login")? || incoming.contains("website_url")? {
            return Err(login_error(py, "This login already has a continuation")?);
        }
        return Err(fail("scheduled work changed during replay"));
    }
    Ok(())
}

#[pyfunction]
fn schedule_ready(scheduler: &Obj<'_>, conn: &Obj<'_>, data: &Dict<'_>, explicit: bool) -> PyResult<bool> {
    let py = scheduler.py();
    // A pin can be acquired only outside the transaction. Every save invokes
    // this check again; one fresh authorization covers the entire request.
    for (field, required, message) in [
        ("website_url", "website", "Website authority changed"),
        ("after_login", "login", "Private owner grant changed"),
        ("watch", "watch_pin", "watch authority changed"),
    ] {
        if data.contains(field)? {
            if !scheduler.call_method1("_series_current", (data,))?.is_truthy()? {
                return Err(if field == "watch" { fail(message) } else { login_error(py, message)? });
            }
            if !data.contains(required)? {
                return Ok(false);
            }
        }
    }
    if data.contains("after_work_id")? || data.contains("after_schedule_id")? {
        if join::schedule_resolve(scheduler, conn, data)?.get_item("state")?.eq("blocked")? {
            return Err(fail("the selected predecessor cannot supply a successful result"));
        }
        if !explicit
            && py
                .import(JOIN)?
                .call_method1("single_dashboard_summary", (scheduler, conn, data))?
                .is_truthy()?
        {
            data.set_item("single_dashboard_summary", true)?;
        }
    }
    if get(data, "operation")?.eq("resume")? {
        let previous = scheduler.call_method1("_load_work", (get(data, "work_id")?, data))?;
        let state = previous.getattr("state")?;
        if !(state.eq("failed")?
            || state.eq("ambiguous")?
            || state.eq("needs_help")?
            || state.eq("stopped")?
            || (get(data, "wait_for_stop")?.is_truthy()?
                && !previous.getattr("stop_requested_at")?.is_none()))
        {
            return Err(fail("only stopped or failed work can be scheduled for resumption"));
        }
    } else if scheduler.getattr("service")?.getattr("digital_profile")?.is_none() {
        return Err(fail("digital work is unavailable"));
    }
    Ok(true)
}

struct Lane<'p> {
    py: Python<'p>,
    scheduler: Obj<'p>,
    conn: Obj<'p>,
    scope: Obj<'p>,
    service: Obj<'p>,
}
impl<'p> Lane<'p> {
    fn open(scheduler: &Obj<'p>, conn: &Obj<'p>) -> PyResult<Self> {
        Ok(Self {
            py: scheduler.py(),
            scheduler: scheduler.clone(),
            conn: conn.clone(),
            scope: scheduler.getattr("scope")?,
            service: scheduler.getattr("service")?,
        })
    }
    fn now(&self) -> PyResult<Obj<'p>> {
        self.service.call_method0("now")
    }
    fn block(&self, row: &Obj<'p>, reason: &str) -> PyResult<String> {
        self.scheduler.call_method1("_block_dependency", (&self.conn, row, reason))?.extract()
    }
    fn active(&self, request: &Dict<'p>) -> PyResult<bool> {
        Ok(!self.scheduler.call_method1("_expired", (&self.conn,))?.is_truthy()?
            && self.scheduler.call_method1("original_owner", (request,))?.is_truthy()?)
    }
    fn transition(
        &self,
        row: &Obj<'p>,
        key: &str,
        event: &str,
        phase: &str,
        status: &str,
        time: &Obj<'p>,
        data: &Dict<'p>,
        operation: Option<&Obj<'p>>,
        deadline: Option<&Obj<'p>>,
    ) -> PyResult<()> {
        let id = row.getattr("thread_id")?;
        let options = fields!(self.py,"thread_id"=>&id,"expected_revision"=>row.getattr("revision")?,
            "checkpoint_id"=>format!("{}:{key}",id.str()?),"phase"=>phase,"status"=>status,
            "event_type"=>event,"occurred_at"=>time,"data"=>data);
        if let Some(value) = operation {
            options.set_item("operation_id", value)?;
        }
        if let Some(value) = deadline {
            options.set_item("deadline", value)?;
        }
        self.py.import(WORK)?.call_method(
            "transition_timeline_thread",
            (&self.conn, &self.scope),
            Some(&options),
        )?;
        Ok(())
    }
    fn progress(&self, row: &Obj<'p>, request: &Dict<'p>) -> PyResult<Obj<'p>> {
        self.py
            .import(WATCH)?
            .call_method1("progress", (&self.conn, &self.scope, row, request))?
            .get_item("watch_state")
    }
    fn expire(
        &self,
        row: &Obj<'p>,
        request: &Dict<'p>,
        reservation: Option<(&Dict<'p>, &Obj<'p>)>,
    ) -> PyResult<bool> {
        let now = self.now()?;
        let cursor = reservation.map_or(&now, |(_, ts)| ts);
        let deadline = row.getattr("deadline")?;
        let Some(record) = schedule_expired(&deadline, request, cursor, &now)? else {
            return Ok(false);
        };
        let mut previous = row.clone();
        let mut operation = row.getattr("operation_id")?;
        if let Some((reserved, _)) = reservation {
            match self.scheduler.call_method1("_load_work", (&operation, request)) {
                Ok(_) => return Ok(false),
                Err(e)
                    if e.is_instance(self.py, &self.py.import(WORK)?.getattr("DelegatedWorkNotFound")?) =>
                {
                    ()
                }
                Err(e) => return Err(e),
            }
            operation = reserved.as_any().get_item("prior_id")?;
            previous = self.py.import("types")?.call_method(
                "SimpleNamespace",
                (),
                Some(&fields!(self.py,
                "thread_id"=>row.getattr("thread_id")?,"revision"=>row.getattr("revision")?.sub(1)?)),
            )?;
        }
        let data = fields!(self.py,"catch_up"=>record);
        let event = if request.contains("watch")? {
            data.set_item("watch_state", self.progress(&previous, request)?)?;
            "SCHEDULED_WORK_WATCH_CHECKED"
        } else {
            "SCHEDULED_WORK_SKIPPED"
        };
        let next = schedule_next(&deadline, &get(request, "repeat_minutes")?, cursor, None)?;
        self.transition(
            row,
            &format!("skipped:{}", row.getattr("revision")?.str()?),
            event,
            "scheduled",
            "active",
            &now,
            &data,
            Some(&operation),
            Some(&next),
        )?;
        Ok(true)
    }
    fn dependency(&self, row: &Obj<'p>, request: &Dict<'p>, wait_at: Option<&Obj<'p>>) -> PyResult<Obj<'p>> {
        let check = || -> PyResult<Obj<'p>> {
            if let Some(at) = wait_at {
                if get(request, "wait_for_stop")?.is_truthy()? {
                    let item =
                        self.scheduler.call_method1("_load_work", (get(request, "work_id")?, request))?;
                    let state = item.getattr("state")?;
                    if state.eq("admitted")?
                        || state.eq("call_started")?
                        || (!item.getattr("lease_owner")?.is_none()
                            && !item.getattr("lease_expires_at")?.is_none()
                            && item.getattr("lease_expires_at")?.gt(at)?)
                    {
                        return Ok(fields!(self.py,"state"=>"waiting").into_any());
                    }
                }
            }
            work::schedule_cycle(&self.scheduler, &self.conn, request, &row.getattr("operation_id")?)
        };
        match check() {
            Err(e)
                if e.is_instance_of::<PyValueError>(self.py)
                    || e.is_instance_of::<PyLookupError>(self.py)
                    || e.is_instance(self.py, &self.py.import(WORK)?.getattr("DelegatedWorkStoreError")?) =>
            {
                Ok(fields!(self.py,"state"=>"blocked","reason"=>MISSING).into_any())
            }
            result => result,
        }
    }
    fn reserve(
        &self,
        row: &Obj<'p>,
        request: &Dict<'p>,
        dependency: &Obj<'p>,
        now: &Obj<'p>,
        watch: Option<&Dict<'p>>,
    ) -> PyResult<()> {
        let py = self.py;
        let repeat = get(request, "repeat_minutes")?.is_truthy()?;
        let id = row.getattr("thread_id")?.extract::<String>()?;
        let rev = row.getattr("revision")?.extract::<i64>()?;
        let prior = row.getattr("operation_id")?;
        let operation = if repeat || py.import(JOIN)?.call_method1("bound", (request,))?.is_truthy()? {
            let key = if repeat { format!("{id}:cycle:{}", rev + 1) } else { id };
            let turn = self.scheduler.call_method1("_restore_turn", (request,))?;
            let identity = self.service.call_method1("admission_identity", (turn, key))?;
            PyString::new(py, &format!("work:eva-chat:{}", identity.str()?)).into_any()
        } else {
            prior.clone()
        };
        let deadline = row.getattr("deadline")?;
        let data = schedule_receipt(&deadline, request, now)?;
        data.set_item(
            "admission_time",
            now.call_method0("isoformat")?.call_method1("replace", ("+00:00", "Z"))?,
        )?;
        if let Some(proof) = watch {
            data.set_item("watch_state", proof)?;
        }
        if repeat {
            data.set_item("prior_id", prior)?;
        } else {
            let task = self.scheduler.call_method1("_task_with_result", (request, dependency))?;
            if py.import(JOIN)?.call_method1("group", (request,))?.is_truthy()? {
                data.set_item("joined_task_sha256", checksum(&task.call_method0("strip")?)?)?;
            } else {
                data.set_item("task", task)?;
            }
        }
        self.transition(
            row,
            &format!("launching:{rev}"),
            "SCHEDULED_WORK_LAUNCH_RESERVED",
            "launching",
            "active",
            now,
            &data,
            Some(&operation),
            Some(&deadline),
        )
    }
}

#[pyfunction]
fn schedule_pick<'p>(
    scheduler: &Obj<'p>,
    conn: &Obj<'p>,
    rows: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let lane = Lane::open(scheduler, conn)?;
    let py = scheduler.py();
    let status = |value: &str| Ok(PyString::new(py, value).into_any());
    if rows.is_truthy()? && scheduler.call_method1("_expired", (conn,))?.is_truthy()? {
        return status(&lane.block(&rows.get_item(0)?, INACTIVE)?);
    }
    for row in rows.try_iter()? {
        let row = row?;
        let value = scheduler.call_method1(
            "_verified_request",
            (row.getattr("request_payload")?, row.getattr("request_digest")?),
        )?;
        let request = value.cast::<PyDict>()?;
        if !scheduler.call_method1("original_owner", (request,))?.is_truthy()? {
            return status(&lane.block(&row, "De oorspronkelijke privékoppeling is gewijzigd.")?);
        }
        let mut baseline = None;
        let mut revision = row.getattr("revision")?.extract::<i64>()?;
        if row.getattr("phase")?.eq("scheduled")? {
            let dep = lane.dependency(&row, request, Some(now))?;
            let state = dep.get_item("state")?;
            if state.eq("waiting")? {
                continue;
            }
            if state.eq("blocked")? {
                py.import(SITE)?.call_method1("stop", (scheduler, &row, request))?;
                return status(&lane.block(&row, &dep.get_item("reason")?.extract::<String>()?)?);
            }
            if request.contains("website")?
                && py.import(SITE)?.call_method1("waiting", (scheduler, &row, request))?.is_truthy()?
            {
                continue;
            }
            if lane.expire(&row, request, None)? {
                return status("skipped");
            }
            if request.contains("watch")? {
                if !row.getattr("status")?.eq("active")? {
                    return status("idle");
                }
                baseline = Some(lane.progress(&row, request)?.get_item("sha256")?);
            } else if request.contains("website")? {
                baseline = Some(py.import(LOGIN)?.getattr("UNMEASURED")?);
            } else {
                lane.reserve(&row, request, &dep, now, None)?;
            }
            revision += 1;
        }
        return Ok((row, value, baseline, revision).into_pyobject(py)?.into_any());
    }
    status("idle")
}

#[pyfunction]
fn schedule_apply_watch<'p>(
    scheduler: &Obj<'p>,
    conn: &Obj<'p>,
    row: &Obj<'p>,
    original: &Obj<'p>,
    request: &Dict<'p>,
    baseline: &Obj<'p>,
    check: &Obj<'p>,
    observed: &Obj<'p>,
) -> PyResult<Option<String>> {
    let lane = Lane::open(scheduler, conn)?;
    let py = lane.py;
    let status = |s: &str| Ok(Some(s.to_owned()));
    if row.is_none() {
        return status("idle");
    }
    if row.getattr("phase")?.eq("cancelled")? {
        return status("cancelled");
    }
    if !row.getattr("phase")?.eq("scheduled")? || !row.getattr("status")?.eq("active")? {
        return status("idle");
    }
    for key in ["revision", "deadline", "operation_id"] {
        if !row.getattr(key)?.eq(original.getattr(key)?)? {
            return status("idle");
        }
    }
    let deadline = row.getattr("deadline")?;
    if deadline.gt(lane.now()?)? {
        return status("idle");
    }
    if !lane.active(request)? {
        return status(&lane.block(row, INACTIVE)?);
    }
    if !scheduler.call_method1("_request", (conn, row.getattr("thread_id")?))?.eq(request)? {
        return Err(fail("watch source changed during observation"));
    }
    let dep = lane.dependency(row, request, None)?;
    let state = dep.get_item("state")?;
    if state.eq("waiting")? {
        return status("idle");
    }
    if state.eq("blocked")? {
        return status(&lane.block(row, &dep.get_item("reason")?.extract::<String>()?)?);
    }
    let now = lane.now()?;
    if lane.expire(row, request, None)? {
        return status("skipped");
    }
    if request.contains("website")? {
        let site = py.import(SITE)?;
        let watch = request.contains("watch")?;
        if check.eq("blocked")?
            || (!observed.is_none()
                && !site.call_method1("confirm", (scheduler, row, request))?.is_truthy()?)
            || (!watch && observed.is_none())
        {
            return status(&lane.block(
                row,
                &site.call_method1("interrupted", (scheduler, row, request))?.extract::<String>()?,
            )?);
        }
        if !watch {
            lane.reserve(row, request, &dep, &now, None)?;
            return Ok(None);
        }
    }
    let watch = work::schedule_watch_state(request, baseline, observed, &now)?;
    if get(&watch, "status")?.eq("changed")? {
        lane.reserve(row, request, &dep, &now, Some(&watch))?;
        return Ok(None);
    }
    let next = schedule_next(&deadline, &get(request, "repeat_minutes")?, &now, None)?;
    let data = schedule_receipt(&deadline, request, &now)?;
    data.set_item("watch_state", watch)?;
    lane.transition(
        row,
        &format!("watch:{}", row.getattr("revision")?.str()?),
        "SCHEDULED_WORK_WATCH_CHECKED",
        "scheduled",
        "active",
        &now,
        &data,
        Some(&row.getattr("operation_id")?),
        Some(&next),
    )?;
    status(if observed.is_none() { "watch_unavailable" } else { "unchanged" })
}

// The returned work ID must be the one reserved before the transaction ended.
// A provider recovery and its checkpoint are always committed together.
impl<'p> Lane<'p> {
    fn dispatch(
        &self,
        row: &Obj<'p>,
        request: &Dict<'p>,
        reserved: &Dict<'p>,
        repeat: bool,
    ) -> PyResult<Option<Obj<'p>>> {
        let py = self.py;
        let s = &self.scheduler;
        let thread = row.getattr("thread_id")?;
        let mut task = reserved.call_method1("get", ("task", get(request, "task")?))?;
        let joins = py.import(JOIN)?;
        if joins.call_method1("bound", (request,))?.is_truthy()? {
            task = joins.call_method1("recover", (s, &self.conn, row, request, reserved))?;
        }
        let admitted = parse(&reserved.as_any().get_item("admission_time")?)?;
        if repeat {
            let prior =
                work::schedule_cycle(s, &self.conn, request, &reserved.as_any().get_item("prior_id")?)?;
            let state = prior.get_item("state")?;
            if !state.eq("ready")? && !state.eq("none")? {
                return Err(fail("the previous cycle or its authorization changed"));
            }
            if self.expire(row, request, Some((reserved, &admitted)))? {
                return Ok(None);
            }
            let text = s.call_method1("_task_with_result", (request, prior))?;
            let marker = py.import(SITE)?.getattr("session")?.getattr("MARKER")?.extract::<String>()?;
            task = schedule_annotate(text.cast::<PyString>()?, reserved, &marker)?.into_any();
        }
        let turn = s.call_method1("_restore_turn", (request,))?;
        if request.contains("provider_recovery")? {
            return Ok(Some(recovery::admit(s, &self.conn, request, &admitted)?));
        }
        let adapter = s.getattr("audience_adapter")?;
        if !adapter.is_none() {
            return Ok(Some(adapter.call_method1("dispatch", (request, turn, task, thread, admitted))?));
        }
        let key = if repeat {
            format!("{}:cycle:{}", thread.str()?, row.getattr("revision")?.str()?)
        } else {
            thread.extract()?
        };
        let op = request.as_any().get_item("operation")?;
        let options = fields!(py,"task"=>task,"work_id"=>get(request,"work_id")?,"request_key"=>key,"admission_time"=>admitted,
            "corrected_stop_resume"=>op.eq("resume")?&&get(request,"wait_for_stop")?.is(PyBool::new(py,true)));
        if repeat {
            options.set_item("recurring", true)?;
        }
        Ok(Some(self.service.call_method("_execute", (op, turn), Some(&options))?))
    }
    fn failed(&self, row: &Obj<'p>, request: &Dict<'p>, error: PyErr) -> PyResult<String> {
        let py = self.py;
        let api = py.import(WORK)?;
        if error.is_instance(py, &api.getattr("_ProviderRecoveryDeferred")?) {
            return Ok("waiting".into());
        }
        if !error.is_instance_of::<PyException>(py)
            || (request.contains("provider_recovery")?
                && error.is_instance(py, &py.import("sqlalchemy.exc")?.getattr("SQLAlchemyError")?))
        {
            return Err(error);
        }
        let cause = if error.is_instance(
            py,
            &py.import("eva.adapters.postgres.delegated_work")?.getattr("DelegatedWorkNotResumable")?,
        ) {
            Some("De taak is nog actief of al geslaagd; er is geen nieuwe poging gestart.".to_owned())
        } else if error.is_instance(py, &api.getattr("DelegatedWorkNotFound")?) {
            Some("Deze taak is niet meer beschikbaar voor hervatting.".to_owned())
        } else if error.is_instance(py, &py.import(JOIN)?.getattr("JoinUnavailable")?) {
            Some(error.value(py).str()?.extract::<String>()?)
        } else {
            None
        };
        let reason = py.import(SITE)?.call_method1("report_failure", (request, cause))?;
        let data = fields!(py,"error_type"=>error.value(py).get_type().getattr("__name__")?,"automatic_retry"=>false);
        if !reason.is_none() {
            data.set_item("reason", reason)?;
        }
        self.transition(
            row,
            "blocked",
            "SCHEDULED_WORK_BLOCKED",
            "blocked",
            "needs_help",
            &self.now()?,
            &data,
            None,
            None,
        )?;
        Ok("blocked".into())
    }
    fn checked_result(
        &self,
        row: &Obj<'p>,
        request: &Dict<'p>,
        result: &Obj<'p>,
    ) -> PyResult<Option<Obj<'p>>> {
        let py = self.py;
        let mut status = "invalid_dispatch_result".to_owned();
        let mut reason = "De geplande opdracht kon niet veilig worden gestart.".to_owned();
        if result.is_instance_of::<PyDict>() {
            let raw = get(result, "status")?;
            if raw.is_truthy()? {
                status = raw.str()?.extract()?;
            }
            let work = get(result, "work")?;
            if !matches!(status.as_str(), "not_resumable" | "not_found" | "source_unavailable")
                && work.is_instance_of::<PyDict>()
            {
                let id = get(&work, "work_id")?;
                if id.is_instance_of::<PyString>() && id.is_truthy()? {
                    return Ok(Some(work));
                }
            }
            let guidance = get(result, "guidance")?;
            if valid_text(&guidance, usize::MAX)? {
                reason = guidance.call_method0("strip")?.extract()?;
            }
        }
        let msg = py.import(SITE)?.call_method1("report_failure", (request, reason))?;
        let data = fields!(py,"reason"=>msg,"status"=>status,"automatic_retry"=>false);
        self.transition(
            row,
            "blocked",
            "SCHEDULED_WORK_BLOCKED",
            "blocked",
            "needs_help",
            &self.now()?,
            &data,
            None,
            None,
        )?;
        Ok(None)
    }
}

#[pyfunction]
fn schedule_launch<'p>(
    scheduler: &Obj<'p>,
    conn: &Obj<'p>,
    row: &Obj<'p>,
    revision: i64,
) -> PyResult<String> {
    let py = scheduler.py();
    let lane = Lane::open(scheduler, conn)?;
    let phase = row.getattr("phase")?;
    if !phase.eq("launching")? || !row.getattr("revision")?.eq(revision)? {
        return phase.extract();
    }
    let request =
        scheduler.call_method1("_request", (conn, row.getattr("thread_id")?))?.cast_into::<PyDict>()?;
    let request = &request;
    if !lane.active(request)? {
        return lane.block(row, INACTIVE);
    }
    let reserved = py
        .import(WATCH)?
        .call_method1("current_event", (conn, &lane.scope, row, "SCHEDULED_WORK_LAUNCH_RESERVED"))?
        .cast_into::<PyDict>()?;
    if request.contains("website")? {
        let site = py.import(SITE)?;
        if !site.call_method1("status", (scheduler, request))?.get_item("state")?.eq("none")?
            || !site
                .call_method("confirm", (scheduler, row, request), Some(&fields!(py,"launching"=>true)))?
                .is_truthy()?
        {
            return lane.block(
                row,
                &site.call_method1("interrupted", (scheduler, row, request))?.extract::<String>()?,
            );
        }
    }
    if request.contains("login")? {
        let login = py.import(LOGIN)?;
        if !login.call_method1("dependency", (scheduler, request))?.get_item("state")?.eq("none")? {
            return lane.block(row, &login.getattr("BLOCKED")?.extract::<String>()?);
        }
    }
    if request.contains("watch")? {
        let watch = reserved.as_any().get_item("watch_state")?;
        work::schedule_digest(&watch.get_item("sha256")?)?;
        if !watch.get_item("status")?.eq("changed")? {
            return Err(fail("watch launch without verified change"));
        }
    }
    let rule = get(request, "repeat_minutes")?;
    let repeat = rule.is_truthy()?;
    let result = match lane.dispatch(row, request, &reserved, repeat) {
        Ok(None) => return Ok("skipped".into()),
        Ok(Some(v)) => v,
        Err(e) => return lane.failed(row, request, e),
    };
    let work = match lane.checked_result(row, request, &result) {
        Ok(None) => return Ok("blocked".into()),
        Ok(Some(v)) => v,
        Err(e) => return lane.failed(row, request, e),
    };
    let id = work.get_item("work_id")?;
    if (repeat || py.import(JOIN)?.call_method1("bound", (request,))?.is_truthy()?)
        && !id.eq(row.getattr("operation_id")?)?
    {
        return Err(fail("reserved work identity differs"));
    }
    let finished = lane.now()?;
    let data = fields!(py,"work_id"=>&id);
    if repeat {
        let created = get(&work, "created_at")?;
        let next = schedule_next(
            &row.getattr("deadline")?,
            &rule,
            &finished,
            created.is_truthy()?.then_some(&created),
        )?;
        data.set_item("repeat_minutes", rule)?;
        if let Some(record) = reserved.get_item("catch_up")? {
            data.set_item("catch_up", record)?;
        }
        if request.contains("watch")? {
            data.set_item("watch_state", reserved.as_any().get_item("watch_state")?)?;
        }
        lane.transition(
            row,
            &format!("dispatched:{revision}"),
            "SCHEDULED_WORK_ADMITTED",
            "scheduled",
            "active",
            &finished,
            &data,
            Some(&id),
            Some(&next),
        )?;
    } else {
        if let Some(recovery) = request.get_item("provider_recovery")? {
            data.set_item("provider_recovery", recovery)?;
        }
        lane.transition(
            row,
            "dispatched",
            "SCHEDULED_WORK_ADMITTED",
            "dispatched",
            "completed",
            &finished,
            &data,
            Some(&id),
            None,
        )?;
    }
    Ok("dispatched".into())
}

fn links(request: &Obj<'_>, name: &str) -> PyResult<Vec<String>> {
    let raw = get(request, name)?;
    if raw.is_none() {
        return Ok(Vec::new());
    }
    if raw.is_instance_of::<PyList>() {
        return raw.extract();
    }
    Ok(vec![raw.extract()?])
}

#[pyfunction]
fn schedule_chain<'p>(
    scheduler: &Obj<'p>,
    conn: &Obj<'p>,
    rows: &Obj<'p>,
    root: &str,
) -> PyResult<Vec<String>> {
    use std::collections::{HashMap, HashSet};
    let lane = Lane::open(scheduler, conn)?;
    let py = lane.py;
    let mut by_id = HashMap::new();
    let mut after_schedule: HashMap<String, Vec<String>> = HashMap::new();
    let mut after_work: HashMap<String, Vec<String>> = HashMap::new();
    // Build both reverse indexes once. Only immutable request data can add
    // an edge. A shared predecessor does not make sibling schedules children.
    for row in rows.try_iter()? {
        let row = row?;
        let id = row.getattr("thread_id")?.extract::<String>()?;
        let request = scheduler.call_method1(
            "_verified_request",
            (row.getattr("request_payload")?, row.getattr("request_digest")?),
        )?;
        for key in links(&request, "after_schedule_id")? {
            after_schedule.entry(key).or_default().push(id.clone());
        }
        for key in links(&request, "after_work_id")? {
            after_work.entry(key).or_default().push(id.clone());
        }
        if get(&request, "operation")?.eq("resume")? {
            if let Some(key) = get(&request, "work_id")?.extract::<Option<String>>()? {
                after_work.entry(key).or_default().push(id.clone());
            }
        }
        by_id.insert(id, row);
    }
    if !by_id.contains_key(root) {
        return Ok(vec![]);
    }
    let mut pending = vec![root.to_owned()];
    let mut selected = HashSet::new();
    while let Some(key) = pending.pop() {
        if !selected.insert(key.clone()) {
            continue;
        }
        if let Some(children) = after_schedule.remove(&key) {
            pending.extend(children);
        }
        if let Some(id) = by_id[&key].getattr("operation_id")?.extract::<Option<String>>()? {
            if let Some(children) = after_work.remove(&id) {
                pending.extend(children);
            }
        }
    }
    let mut ordered: Vec<_> = selected.into_iter().collect();
    ordered.sort();
    for key in &ordered {
        let row = &by_id[key];
        let phase = row.getattr("phase")?;
        if phase.eq("cancelled")? || phase.eq("chain_stopped")? || phase.eq("stop_pending")? {
            continue;
        }
        let op = row.getattr("operation_id")?;
        let (phase, status) =
            if op.is_none() { ("cancelled", "completed") } else { ("stop_pending", "active") };
        let revision = row.getattr("revision")?.extract::<i64>()? + 1;
        let info = fields!(py,"root_schedule_id"=>root,"reason"=>"owner_cancelled_chain");
        lane.transition(
            row,
            &format!("chain-stop:{revision}"),
            "WORK_CHAIN_STOP_REQUESTED",
            phase,
            status,
            &lane.now()?,
            &info,
            Some(&op),
            None,
        )?;
    }
    Ok(ordered)
}

fn stop<'p>(lane: &Lane<'p>, id: &Obj<'p>, request: &Obj<'p>) -> PyResult<Obj<'p>> {
    match lane.scheduler.call_method1("_stop_work", (id, request)) {
        Ok(work) => work.getattr("state"),
        Err(e) if e.is_instance(lane.py, &lane.py.import(WORK)?.getattr("DelegatedWorkNotFound")?) => {
            Ok(PyString::new(lane.py, "unavailable").into_any())
        }
        Err(e) => Err(e),
    }
}
#[pyfunction]
fn schedule_finish_stop<'p>(scheduler: &Obj<'p>, conn: &Obj<'p>, row: &Obj<'p>) -> PyResult<()> {
    let lane = Lane::open(scheduler, conn)?;
    let request = scheduler.call_method1(
        "_verified_request",
        (row.getattr("request_payload")?, row.getattr("request_digest")?),
    )?;
    let id = row.getattr("operation_id")?;
    let state = stop(&lane, &id, &request)?;
    let revision = row.getattr("revision")?.extract::<i64>()? + 1;
    let body = fields!(lane.py,"work_id"=>&id,"work_state"=>state,"in_flight_effects_may_complete"=>true);
    lane.transition(
        row,
        &format!("chain-stopped:{revision}"),
        "WORK_CHAIN_STOP_RECORDED",
        "chain_stopped",
        "completed",
        &lane.now()?,
        &body,
        Some(&id),
        None,
    )
}

#[pyfunction]
fn schedule_cancel<'p>(
    scheduler: &Obj<'p>,
    conn: &Obj<'p>,
    row: &Obj<'p>,
) -> PyResult<(Dict<'p>, Option<Obj<'p>>)> {
    let py = scheduler.py();
    if row.is_none() {
        return Ok((fields!(py,"status"=>"not_found"), None));
    }
    let lane = Lane::open(scheduler, conn)?;
    let request = scheduler.call_method1(
        "_verified_request",
        (row.getattr("request_payload")?, row.getattr("request_digest")?),
    )?;
    let id = row.getattr("operation_id")?;
    let phase = row.getattr("phase")?;
    let out = fields!(py,"schedule_id"=>row.getattr("thread_id")?,"status"=>&phase);
    if phase.eq("scheduled")? || phase.eq("launching")? {
        py.import(SITE)?.call_method1("stop", (scheduler, row, &request))?;
        if !id.is_none() {
            if get(&request, "repeat_minutes")?.is_truthy()?
                || py.import(JOIN)?.call_method1("bound", (&request,))?.is_truthy()?
            {
                stop(&lane, &id, &request)?;
            }
            out.set_item("work_id", &id)?;
        }
        let body = fields!(py,"reason"=>"owner_cancelled");
        lane.transition(
            row,
            "cancelled",
            "WORK_SCHEDULE_CANCELLED",
            "cancelled",
            "completed",
            &lane.now()?,
            &body,
            Some(&id),
            None,
        )?;
        out.set_item("status", "cancelled")?;
        if request.contains("website_action")? || !id.is_none() {
            out.set_item("in_flight_effects_may_complete", true)?;
        }
    } else if phase.eq("dispatched")? && !id.is_none() {
        out.set_item("work_id", id)?;
        return Ok((out, Some(request)));
    }
    Ok((out, None))
}

#[pyfunction]
fn schedule_related<'p>(scheduler: &Obj<'p>, conn: &Obj<'p>, work_ids: &Obj<'p>) -> PyResult<Dict<'p>> {
    use std::collections::BTreeSet;
    let py = scheduler.py();
    if !work_ids.is_instance_of::<pyo3::types::PyTuple>() || !(1..=64).contains(&work_ids.len()?) {
        return Err(fail("related planning requires 1..64 work IDs"));
    }
    let mut works = BTreeSet::new();
    for item in work_ids.try_iter()? {
        let id = item?;
        if !id.is_instance_of::<PyString>() || !(1..=240).contains(&id.len()?) {
            return Err(fail("related planning work ID is invalid"));
        }
        works.insert(id.extract::<String>()?);
    }
    let selected = PyDict::new(py);
    let mut predecessors = BTreeSet::<String>::new();
    let mut limited = false;
    for round in 0..16 {
        let rows = scheduler.call_method1(
            "_related_rows",
            (conn, selected.keys(), PyList::new(py, works.iter())?, PyList::new(py, predecessors.iter())?),
        )?;
        if !rows.is_truthy()? {
            break;
        }
        for row in rows.try_iter()? {
            let row = row?;
            let req = scheduler.call_method1(
                "_verified_request",
                (row.getattr("request_payload")?, row.getattr("request_digest")?),
            )?;
            selected
                .set_item(row.getattr("thread_id")?, scheduler.call_method1("_view", (conn, &row, &req))?)?;
            let mut ids = Vec::new();
            if let Some(op) = row.getattr("operation_id")?.extract::<Option<String>>()? {
                ids.push(op);
            }
            ids.extend(links(&req, "after_work_id")?);
            if let Some(work) = get(&req, "work_id")?.extract::<Option<String>>()? {
                ids.push(work);
            }
            for id in ids {
                if works.len() < 128 {
                    works.insert(id);
                } else if !works.contains(&id) {
                    limited = true;
                }
            }
            predecessors.extend(links(&req, "after_schedule_id")?);
            if selected.len() >= 64 {
                break;
            }
        }
        if selected.len() >= 64 || round == 15 {
            limited = true;
            break;
        }
    }
    let mut missing = false;
    for id in predecessors {
        if !selected.contains(id)? {
            missing = true;
            break;
        }
    }
    Ok(fields!(py,"schedules"=>selected.values(),"linked_work_ids"=>PyList::new(py,works)?,
        "truncated"=>limited||missing,"missing_predecessors"=>missing))
}

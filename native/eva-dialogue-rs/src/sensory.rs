//! Bound passive events and private recall before spending a model call.
use super::{Obj, PyDict};
use pyo3::prelude::*;
use pyo3::types::{PyList, PyString};
const FREE: &str = "eva.application.free_will";

/// The full envelope is validated first. Each shorter non-full prefix is
/// monotone in encoded size: removing a fact removes at least one byte, and
/// increasing the omitted count adds at most one decimal digit.
#[pyfunction]
pub(super) fn fit_private_recall<'py>(
    py: Python<'py>,
    envelope: &Bound<'py, PyDict>,
    facts: &Bound<'py, PyList>,
    measure: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    let fits = || -> PyResult<bool> {
        // TASK_RUNTIME_VERSION=1 also permits the original bytes callback.
        let measured = measure.call1((envelope,))?;
        let size = if measured.is_instance_of::<pyo3::types::PyBytes>() {
            measured.len()?
        } else {
            measured.extract::<usize>()?
        };
        Ok(size <= 8192)
    };
    if fits()? {
        return Ok(envelope.clone().into_any());
    }
    envelope.set_item("truncated", true)?;
    let total = facts.len();
    let prefix = |n: usize| -> PyResult<()> {
        envelope.set_item("recalled_context", facts.get_slice(0, n))?;
        envelope.set_item("omitted_count", total - n)?;
        Ok(())
    };
    prefix(0)?;
    let mut high = total.saturating_sub(1);
    if !fits()? {
        let hash = envelope
            .get_item("recall_sha256")?
            .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("recall_sha256"))?;
        envelope.set_item("recall", kw!(py,"sha256"=>hash,"metadata_omitted"=>true))?;
        high = total;
    }
    let mut low = 0;
    while low < high {
        let mid = low + (high - low).div_ceil(2);
        prefix(mid)?;
        if fits()? {
            low = mid
        } else {
            high = mid - 1
        }
    }
    prefix(low)?;
    Ok(envelope.clone().into_any())
}

fn item<'py>(d: &Obj<'py>, key: &str) -> PyResult<Obj<'py>> {
    d.call_method1("get", (key,))
}

/// Project only the supplied history. Seeing earlier work never grants authority.
#[pyfunction]
pub(super) fn private_orientation_context<'py>(
    py: Python<'py>, event: &Obj<'py>, history: &Obj<'py>,
) -> PyResult<Option<Bound<'py, PyDict>>> {
    if !event.getattr("source")?.eq("initiative-review")?
        || !event.getattr("event_type")?.eq("private_opportunity_review")?
    {
        return Ok(None);
    }
    let payload = event.getattr("payload")?;
    let mut mode = "open_orientation";
    for (key, value) in [
        ("attention_origin", "chosen_attention"),
        ("native_completion_source", "source_followup"),
        ("pending_attention", "pending_attention"),
    ] {
        if item(&payload, key)?.is_instance_of::<PyDict>() {
            mode = value;
            break;
        }
    }
    let counts = PyDict::new(py);
    let pending = PyList::empty(py);
    for row in history.try_iter()? {
        let row = row?;
        if !row.is_instance_of::<PyDict>() { continue; }
        let id = item(&row, "intent_id")?;
        let phase = item(&row, "phase")?;
        if !id.is_instance_of::<PyString>() || !phase.is_instance_of::<PyString>() { continue; }
        let count = counts.get_item(&phase)?.map(|v| v.extract::<usize>()).transpose()?.unwrap_or(0);
        counts.set_item(&phase, count + 1)?;
        if !matches!(phase.extract::<String>()?.as_str(), "completed" | "initiative_completed"
            | "personal_stopped" | "release_ready" | "initiative_blocked") {
            pending.append(kw!(py, "intent_id"=>id, "title"=>item(&row, "title")?, "phase"=>phase))?;
        }
    }
    let view = kw!(py, "mode"=>mode, "visible_project_phase_counts"=>counts);
    if item(&payload, "review_cause")?.eq("private_draft_opportunity")? {
        view.set_item("private_draft_scope", concat!(
            "Kies zelf een bruikbare voorbereiding die je nu in één privéconcept kunt afmaken. ",
            "Geef bij initiative de concrete context mee in next_exploration. Laat een ander geen ",
            "werk opnieuw uitleggen. Herhaal geen eerder werk en hervat geen geblokkeerde ",
            "opdracht. Bewaar alleen een eigen voorstel zonder externe acties. Kies stilte zonder ",
            "nieuw initiatief als er niets zinvols ligt.",
        ))?;
    }
    view.set_item("visible_pending_projects", pending)?;
    view.set_item("phase_counts_do_not_prove_goal_completion", true)?;
    view.set_item("coverage", "supplied_bounded_history_not_all_goals_or_family_knowledge")?;
    view.set_item("history_selects_no_current_goal", true)?;
    view.set_item("is_execution_permission", false)?;
    Ok(Some(view))
}

fn protected(name: &str) -> bool {
    [
        "smoke", "rook", "gas", "co_", "water", "leak", "lek", "alarm", "doorbell", "bel",
    ]
    .iter()
    .any(|token| name.contains(token))
}

fn switch(payload: &Obj<'_>) -> PyResult<bool> {
    let id = item(payload, "entity_id")?;
    let Ok(entity) = id.cast::<PyString>() else {
        return Ok(false);
    };
    let name = entity.to_str()?;
    if matches!(name.split('.').next(), Some("light" | "switch")) {
        return Ok(true);
    }
    if !name.starts_with("binary_sensor.") || !item(payload, "camera_observation")?.is_none() {
        return Ok(false);
    }
    let lower = name.to_lowercase();
    if protected(&lower) {
        return Ok(false);
    }
    const CLASSES: [&str; 7] = [
        "motion",
        "occupancy",
        "presence",
        "connectivity",
        "update",
        "battery",
        "moving",
    ];
    if let Ok(class) = item(payload, "device_class")?.cast::<PyString>() {
        let c = class
            .to_str()?
            .trim_matches(|c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c));
        if !c.is_empty() {
            return Ok(CLASSES.contains(&c.to_lowercase().as_str()));
        }
    }
    Ok(CLASSES.iter().any(|k| lower.contains(k))
        || lower["binary_sensor.".len()..].split('_').any(|k| {
            matches!(
                k,
                "beweging" | "bewegingsmelder" | "bezetting" | "aanwezigheid"
            )
        }))
}

// Motion events use zoned timestamps. Keep camera, visitor and hazard
// notifications available even before their enrichment has arrived.
fn motion(event: &Obj<'_>, data: &Obj<'_>, old: &Obj<'_>, new: &Obj<'_>) -> PyResult<bool> {
    let entity = item(data, "entity_id")?;
    let Ok(id) = entity.cast::<PyString>() else {
        return Ok(false);
    };
    let name = id.to_str()?;
    if !name.starts_with("event.")
        || name.len() == 6
        || !event.getattr("source")?.eq("home_assistant")?
        || !item(data, "device_class")?.eq("motion")?
        || !item(data, "camera_observation")?.is_none()
        || protected(&name.to_lowercase())
    {
        return Ok(false);
    }
    let folded = id.call_method0("casefold")?.extract::<String>()?;
    if [
        "camera", "_cam_", ".cam_", "voordeur", ".door_", "_door_", "ring", "_ding", "person",
        "persoon", "visitor", "bezoek", "package", "pakket", "courier", "bezorger",
    ]
    .iter()
    .any(|s| folded.contains(s))
    {
        return Ok(false);
    }
    if ![old, new]
        .iter()
        .all(|v| v.is_instance_of::<PyString>() && v.contains("T").unwrap_or(false))
    {
        return Ok(false);
    }
    let parse = event
        .py()
        .import("datetime")?
        .getattr("datetime")?
        .getattr("fromisoformat")?;
    let (Ok(before), Ok(after)) = (parse.call1((old,)), parse.call1((new,))) else {
        return Ok(false);
    };
    Ok(!before.getattr("tzinfo")?.is_none()
        && !after.getattr("tzinfo")?.is_none()
        && before.lt(after)?)
}
const UNCHANGED: &str = "Ongewijzigde sensortoestand vraagt niet om aandacht.";
const ROUTINE: &str =
    "Gewone lamp-, schakelaar- of routinematige bewegingssensor vraagt niet om aandacht.";
fn classify(event: &Obj<'_>, kind: &Obj<'_>, payload: &Obj<'_>) -> PyResult<Option<&'static str>> {
    let on_off = |v: &Obj<'_>| -> PyResult<bool> {
        v.hash()?;
        Ok(v.eq("on")? || v.eq("off")?)
    };
    if kind.eq("observation_revalidated")? {
        return Ok(
            (switch(payload)? && on_off(&item(payload, "current_state")?)?).then_some(ROUTINE),
        );
    }
    let old = item(payload, "old_state")?;
    let new = item(payload, "new_state")?;
    if kind.eq("state_changed")?
        && old.is_instance_of::<PyString>()
        && old.is_truthy()?
        && old.eq(&new)?
    {
        return Ok(Some(UNCHANGED));
    }
    Ok(
        ((kind.eq("state_changed")? && motion(event, payload, &old, &new)?)
            || (switch(payload)? && (old.is_none() || on_off(&old)?) && on_off(&new)?))
        .then_some(ROUTINE),
    )
}
#[pyfunction]
pub(super) fn routine_decision<'py>(
    py: Python<'py>,
    event: &Obj<'py>,
) -> PyResult<Option<Obj<'py>>> {
    let api = py.import(FREE)?;
    let kind = event.getattr("event_type")?;
    let data = event.getattr("payload")?;
    let reason = if kind.eq("historical_observation_batch")? {
        let entries = item(&data, "historical_observations")?;
        let Ok(rows) = entries.cast::<PyList>() else {
            return Ok(None);
        };
        let mut last = None;
        for row in rows.iter() {
            if !row.is_instance_of::<PyDict>() {
                return Ok(None);
            }
            let typ = item(&row, "event_type")?;
            let payload = item(&row, "payload")?;
            if !typ.eq("state_changed")? || !payload.is_instance_of::<PyDict>() {
                return Ok(None);
            }
            let child = api.call_method1(
                "SensoryEvent",
                (
                    event.getattr("source")?,
                    event.getattr("source_event_id")?,
                    "state_changed",
                    event.getattr("occurred_at")?,
                    &payload,
                ),
            )?;
            last = classify(&child, &typ, &payload)?;
            if last.is_none() {
                return Ok(None);
            }
        }
        last
    } else {
        classify(event, &kind, &data)?
    };
    reason
        .map(|r| {
            api.call_method1(
                "FreeWillDecision",
                ("silence", r, 0, "eva:bounded-prefilter"),
            )
        })
        .transpose()
}

/// Preserve the existing ASCII-escaped digest of the *last* observed state.
/// A malformed trailing row must never silently select an older observation.
#[pyfunction]
pub(crate) fn state_key<'py>(
    py: Python<'py>,
    event: &Obj<'py>,
) -> PyResult<Option<(Obj<'py>, Obj<'py>)>> {
    let source = event.getattr("source")?;
    source.hash()?;
    if !(source.eq("home-assistant")? || source.eq("home_assistant")?) {
        return Ok(None);
    }
    let data = event.getattr("payload")?;
    let entity = item(&data, "entity_id")?;
    if !entity.is_instance_of::<PyString>() || !entity.call_method0("strip")?.is_truthy()? {
        return Ok(None);
    }
    let kind = event.getattr("event_type")?;
    let state = if kind.eq("observation_revalidated")? {
        item(&data, "current_state")?
    } else if kind.eq("state_changed")? {
        item(&data, "new_state")?
    } else if kind.eq("historical_observation_batch")? {
        let rows = item(&data, "historical_observations")?;
        if !rows.is_instance_of::<PyList>() || !rows.is_truthy()? {
            return Ok(None);
        }
        let last = rows.get_item(-1)?;
        if !last.is_instance_of::<PyDict>() {
            return Ok(None);
        }
        let payload = item(&last, "payload")?;
        if !payload.is_instance_of::<PyDict>() {
            return Ok(None);
        }
        item(&payload, "new_state")?
    } else {
        return Ok(None);
    };
    if !state.is_instance_of::<PyString>() || !state.is_truthy()? {
        return Ok(None);
    }
    let values = kw!(py,"entity_id"=>&entity,"state"=>state);
    let options = kw!(py,"sort_keys"=>true,"separators"=>(",",":"));
    let bytes = py
        .import("json")?
        .call_method("dumps", (values,), Some(&options))?
        .call_method1("encode", ("utf-8",))?;
    let digest = py
        .import("hashlib")?
        .call_method1("sha256", (bytes,))?
        .call_method0("hexdigest")?;
    Ok(Some((entity, digest)))
}

/// Grouped PostgreSQL rows retain datetime.isoformat() for their durable
/// identity. Normalize the explicit UTC suffix only when checking age.
#[pyfunction]
pub(super) fn stale_batch(
    py: Python<'_>,
    members: &Bound<'_, PyList>,
    cutoff: &Obj<'_>,
    parse: &Obj<'_>,
) -> PyResult<bool> {
    let mut known = false;
    for member in members.iter() {
        let Ok(row) = member.cast::<PyDict>() else {
            continue;
        };
        let Some(timestamp) = row.get_item("occurred_at")? else {
            continue;
        };
        if !timestamp.is_instance_of::<PyString>() {
            continue;
        }
        let text = timestamp.call_method1("removesuffix", ("+00:00",))?;
        let normalized = if text.eq(&timestamp)? {
            timestamp
        } else {
            text.add("Z")?
        };
        match parse.call1((normalized,)) {
            Ok(parsed) if !parsed.lt(cutoff)? => return Ok(false),
            Ok(_) => known = true,
            Err(e) if e.is_instance_of::<pyo3::exceptions::PyValueError>(py) => (),
            Err(e) => return Err(e),
        }
    }
    Ok(known)
}

use pyo3::types::{PySet, PyTuple};

type Rows<'p> = Bound<'p, PyList>;
type Key<'p> = Bound<'p, PyTuple>;

fn key<'p>(event: &Obj<'p>) -> PyResult<(Key<'p>, bool)> {
    let py = event.py();
    let payload = event.getattr("payload")?;
    let camera = item(&payload, "camera_observation")?;
    let source = event.getattr("source")?;
    if camera.is_instance_of::<PyDict>() {
        let device = item(&camera, "device_id")?;
        if device.is_truthy()? {
            return Ok(((source, "camera_evidence", device).into_pyobject(py)?, true));
        }
    }
    Ok((
        (source, "sensor_state", item(&payload, "entity_id")?).into_pyobject(py)?,
        false,
    ))
}

#[pyfunction]
pub(super) fn observation_key<'p>(event: &Obj<'p>) -> PyResult<Key<'p>> {
    Ok(key(event)?.0)
}

// Validate each member at its actual list nesting depth. Replacing the closing
// bracket with a comma and appending the singleton minus its opening bracket
// gives the exact wire length, including escaped and multi-byte characters.
struct Budget<'p> {
    measure: Obj<'p>,
    maximum: usize,
    used: usize,
}

impl<'p> Budget<'p> {
    fn new(codec: &Obj<'p>) -> PyResult<Self> {
        Ok(Self {
            measure: codec.getattr("canonical_json_size")?,
            maximum: codec.getattr("MAX_CONTRACT_BYTES")?.extract()?,
            used: 0,
        })
    }

    fn accepts(&mut self, member: &Obj<'p>) -> PyResult<bool> {
        let one = PyList::new(member.py(), [member])?;
        let n = self.measure.call1((one,))?.extract::<usize>()?;
        self.used += n - usize::from(self.used != 0);
        if self.used > self.maximum {
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "canonical payload exceeds {} bytes",
                self.maximum
            )));
        }
        Ok(self.used <= 6144)
    }
}

fn public<'p>(binding: &Obj<'p>, event: &Obj<'p>) -> PyResult<Obj<'p>> {
    binding
        .call_method1("observation_event", (event,))?
        .getattr("payload")?
        .get_item("observation")
}

/// A later sensor reset cannot erase camera evidence. Resolve same-time
/// conflicts across the whole SQL page before applying count and size limits.
#[pyfunction]
#[pyo3(signature=(events,binding,truncated_at=None))]
pub(super) fn observation_members<'p>(
    events: &Obj<'p>,
    binding: &Obj<'p>,
    truncated_at: Option<Obj<'p>>,
) -> PyResult<(Rows<'p>, Rows<'p>, Bound<'p, PySet>)> {
    let py = events.py();
    let codec = py.import("eva.contracts.canonical_json")?;
    let digest = codec.getattr("canonical_sha256")?;
    let latest = PyDict::new(py);
    let mut rows = Vec::new();
    for event in events.try_iter()? {
        let event = event?;
        let (key, camera) = key(&event)?;
        let mut normalized = None;
        if camera {
            let at = event.getattr("occurred_at")?;
            let value = public(binding, &event)?;
            let id = digest.call1((&value,))?;
            normalized = Some(value);
            let mut replace = true;
            let mut conflict = false;
            if let Some(previous) = latest.get_item(&key)? {
                let prior = previous.get_item(0)?;
                conflict = at.eq(&prior)? && id.ne(previous.get_item(1)?)?;
                replace = conflict || at.gt(prior)?;
            }
            if replace {
                let boundary = match &truncated_at {
                    Some(t) => at.le(t)?,
                    None => false,
                };
                latest.set_item(&key, (at, id, conflict || boundary))?;
            }
        }
        rows.push((event, key, normalized));
    }
    let selected = PyList::empty(py);
    let members = PyList::empty(py);
    let keys = PySet::empty(py)?;
    let mut budget = Budget::new(codec.as_any())?;
    let multiple = rows.len() > 1;
    let winners = crate::sensor_rules::household_winners(&rows, truncated_at.as_ref())?;
    for ((event, key, normalized), keep) in rows.into_iter().zip(winners) {
        if !keep { continue; }
        if keys.contains(&key)? {
            continue;
        }
        let value = if let Some(value) = normalized {
            if latest.as_any().get_item(&key)?.get_item(2)?.is_truthy()? {
                continue;
            }
            value
        } else {
            public(binding, &event)?
        };
        if multiple && (members.len() >= 16 || !budget.accepts(&value)?) {
            break;
        }
        keys.add(key)?;
        members.append(value)?;
        selected.append(event)?;
    }
    Ok((selected, members, keys))
}

#[pyfunction]
pub(super) fn observation_history<'p>(rows: &Obj<'p>) -> PyResult<(Rows<'p>, Rows<'p>)> {
    let py = rows.py();
    let codec = py.import("eva.contracts.canonical_json")?;
    let digest = codec.getattr("canonical_sha256")?;
    let mut budget = Budget::new(codec.as_any())?;
    let selected = PyList::empty(py);
    let members = PyList::empty(py);
    for row in rows.try_iter()? {
        let row = row?;
        let payload = row.get_item("payload")?;
        let stored = py
            .import("builtins")?
            .call_method1("bytes", (row.get_item("payload_sha256")?,))?
            .call_method0("hex")?;
        if digest.call1((&payload,))?.ne(stored)? {
            return Err(pyo3::exceptions::PyRuntimeError::new_err(
                "historical observation hash differs",
            ));
        }
        let data = payload.get_item("data")?;
        let member = data.cast::<PyDict>()?.copy()?;
        member.set_item(
            "occurred_at",
            row.get_item("occurred_at")?.call_method0("isoformat")?,
        )?;
        if !budget.accepts(member.as_any())? {
            break;
        }
        selected.append(row)?;
        members.append(member)?;
    }
    Ok((selected, members))
}

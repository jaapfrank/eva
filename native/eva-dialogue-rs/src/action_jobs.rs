//! Execute and recover bounded goals and multi-recipient deliveries.
//! The existing scoped stores own admission, idempotency and external effects.
use super::{
    actions::{unavailable, API},
    Obj,
};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString, PyTuple};
use std::collections::HashSet;

fn shape(value: &Obj<'_>, keys: &[&str]) -> PyResult<bool> {
    if !value.is_instance_of::<PyDict>() || value.len()? != keys.len() {
        return Ok(false);
    }
    for key in keys {
        if !value.contains(*key)? {
            return Ok(false);
        }
    }
    Ok(true)
}

fn valid(value: &Obj<'_>, limit: usize) -> PyResult<bool> {
    Ok(value.is_instance_of::<PyString>() && value.len()? <= limit && value.call_method0("strip")?.is_truthy()?)
}

fn request(turn: &Obj<'_>, triggers: &[&str]) -> PyResult<bool> {
    let text = turn.getattr("text")?.call_method0("casefold")?;
    let text: &str = text.extract()?;
    Ok(triggers.iter().any(|t| text.contains(t)))
}

fn recovered<'p>(
    turn: &Obj<'p>,
    id: &Obj<'p>,
    prefix: &str,
    action: &str,
    args: Bound<'p, PyDict>,
) -> PyResult<Obj<'p>> {
    let py = turn.py();
    let hash: String = py
        .import("hashlib")?
        .call_method1("sha256", (id.call_method0("encode")?,))?
        .call_method0("hexdigest")?
        .extract()?;
    let key = if prefix == "call:" { &hash[..24] } else { &hash[..32] };
    let api = py.import(API)?;
    api.call_method1("ConversationActionCall", (format!("{prefix}{key}"), api.getattr(action)?, args))
}

fn receipt<'p>(call: &Obj<'p>, state: &Obj<'p>, disposition: &str, reason: Option<&Obj<'p>>) -> PyResult<Obj<'p>> {
    let py = call.py();
    let spec = state.getattr("spec")?;
    let out = PyDict::new(py);
    out.set_item("contract", "EvaDurableGoalActionReceipt/v1")?;
    out.set_item("description", spec.getattr("description")?)?;
    out.set_item("goal_id", spec.getattr("goal_id")?)?;
    out.set_item("status", state.getattr("status")?)?;
    out.set_item("disposition", disposition)?;
    if let Some(reason) = reason {
        out.set_item("reason", reason)?;
    } else {
        out.set_item("delivery_recipient", spec.getattr("delivery_recipient")?)?;
        out.set_item("wake", spec.getattr("wake")?.call_method0("to_payload")?)?;
    }
    py.import(API)?.call_method1("ConversationActionReceipt", (call, out))
}

const PIVOT: [&str; 3] = ["instruction", "suitability_field", "unsuitable_value"];
const TEXT: [&str; 7] = [
    "description",
    "primary_instruction",
    "wake_resource",
    "wake_field",
    "wake_deadline",
    "wake_expected_value",
    "delivery_recipient",
];

pub(super) fn goal<'p>(host: &Obj<'p>, turn: &Obj<'p>, call: Option<&Obj<'p>>) -> PyResult<Obj<'p>> {
    let py = host.py();
    let provider = host.getattr("_durable_goal_provider")?;
    if provider.is_none() {
        return if call.is_some() {
            unavailable(py, "durable goal execution is unavailable")
        } else {
            Ok(py.None().into_bound(py))
        };
    }
    let owner = turn.getattr("principal_id")?;
    let Some(call) = call else {
        let store = host.call_method1("_durable_goal_store", (turn,))?;
        let id = host.call_method1("_durable_goal_id", (turn,))?;
        let state = store.call_method1("state", (&id, owner))?;
        if state.is_none() {
            return Ok(state);
        }
        let spec = state.getattr("spec")?;
        let wake = spec.getattr("wake")?.call_method0("to_payload")?;
        let args = PyDict::new(py);
        for key in TEXT {
            let value = match key.strip_prefix("wake_") {
                Some(field) => wake.get_item(field)?,
                None => spec.getattr(key)?,
            };
            args.set_item(key, value)?;
        }
        let instruction = spec.getattr("pivot_instruction")?;
        if instruction.is_none() {
            args.set_item("pivot", py.None())?;
        } else {
            let pivot = PyDict::new(py);
            pivot.set_item("instruction", instruction)?;
            for k in &PIVOT[1..] {
                pivot.set_item(*k, spec.getattr(*k)?)?;
            }
            args.set_item("pivot", pivot)?;
        }
        let restored = recovered(turn, &id, "call:", "_DURABLE_GOAL_ACTION", args)?;
        return receipt(&restored, &state, "already_scheduled", None);
    };
    let args = call.getattr("arguments")?;
    if !args.contains("pivot")? || args.len()? != TEXT.len() + 1 {
        return unavailable(py, "durable goal fields differ");
    }
    for k in TEXT {
        if !args.contains(k)? {
            return unavailable(py, "durable goal fields differ");
        }
    }
    for k in TEXT {
        if !valid(&args.get_item(k)?, 2000)? {
            return unavailable(py, "durable goal text fields are invalid");
        }
    }
    let pivot = args.get_item("pivot")?;
    if !pivot.is_none() {
        if !shape(&pivot, &PIVOT)? {
            return unavailable(py, "durable goal pivot is incomplete");
        }
        for k in PIVOT {
            if !valid(&pivot.get_item(k)?, usize::MAX)? {
                return unavailable(py, "durable goal pivot is incomplete");
            }
        }
    }
    let optional = |key: &str| if pivot.is_none() { Ok(py.None().into_bound(py)) } else { pivot.get_item(key) };
    let stamp = args.get_item("wake_deadline")?.call_method1("replace", ("Z", "+00:00"))?;
    let dates = py.import("datetime")?;
    let deadline = match dates.getattr("datetime")?.call_method1("fromisoformat", (stamp,)) {
        Err(err) if err.is_instance_of::<pyo3::exceptions::PyValueError>(py) => {
            return unavailable(py, "durable goal deadline is invalid")
        }
        result => result?,
    };
    if !request(turn, &["zodra", "wanneer", "wacht", "als"])? {
        return unavailable(py, "durable goal requires an explicit wake condition");
    }
    let recipient = args.get_item("delivery_recipient")?;
    if !host.getattr("_durable_goal_recipients")?.contains(&recipient)? {
        return unavailable(py, "durable goal recipient is not configured");
    }
    let now = host.call_method1("_timestamp", (turn,))?;
    if deadline.le(&now)? || deadline.gt(now.add(dates.call_method1("timedelta", (7,))?)?)? {
        return unavailable(py, "durable goal deadline is outside 1 second..7 days");
    }
    let types = py.import("eva.application.durable_goals")?;
    let wake = types.call_method1(
        "GoalWakeCondition",
        (
            provider,
            args.get_item("wake_resource")?,
            args.get_item("wake_field")?,
            args.get_item("wake_expected_value")?,
            deadline,
        ),
    )?;
    let id = host.call_method1("_durable_goal_id", (turn,))?;
    let spec = types.call_method1(
        "DurableGoalSpec",
        (
            &id,
            &owner,
            args.get_item("description")?,
            args.get_item("primary_instruction")?,
            optional("instruction")?,
            optional("suitability_field")?,
            optional("unsuitable_value")?,
            recipient,
            wake,
            now,
        ),
    )?;
    let store = host.call_method1("_durable_goal_store", (turn,))?;
    store.call_method1("admit", (&spec,))?;
    store.call_method1("schedule_wake", (&spec,))?;
    let state = store.call_method1("state", (id, owner))?;
    if state.is_none() {
        return unavailable(py, "durable goal was not persisted");
    }
    receipt(call, &state, "scheduled", None)
}

pub(super) fn cancel<'p>(host: &Obj<'p>, turn: &Obj<'p>, call: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = host.py();
    if host.getattr("_durable_goal_provider")?.is_none() {
        return unavailable(py, "durable goal cancellation is unavailable");
    }
    let args = call.getattr("arguments")?;
    if !shape(&args, &["reason"])? {
        return unavailable(py, "durable goal cancellation fields differ");
    }
    let reason = args.get_item("reason")?;
    if !valid(&reason, 240)? {
        return unavailable(py, "durable goal cancellation reason is invalid");
    }
    if !request(turn, &["annuleer", "stop", "hoeft niet"])? {
        return unavailable(py, "durable goal cancellation was not explicit");
    }
    let reason = reason.call_method0("strip")?;
    let store = host.call_method1("_durable_goal_store", (turn,))?;
    let kw = PyDict::new(py);
    kw.set_item("observed_before", host.call_method1("_timestamp", (turn,))?)?;
    kw.set_item("limit", 32)?;
    let owner = turn.getattr("principal_id")?;
    let mut owned = Vec::new();
    for row in store.call_method("waiting", (), Some(&kw))?.try_iter()? {
        let goal = row?;
        if goal.getattr("owner_id")?.eq(&owner)? {
            owned.push(goal);
        }
    }
    let [goal] = owned.as_slice() else {
        return unavailable(py, "durable goal cancellation requires exactly one active goal");
    };
    let id = goal.getattr("goal_id")?;
    store.call_method1("cancel", (&id, &owner, &reason, host.call_method1("_timestamp", (turn,))?))?;
    let state = store.call_method1("state", (id, owner))?;
    if state.is_none() {
        return unavailable(py, "cancelled durable goal disappeared");
    }
    receipt(call, &state, "cancelled", Some(&reason))
}

pub(super) fn fanout<'p>(host: &Obj<'p>, turn: &Obj<'p>, call: Option<&Obj<'p>>) -> PyResult<Obj<'p>> {
    let py = host.py();
    let sink = host.getattr("_fanout_delivery")?;
    if sink.is_none() {
        return if call.is_some() {
            unavailable(py, "fan-out delivery is unavailable")
        } else {
            Ok(py.None().into_bound(py))
        };
    }
    let api = py.import(API)?;
    let types = py.import("eva.application.delivery")?;
    let kw = PyDict::new(py);
    for key in ["tenant_id", "installation_id"] {
        kw.set_item(key, turn.getattr(key)?)?;
    }
    let store = || api.call_method("PostgresFanoutDeliveryStore", (host.getattr("_engine")?,), Some(&kw));
    let owner = turn.getattr("principal_id")?;
    let id = host.call_method1("_fanout_operation_id", (turn,))?;
    let (store, delivery) = if let Some(call) = call {
        let args = call.getattr("arguments")?;
        if !shape(&args, &["message", "recipients"])? {
            return unavailable(py, "fan-out delivery has wrong fields");
        }
        let message = args.get_item("message")?;
        let values = args.get_item("recipients")?;
        let invalid = "fan-out delivery arguments are invalid";
        let Ok(items) = values.cast::<PyList>() else {
            return unavailable(py, invalid);
        };
        if !valid(&message, 4096)? || !(1..=8).contains(&items.len()) {
            return unavailable(py, invalid);
        }
        let mut names = Vec::new();
        for entry in items.iter() {
            if !valid(&entry, 160)? {
                return unavailable(py, invalid);
            }
            names.push(entry.call_method0("strip")?);
        }
        let unique: HashSet<String> = names.iter().map(|x| x.extract()).collect::<PyResult<_>>()?;
        if unique.len() != names.len() {
            return unavailable(py, "fan-out delivery recipients are duplicated");
        }
        let text = turn.getattr("text")?.call_method0("casefold")?;
        let mut explicit = names.len() >= 2 && request(turn, &["stuur", "bezorg", "lever"])?;
        for name in &names {
            explicit &= text.contains(name.call_method0("casefold")?)?;
        }
        if !explicit {
            return unavailable(py, "fan-out delivery requires an explicit multi-recipient request");
        }
        let delivery = types.call_method1(
            "FanoutDeliveryRequest",
            (
                &id,
                owner,
                message.call_method0("strip")?,
                PyTuple::new(py, names)?,
                host.call_method1("_timestamp", (turn,))?,
            ),
        )?;
        (store()?, delivery)
    } else {
        let store = store()?;
        let query = PyDict::new(py);
        query.set_item("operation_id", &id)?;
        query.set_item("requested_by", owner)?;
        let delivery = store.call_method("find", (), Some(&query))?;
        if delivery.is_none() {
            return Ok(delivery);
        }
        (store, delivery)
    };
    let run = types.call_method1("FanoutDeliveryWorker", (store, sink))?.call_method1("run", (&delivery,))?;
    let result = py.import("asyncio")?.call_method1("run", (run,))?;
    let call = match call {
        Some(call) => call.clone(),
        None => {
            let args = PyDict::new(py);
            args.set_item("message", delivery.getattr("message")?)?;
            args.set_item("recipients", delivery.getattr("recipients")?.cast::<PyTuple>()?.to_list())?;
            recovered(turn, &id, "fanout-call:", "_FANOUT_DELIVERY_ACTION", args)?
        }
    };
    let out = PyDict::new(py);
    out.set_item("contract", "EvaConversationActionReceipt/v1")?;
    out.set_item("durable", true)?;
    out.call_method1("update", (result.call_method0("to_payload")?,))?;
    api.call_method1("ConversationActionReceipt", (call, out))
}

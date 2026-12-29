//! Restore approved local reads under the actual request ceiling. Estimates
//! can only nominate candidates. The original, full admission check decides.
use crate::working_context::{call_id, plan};
use crate::Obj;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyTuple};
use std::collections::HashSet;

type Tuple<'py> = Bound<'py, PyTuple>;

fn latest<'py>(body: &Obj<'py>) -> PyResult<Bound<'py, PyList>> {
    let input = body.get_item("input")?.cast_into::<PyList>()?;
    Ok(input.get_slice(input.len().saturating_sub(2), input.len()))
}

#[pyfunction]
#[pyo3(signature=(adapter, receipts, prior, completed, prompt, instructions, tools, compact_history=false))]
pub(crate) fn retain_working_reads<'py>(
    adapter: &Obj<'py>,
    receipts: &Tuple<'py>,
    prior: &Tuple<'py>,
    completed: &Obj<'py>,
    prompt: &Obj<'py>,
    instructions: &Obj<'py>,
    tools: &Obj<'py>,
    compact_history: bool,
) -> PyResult<Tuple<'py>> {
    let py = receipts.py();
    let budget = adapter.getattr("_resource_budget")?;
    if budget.is_none() {
        return Ok(prior.clone());
    }
    let api = py.import("eva.adapters.model.pydantic_conversation")?;
    let canonical = api.getattr("canonical_json_bytes")?;
    let mut plan = plan(adapter, receipts, prior, completed, &canonical)?;
    if plan.ordered.is_empty() {
        return Ok(prior.clone());
    }
    let request = PyDict::new(py);
    request.set_item("prompt", prompt)?;
    request.set_item("instructions", instructions)?;
    request.set_item("tools", tools)?;
    request.set_item("completed_action", completed)?;
    let body = |actions: &Tuple<'py>| {
        request.set_item("prior_actions", actions)?;
        adapter.call_method("_phase_admission_body", (), Some(&request))
    };
    let baseline = body(prior)?;
    let current = latest(&baseline)?;
    let tokenizer = api.call_method0("_input_tokenizer")?;
    let count = api.getattr("ordinary_length")?;
    let tokens = |value: &Obj<'py>| -> PyResult<u64> {
        let wire = canonical
            .call1((value,))?
            .call_method1("decode", ("utf-8",))?;
        count.call1((&tokenizer, wire))?.extract()
    };
    let ceiling = budget.getattr("max_input_tokens")?.extract::<i64>()?.max(0) as u64;
    let framing = api
        .getattr("_INPUT_FRAMING_RESERVE_TOKENS")?
        .extract::<u64>()?;
    let mut available = ceiling
        .saturating_sub(framing)
        .saturating_sub(tokens(&baseline)?);
    drop(baseline);

    let mut accepted = Vec::new();
    // A saved plan already carries the findings. In scoped archive mode
    // restore only the newest fitting historical read for continuity. Keep
    // authored document material and post-checkpoint observations eligible.
    let mut restored_history = false;
    for at in plan.ordered {
        let historical = compact_history && plan.historical.contains(&at);
        if historical && restored_history {
            continue;
        }
        let receipt = receipts.get_item(at)?;
        let (args, output) = match plan.pairs.remove(&at) {
            Some(pair) => pair,
            None => adapter
                .call_method1("_input_pair", (&receipt, true))?
                .extract()?,
        };
        let pair = PyList::empty(py);
        crate::receipt_input::append_pair(&pair, &receipt, args, output, &canonical)?;
        let cost = tokens(pair.as_any())?;
        if cost <= available {
            accepted.push(at);
            restored_history |= historical;
            available -= cost;
        }
    }
    drop(plan.pairs);
    if accepted.is_empty() {
        return Ok(prior.clone());
    }
    // Compute membership once. Rebuild only the ordered tuple when a full
    // envelope turns out larger than its individual estimates.
    let mut included: HashSet<_> = accepted.iter().copied().collect();
    let mut eligible = Vec::new();
    for (i, receipt) in receipts
        .iter()
        .enumerate()
        .take(receipts.len().saturating_sub(1))
    {
        let selected = plan.selected.contains(&call_id(&receipt)?);
        if selected || included.contains(&i) {
            eligible.push((i, selected, receipt));
        }
    }
    let kwargs = PyDict::new(py);
    kwargs.set_item("autonomous", false)?;
    let exceeded = api.getattr("ConversationModelInputBudgetExceeded")?;
    while let Some(last) = accepted.pop() {
        let mut actions = Vec::with_capacity(eligible.len());
        for (i, selected, receipt) in &eligible {
            if *selected || included.contains(i) {
                actions.push(receipt);
            }
        }
        let actions = PyTuple::new(py, actions)?;
        let candidate = body(&actions)?;
        if !latest(&candidate)?.eq(&current)? {
            return Ok(prior.clone());
        }
        match adapter.call_method("_admit_request", (candidate,), Some(&kwargs)) {
            Ok(_) => return Ok(actions),
            Err(error) if error.value(py).is_instance(&exceeded)? => {
                included.remove(&last);
            }
            Err(error) => return Err(error),
        }
    }
    Ok(prior.clone())
}

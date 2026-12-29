//! Verified bindings cache identities only. Recompile every command from the current utterance.
use super::relevance::separator;
use pyo3::{
    prelude::*,
    types::{PyBool, PyDict, PyList, PyString},
};
mod readings;
use readings::*;
type Obj<'p> = Bound<'p, PyAny>;
type Dict<'p> = Bound<'p, PyDict>;
const FACT: &str = "read_local_fact";
const STATUS: &str = "read_status";
const CLIMATE: &str = "read_climate";
const LIVE: &str = "eva_source_live_";
const MULTI: &str = "eva_source_live_multi_";
const SAVED: &str = "eva_saved_";

fn get<'p>(d: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    if let Ok(dict) = d.cast::<PyDict>() {
        return Ok(dict.get_item(key)?.unwrap_or_else(|| d.py().None().into_bound(d.py())));
    }
    d.call_method1("get", (key,))
}
fn rows<'p>(d: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    d.call_method1("get", (key, PyList::empty(d.py())))
}
fn string<'a>(v: &'a Obj<'_>) -> &'a str {
    v.extract::<&str>().unwrap_or_default()
}
fn binary(id: &str) -> bool {
    id.starts_with("light.") || id.starts_with("switch.")
}
fn binary_query(s: &str) -> bool {
    s.starts_with("staat ") && (s.ends_with(" aan") || s.ends_with(" uit"))
}
fn available(row: &Obj) -> PyResult<bool> {
    let s = get(row, "state")?;
    Ok(!s.is_none() && !s.eq("")? && !s.eq("unknown")? && !s.eq("unavailable")?)
}
fn api(py: Python<'_>) -> PyResult<Obj<'_>> {
    Ok(py.import("eva.providers.learned_controls")?.into_any())
}
fn measurement(label: &str, attrs: &Obj, unit: &Obj) -> PyResult<String> {
    learned_label(label, &get(attrs, "device_class")?, unit)
}
fn same_sensor(id: &str, label: &str, words: &Words) -> bool {
    id.starts_with("sensor.") && words.contains("temperatuur") && sensor_terms(terms(label)) == sensor_terms(words.clone())
}
fn exact(label: &str, subject: &str) -> bool {
    let l = label.to_lowercase();
    l.strip_prefix("de ").or_else(|| l.strip_prefix("het ")).unwrap_or(&l) == subject
}
fn identity<'p>(api: &Obj<'p>, raw: &str, id: &str, attrs: &Obj<'p>, unit: &Obj<'p>) -> PyResult<Obj<'p>> {
    if id.starts_with("sensor.") {
        api.call_method1("_digest", ((raw, unit, get(attrs, "device_class")?),))
    } else {
        api.call_method1("_digest", ((raw,),))
    }
}

fn learned_intent<'p>(turn: &Obj<'p>, fact: bool) -> PyResult<Option<Obj<'p>>> {
    let py = turn.py();
    if !py.import("os")?.call_method1("getenv", ("EVA_MODEL_PROVIDER_DIRECTORY",))?.is_truthy()? {
        return Ok(None);
    }
    let principal = turn.getattr("principal_id")?;
    if !principal.is_truthy()?
        || !turn.getattr("audience")?.getattr("kind")?.eq("private_person")?
        || !turn.getattr("audience")?.getattr("principal_id")?.eq(&principal)?
        || principal.eq("guest-room-visitor")?
        || turn.getattr("conversation_id")?.extract::<&str>()?.starts_with("household:guest:")
    {
        return Ok(None);
    }
    for key in [
        "media_context",
        "media_context_sha256",
        "reply_context",
        "reply_context_sha256",
        "project_id",
        "observation_binding",
    ] {
        if turn.hasattr(key)? && !turn.getattr(key)?.is_none() {
            return Ok(None);
        }
    }
    let api = api(py)?;
    let text = api.call_method1("current_utterance", (turn.getattr("text")?,))?;
    if !text.is_truthy()? || text.len()? > 160 || !api.call_method1("light_request", (&text,))?.is_none() {
        return Ok(None);
    }
    let (kind, key) = if fact {
        ("fact", py.import("eva.providers.local_fact_route")?.call_method1("question_key", (&text,))?)
    } else {
        let command = api.call_method1("control_intent", (&text,))?;
        if command.is_truthy()? {
            return Ok(Some(command));
        }
        ("read", api.call_method1("reading_intent", (&text,))?)
    };
    if !key.is_truthy()? {
        return Ok(None);
    }
    Ok(Some((kind, key, py.None()).into_pyobject(py)?.into_any()))
}

fn arguments<'p>(intent: &Obj<'p>, target: &Obj, op: &str) -> PyResult<Option<Dict<'p>>> {
    let py = intent.py();
    let args = PyDict::new(py);
    let kind = intent.get_item(0)?;
    let operation = if kind.eq("fact")? {
        if op != FACT || !py.import("eva.providers.local_fact_route")?.getattr("TARGETS")?.contains(target)? {
            return Ok(None);
        }
        FACT
    } else {
        let Some((domain, key)) = string(target).split_once('.') else {
            return Ok(None);
        };
        if !(1..=105).contains(&key.len())
            || !key.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_')
        {
            return Ok(None);
        }
        let value = intent.get_item(2)?;
        match (string(&kind), domain) {
            ("read", "climate" | "sensor") if op == CLIMATE => CLIMATE,
            ("read", "light" | "switch" | "sensor" | "binary_sensor") if op == STATUS => STATUS,
            ("on" | "off", "light") => {
                args.set_item("state", kind)?;
                "control_lights"
            }
            ("temperature", "climate") => {
                args.set_item("temperature_c", value)?;
                "set_climate"
            }
            ("dim" | "percent", "light") if value.is_truthy()? => {
                args.set_item("state", "on")?;
                args.set_item("brightness_pct", value)?;
                "control_lights"
            }
            ("pause", "media_player") => {
                args.set_item("media_action", "pause")?;
                "control_media"
            }
            ("volume" | "percent", "media_player") => {
                args.set_item("media_action", "volume_set")?;
                args.set_item("volume_pct", value)?;
                "control_media"
            }
            _ => return Ok(None),
        }
    };
    args.set_item("operation", operation)?;
    args.set_item("target", target)?;
    Ok(Some(args))
}

fn live(turn: &Obj) -> PyResult<bool> {
    let id = turn.getattr("conversation_id")?;
    Ok(turn.py().import("eva.application.voice_context")?.call_method0("current_voice_context")?.is_none()
        && !id.call_method1("startswith", (("household:", "telegram:-"),))?.is_truthy()?)
}

fn bound<'p>(turn: &Obj<'p>, endpoint: &Obj<'p>, name: &Obj<'p>) -> PyResult<Option<(Obj<'p>, Obj<'p>, Obj<'p>)>> {
    let api = api(turn.py())?;
    for fact in [false, true] {
        let Some(intent) = learned_intent(turn, fact)? else { continue };
        let item = api.call_method1("_entry", (turn, endpoint, &intent))?;
        if !item.is_truthy()? {
            if intent.get_item(0)?.eq("read")? {
                continue;
            }
            return Ok(None);
        }
        if !get(&item, "label")?.is_instance_of::<PyString>() {
            return Ok(None);
        }
        let op = get(&item, "operation")?;
        let Some(args) = arguments(&intent, &get(&item, "target")?, string(&op))? else {
            return Ok(None);
        };
        if !op.eq(args.as_any().get_item("operation")?)? {
            return Ok(None);
        }
        let call = api.call_method1("_call", (turn, name, SAVED, &args, (&item, &args)))?;
        return Ok(Some((call, item, intent)));
    }
    Ok(None)
}

#[pyfunction]
fn learned_lookup<'p>(turn: &Obj<'p>, endpoint: &Obj<'p>, name: &Obj<'p>, live_catalog: bool) -> PyResult<Option<Obj<'p>>> {
    let Some((call, item, _)) = bound(turn, endpoint, name)? else {
        return Ok(None);
    };
    // Check both domains afresh, including namesakes added since learning.
    if live_catalog && item.get_item("operation")?.eq(STATUS)? && binary(string(&item.get_item("target")?)) && live(turn)? {
        return Ok(None);
    }
    Ok(Some(call))
}

fn individual(api: &Obj, id: &str, data: &Obj) -> PyResult<bool> {
    Ok(binary(id)
        && !data.contains("entity_id")?
        && (!id.starts_with("light.") || api.call_method1("is_individual_light", (id, data))?.is_truthy()?))
}

#[pyfunction]
fn learned_source<'p>(turn: &Obj<'p>, name: &Obj<'p>, catalog: &Obj<'p>) -> PyResult<Option<(Obj<'p>, Vec<Obj<'p>>)>> {
    if !live(turn)? {
        return Ok(None);
    }
    let py = turn.py();
    let api = api(py)?;
    if let Some(fact) = learned_intent(turn, true)? {
        let key = fact.get_item(1)?;
        let key = key.extract::<&str>()?;
        if key.ends_with(":current") || key.ends_with(":day") {
            let parts = key.split(':').collect::<Vec<_>>();
            let [kind, focus, _] = parts.as_slice() else {
                return Err(pyo3::exceptions::PyValueError::new_err("invalid fact key"));
            };
            let target = if *focus == "summary" { *kind } else { *focus };
            if let Some(args) = arguments(&fact, &target.into_pyobject(py)?.into_any(), FACT)? {
                return Ok(Some((api.call_method1("_call", (turn, name, "eva_source_", &args, (&args,)))?, vec![])));
            }
        }
    }
    let Some(intent) = learned_intent(turn, false)? else { return Ok(None) };
    if !intent.get_item(0)?.eq("read")? || !catalog.is_callable() {
        return Ok(None);
    }
    let subject = intent.get_item(1)?;
    let switch = binary_query(subject.extract()?);
    let mut words = learned_terms(subject.extract()?);
    if switch {
        words.remove("aan");
        words.remove("uit");
    }
    if words.iter().all(|w| matches!(w.as_str(), "temperatuur" | "sensor"))
        || words.contains("aan")
        || words.contains("uit")
    {
        return Ok(None);
    }
    let timeout = PyDict::new(py);
    timeout.set_item("timeout", 0.15)?;
    let data = if switch {
        catalog.call((("light", "switch"),), Some(&timeout))?
    } else {
        catalog.call(("sensor",), Some(&timeout))?
    };
    let Ok(data) = data.cast::<PyList>() else {
        return Ok(None);
    };
    let mut matches = vec![];
    for row in data.iter() {
        let attrs = get(&row, "attributes")?;
        if !attrs.is_truthy()? {
            continue;
        }
        let raw = get(&attrs, "friendly_name")?;
        let Ok(raw) = raw.extract::<&str>() else { continue };
        let label = measurement(raw, &attrs, &get(&attrs, "unit_of_measurement")?)?;
        if sensor_terms(terms(&label)) == words {
            matches.push(row);
        } else if !switch {
            if let Some(local) = local_label(&row, &attrs, &label, &words)? {
                let copy = row.cast::<PyDict>()?.copy()?;
                let attrs = attrs.cast::<PyDict>()?.copy()?;
                attrs.set_item("friendly_name", local)?;
                copy.set_item("attributes", attrs)?;
                matches.push(copy.into_any());
            }
        }
    }
    let temp = words.contains("temperatuur");
    let zone = matches.is_empty() && !switch && temp;
    if zone {
        words.remove("temperatuur");
        let zones = catalog.call(("climate",), Some(&timeout))?;
        let Ok(zones) = zones.cast::<PyList>() else {
            return Ok(None);
        };
        for row in zones.iter() {
            let raw = get(&row.get_item("attributes")?, "friendly_name")?;
            if let Ok(label) = raw.extract::<&str>() {
                if terms(label) == words {
                    matches.push(row)
                }
            }
        }
    }
    if matches.len() != 1 && !(switch && (2..=12).contains(&matches.len())) {
        return Ok(None);
    }
    let row = &matches[0];
    let attrs = row.get_item("attributes")?;
    let label = attrs.get_item("friendly_name")?;
    if matches.len() > 1 {
        // Account for unavailable namesakes too. This target can only be read.
        let text = label.extract::<&str>()?;
        if !(1..=60).contains(&text.chars().count()) || text.chars().any(|c| separator(c) && !matches!(c, '_' | ' ' | '-'))
        {
            return Ok(None);
        }
        let mut ids = Vec::new();
        for row in &matches {
            let id = row.get_item("entity_id")?.extract::<String>()?;
            let data = row.get_item("attributes")?;
            if !individual(&api, &id, &data)?
                || !data.get_item("friendly_name")?.call_method0("lower")?.eq(text.to_lowercase())?
            {
                return Ok(None);
            }
            ids.push(id)
        }
        ids.sort();
        let args = PyDict::new(py);
        args.set_item("operation", STATUS)?;
        args.set_item("target", label)?;
        return Ok(Some((api.call_method1("_call", (turn, name, MULTI, &args, (&args, ids)))?, matches)));
    }
    let target = get(row, "entity_id")?;
    let id = string(&target);
    let op = if !switch && temp { CLIMATE } else { STATUS };
    let Some(args) = arguments(&intent, &target, op)? else {
        return Ok(None);
    };
    let call = if zone {
        let unit = get(&attrs, "temperature_unit")?;
        if !id.starts_with("climate.")
            || !unit.eq("°C")?
            || !available(row)?
            || !py
                .import("re")?
                .call_method1("fullmatch", (r"-?\d{1,2}(?:\.\d+)?", get(&attrs, "current_temperature")?.str()?))?
                .is_truthy()?
        {
            return Ok(None);
        }
        api.call_method1("_call", (turn, name, LIVE, &args, (&args, label, unit)))?
    } else if switch {
        if !binary(id) || !matches!(string(&row.get_item("state")?), "on" | "off") || !individual(&api, id, &attrs)? {
            return Ok(None);
        }
        api.call_method1("_call", (turn, name, LIVE, &args, (&args, label)))?
    } else {
        let unit = get(&attrs, "unit_of_measurement")?;
        let class = get(&attrs, "device_class")?;
        if !unit.is_truthy()?
            || !class.is_truthy()?
            || !available(row)?
            || !id.starts_with("sensor.")
            || (temp && (!class.eq("temperature")? || unit.str()?.to_str()?.to_lowercase() != "°c"))
        {
            return Ok(None);
        }
        let prefix = if row.contains("measurement_name")? && !temp { LIVE } else { "eva_source_" };
        api.call_method1("_call", (turn, name, prefix, &args, (&args, label, unit, class)))?
    };
    Ok(Some((call, matches)))
}

fn single<'p>(out: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    let mut found = None;
    let mut count = 0;
    for key in ["entities", "climate_zones", "sensors", "outdoor_weather"] {
        for row in rows(out, key)?.try_iter()? {
            found = Some(row?);
            count += 1;
        }
    }
    for key in ["climate", "media_player"] {
        let item = get(out, key)?;
        if item.is_truthy()? {
            found = Some(item);
            count += 1;
        }
    }
    Ok(found.filter(|row| count == 1 && row.is_instance_of::<PyDict>()))
}
fn flagged(out: &Obj, keys: &[&str]) -> PyResult<bool> {
    for k in keys {
        if get(out, k)?.is_truthy()? {
            return Ok(true);
        }
    }
    Ok(false)
}
fn complete(out: &Obj) -> PyResult<bool> {
    Ok(get(out, "status")?.eq("verified")?
        && get(out, "completeness")?.eq("complete")?
        && !flagged(out, &["sources_unavailable", "unavailable_count", "sources_not_checked_count", "truncated"])?
        && out.call_method1("get", ("matched_count", 1))?.eq(1)?)
}

#[pyfunction]
fn learned_read(call: &Obj) -> PyResult<bool> {
    let op = get(&call.getattr("arguments")?, "operation")?;
    op.hash()?;
    Ok(matches!(string(&op), STATUS | CLIMATE | FACT))
}

#[pyfunction]
fn learned_result<'p>(receipt: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    let py = receipt.py();
    let call = receipt.getattr("call")?;
    let out = receipt.getattr("output")?;
    if learned_read(&call)? && !complete(&out)? {
        return Ok(None);
    }
    let args = call.getattr("arguments")?;
    if get(&args, "operation")?.eq(FACT)? {
        let answer = get(&out, "answer")?;
        if answer.is_instance_of::<PyString>() && answer.call_method0("strip")?.is_truthy()? {
            return Ok(Some(answer));
        }
    } else if get(&out, "status")?.eq("verified")? {
        if let Some(row) = single(&out)? {
            if get(&row, "entity_id")?.eq(get(&args, "target")?)? {
                return Ok(Some(api(py)?.call_method1("verified_device_reply", (args, row))?));
            }
        }
    } else if get(&out, "status")?.eq("effect_unconfirmed")? {
        return Ok(Some(PyString::new(py, "Ik heb de nieuwe stand nog niet kunnen bevestigen.").into_any()));
    }
    Ok(None)
}

fn unique<'p>(out: &Obj<'p>, subject: &str) -> PyResult<Option<Obj<'p>>> {
    if !get(out, "operation")?.eq(CLIMATE)? || !complete(out)? || flagged(out, &["climate_zones", "outdoor_weather"])? {
        return Ok(None);
    }
    let words = subject_words(subject);
    if !words.contains("temperatuur") || words.iter().all(|w| matches!(w.as_str(), "temperatuur" | "sensor")) {
        return Ok(None);
    }
    let mut found = None;
    for row in rows(out, "sensors")?.try_iter()? {
        let row = row?;
        if !row.is_instance_of::<PyDict>() {
            return Ok(None);
        }
        let unit = get(&row, "unit")?;
        if !get(&row, "device_class")?.eq("temperature")? || unit.str()?.to_str()?.to_lowercase() != "°c" {
            continue;
        }
        let raw = row.call_method1("get", ("name", ""))?.str()?;
        let label = measurement(raw.to_str()?, &row, &unit)?;
        if sensor_terms(terms(&label)) == sensor_terms(words.clone()) && found.replace(row).is_some() {
            return Ok(None);
        }
    }
    Ok(found)
}

fn attested(index: &Obj, reading: &Obj) -> PyResult<bool> {
    let py = index.py();
    if !index.getattr("call")?.getattr("name")?.eq("discover_tools")? || !learned_read(&reading.getattr("call")?)? {
        return Ok(false);
    }
    let out = index.getattr("output")?;
    let proof = get(&out, "proof")?;
    let yes = PyBool::new(py, true);
    if !proof.is_instance_of::<PyDict>()
        || !py.import("eva.application.tool_discovery")?.call_method1("catalog_receipt", (index,))?.is_truthy()?
        || !get(&out, "durable")?.is(yes)
    {
        return Ok(false);
    }
    let evidence = get(&proof, "evidence")?;
    if !evidence.is_instance_of::<PyDict>()
        || !get(&evidence, "source")?.eq("mcp_gateway_read")?
        || !py.import("eva.application.practice_skill")?.call_method1("is_read_evidence", (&evidence,))?.is_truthy()?
    {
        return Ok(false);
    }
    let observation = get(&evidence, "observation")?;
    if !observation.is_instance_of::<PyDict>()
        || !get(&observation, "ok")?.is(yes)
        || !observation.eq(get(&out, "result")?)?
    {
        return Ok(false);
    }
    for receipt in [index, reading] {
        let out = receipt.getattr("output")?;
        if get(&out, "action_admitted")?.is(PyBool::new(py, false))
            || get(&out, "external_state_verified")?.is(PyBool::new(py, false))
            || flagged(&out, &["verification_conflict", "recoverable_read_error"])?
            || py.import("eva.application.outcome_learning")?.call_method1("receipt_failures", (receipt,))?.is_truthy()?
        {
            return Ok(false);
        }
    }
    Ok(true)
}

fn read_matches(subject: &str, label: &str, id: &str, unit: &Obj, op: &str) -> PyResult<bool> {
    let words = subject_words(subject);
    let same = same_sensor(id, label, &words);
    if words.is_empty() || (!same && !learned_mentions(subject, label)) {
        return Ok(false);
    }
    let labels = terms(label);
    let mut extra = words.difference(&labels);
    if binary(id) || id.starts_with("binary_sensor.") {
        return Ok(binary_query(subject) && extra.all(|w| matches!(w.as_str(), "aan" | "uit")));
    }
    if subject.starts_with("staat ") || (!same && extra.any(|w| w != "temperatuur")) {
        return Ok(false);
    }
    Ok(if op == CLIMATE {
        words.contains("temperatuur")
    } else {
        !words.contains("temperatuur") || unit.str()?.to_str()?.to_lowercase() == "°c"
    })
}
type Binding<'p> = (Obj<'p>, Dict<'p>, Obj<'p>);
fn verified<'p>(turn: &Obj<'p>, receipts: &Obj<'p>, name: &Obj<'p>) -> PyResult<Option<Binding<'p>>> {
    let py = turn.py();
    let api = api(py)?;
    let len = receipts.len()?;
    if len == 0 {
        return Ok(None);
    }
    let receipt = receipts.get_item(len - 1)?;
    let call = receipt.getattr("call")?;
    let original = call.getattr("arguments")?;
    let operation = get(&original, "operation")?;
    let op = string(&operation);
    let Some(intent) = learned_intent(turn, op == FACT)? else { return Ok(None) };
    if !call.getattr("name")?.eq(name)? {
        return Ok(None);
    }
    let call_id = call.getattr("call_id")?;
    let out = receipt.getattr("output")?;
    if call_id.call_method1("startswith", (("eva_lights_", SAVED),))?.is_truthy()?
        || !get(&out, "status")?.eq("verified")?
    {
        return Ok(None);
    }
    for i in 0..len - 1 {
        let prev = receipts.get_item(i)?;
        if (!prev.getattr("call")?.getattr("name")?.eq(name)?
            || !get(&prev.getattr("output")?, "action_admitted")?.is(PyBool::new(py, false)))
            && (len != 2 || !attested(&prev, &receipt)?)
        {
            return Ok(None);
        }
    }
    if op == FACT {
        let target = get(&original, "target")?;
        let Some(item) = arguments(&intent, &target, op)? else {
            return Ok(None);
        };
        let Some(answer) = learned_result(&receipt)? else {
            return Ok(None);
        };
        item.set_item("label", api.call_method1("_digest", (target,))?)?;
        return Ok(Some((intent, item, answer)));
    }
    let read = intent.get_item(0)?.eq("read")?;
    let subject = intent.get_item(1)?.extract::<String>()?;
    let mut row = single(&out)?;
    if row.as_ref().is_none_or(|r| r.cast::<PyDict>().is_ok_and(|d| d.is_empty())) && read && op == CLIMATE {
        row = unique(&out, &subject)?;
    }
    let Some(row) = row else { return Ok(None) };
    let target = get(&row, "entity_id")?;
    let id = string(&target);
    let Some(expected) = arguments(&intent, &target, op)? else {
        return Ok(None);
    };
    if !get(&original, "target")?.is_truthy()? {
        return Ok(None);
    }
    let raw = get(&row, "name")?;
    let raw = if raw.is_truthy()? { raw.str()?.extract::<String>()? } else { id.to_owned() };
    let label = api.call_method1("device_label", (&raw, id))?.extract::<String>()?;
    let args = PyDict::new(py);
    for (k, v) in original.cast::<PyDict>()?.iter() {
        if !v.is_none() {
            args.set_item(k, v)?
        }
    }
    let unit = get(&row, "unit")?;
    if read {
        let label = measurement(&label, &row, &unit)?;
        if !complete(&out)? || !read_matches(&subject, &label, id, &unit, op)? {
            return Ok(None);
        }
        if let Some(domain) = args.get_item("domain")? {
            if !domain.eq(id.split('.').next().unwrap_or_default())? {
                return Ok(None);
            }
            args.del_item("domain")?;
        }
    } else {
        if !exact(&label, &subject) {
            return Ok(None);
        }
        if let Some(value) = args.get_item("temperature_c")? {
            if value.str()?.as_any().eq(get(&expected, "temperature_c")?.str()?)? {
                args.set_item("temperature_c", expected.as_any().get_item("temperature_c")?)?;
            }
        }
    }
    args.set_item("target", id)?;
    if !expected.eq(&args)? {
        return Ok(None);
    }
    let answer = api.call_method1("verified_device_reply", (expected, &row))?;
    if !answer.is_truthy()? {
        return Ok(None);
    }
    let item = PyDict::new(py);
    item.set_item("operation", operation)?;
    item.set_item("target", id)?;
    item.set_item("label", identity(&api, &raw, id, &row, &unit)?)?;
    Ok(Some((intent, item, answer)))
}

fn counts(receipt: &Obj) -> PyResult<Option<String>> {
    let data = receipt.getattr("output")?;
    let label = get(&receipt.getattr("call")?.getattr("arguments")?, "target")?;
    let Ok(label) = label.extract::<&str>() else {
        return Ok(None);
    };
    let known = rows(&data, "entities")?;
    let unknown = rows(&data, "sources_unavailable")?;
    let total = known.len()? + unknown.len()?;
    if !get(&data, "operation")?.eq(STATUS)?
        || !matches!(string(&get(&data, "status")?), "verified" | "partial")
        || known.len()? == 0
        || !(2..=12).contains(&total)
        || !get(&data, "matched_count")?.eq(total)?
        || !get(&data, "unknown_count")?.eq(unknown.len()?)?
    {
        return Ok(None);
    }
    let folded = label.to_lowercase();
    let mut on = 0usize;
    for row in known.try_iter()? {
        let row = row?;
        if get(&row, "name")?.str()?.to_str()?.to_lowercase() != folded {
            return Ok(None);
        }
        match string(&get(&row, "state")?) {
            "on" => on += 1,
            "off" => {}
            _ => return Ok(None),
        }
    }
    for raw in unknown.try_iter()? {
        if raw?.str()?.to_str()?.to_lowercase() != folded {
            return Ok(None);
        }
    }
    if known.len()? == 1 && unknown.len()? == 1 {
        let state = if on == 1 { "aan" } else { "uit" };
        return Ok(Some(format!("Ik zie {label} dubbel. Eén bron meldt {state}, de andere is onbereikbaar.")));
    }
    let parts = [(on, "aan"), (known.len()? - on, "uit"), (unknown.len()?, "onbereikbaar")]
        .into_iter()
        .filter(|(n, _)| *n > 0)
        .map(|(n, s)| format!("{n} {s}"))
        .collect::<Vec<_>>();
    Ok(Some(format!("Ik zie {label} {total} keer. {}.", parts.join(", "))))
}

#[pyfunction]
fn learned_first<'p>(turn: &Obj<'p>, receipts: &Obj<'p>, name: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    let Some(last) = receipts.len()?.checked_sub(1) else {
        return Ok(None);
    };
    let receipt = receipts.get_item(last)?;
    let call = receipt.getattr("call")?;
    if receipts.len()? == 1
        && call.getattr("name")?.eq(name)?
        && call.getattr("call_id")?.extract::<&str>()?.starts_with(MULTI)
    {
        return Ok(counts(&receipt)?.map(|s| PyString::new(turn.py(), &s).into_any()));
    }
    if !learned_read(&call)? {
        return Ok(None);
    }
    Ok(verified(turn, receipts, name)?.map(|v| v.2))
}

#[pyfunction]
fn learned_save<'p>(turn: &Obj<'p>, receipts: &Obj<'p>, name: &Obj<'p>) -> PyResult<Option<(Obj<'p>, Dict<'p>)>> {
    if !receipts.is_truthy()?
        || receipts.get_item(receipts.len()? - 1)?.getattr("call")?.getattr("call_id")?.extract::<&str>()?.starts_with(LIVE)
    {
        return Ok(None);
    }
    Ok(verified(turn, receipts, name)?.map(|(intent, item, _)| (intent, item)))
}

fn relevant(id: &str, target: &str, kind: &str) -> bool {
    id.split('.').next() == target.split('.').next()
        || (kind == "percent" && (id.starts_with("light.") || id.starts_with("media_player.")))
        || (binary(id) && (matches!(kind, "on" | "off") || (kind == "read" && binary(target))))
}

#[pyfunction]
fn learned_resolve<'p>(
    turn: &Obj<'p>,
    endpoint: &Obj<'p>,
    call: &Obj<'p>,
    data: &Obj<'p>,
    invalidate: bool,
) -> PyResult<Vec<Obj<'p>>> {
    let Some((saved, item, intent)) = bound(turn, endpoint, &call.getattr("name")?)? else {
        return Ok(vec![]);
    };
    if !saved.eq(call)? {
        return Ok(vec![]);
    }
    let api = api(turn.py())?;
    if !invalidate {
        let target = item.get_item("target")?.extract::<String>()?;
        let kind = intent.get_item(0)?.extract::<String>()?;
        let subject = intent.get_item(1)?.extract::<String>()?;
        let mut matched = None;
        for row in data.try_iter()? {
            let row = row?;
            let eid = get(&row, "entity_id")?;
            let Ok(id) = eid.extract::<&str>() else { continue };
            let mut attrs = get(&row, "attributes")?;
            if !attrs.is_truthy()? {
                attrs = PyDict::new(turn.py()).into_any()
            }
            if !attrs.is_instance_of::<PyDict>() || !relevant(id, &target, &kind) {
                continue;
            }
            let raw = get(&attrs, "friendly_name")?;
            let raw = if raw.is_truthy()? { raw.str()?.extract::<String>()? } else { id.to_owned() };
            let unit = get(&attrs, "unit_of_measurement")?;
            if id == target {
                if matched.is_some()
                    || !identity(&api, &raw, id, &attrs, &unit)?.eq(item.get_item("label")?)?
                    || !available(&row)?
                    || (id.starts_with("light.") && !api.call_method1("is_individual_light", (id, &attrs))?.is_truthy()?)
                {
                    matched = None;
                    break;
                }
                matched = Some(row);
            } else {
                let base = api.call_method1("device_label", (&raw, id))?;
                let label = measurement(base.extract()?, &attrs, &unit)?;
                let duplicate = if kind == "read" {
                    learned_mentions(&subject, &label) || same_sensor(id, &label, &subject_words(&subject))
                } else {
                    exact(&label, &subject)
                };
                if duplicate {
                    matched = None;
                    break;
                }
            }
        }
        if let Some(row) = matched {
            return Ok(vec![row]);
        }
    }
    let kwargs = PyDict::new(turn.py());
    kwargs.set_item("forget", item)?;
    api.call_method("_entry", (turn, endpoint, intent), Some(&kwargs))?;
    Ok(vec![])
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(readings::learned_terms, m)?)?;
    m.add_function(wrap_pyfunction!(readings::learned_mentions, m)?)?;
    m.add_function(wrap_pyfunction!(readings::learned_label, m)?)?;
    m.add_function(wrap_pyfunction!(learned_lookup, m)?)?;
    m.add_function(wrap_pyfunction!(learned_source, m)?)?;
    m.add_function(wrap_pyfunction!(learned_read, m)?)?;
    m.add_function(wrap_pyfunction!(learned_result, m)?)?;
    m.add_function(wrap_pyfunction!(learned_first, m)?)?;
    m.add_function(wrap_pyfunction!(learned_save, m)?)?;
    m.add_function(wrap_pyfunction!(learned_resolve, m)?)
}

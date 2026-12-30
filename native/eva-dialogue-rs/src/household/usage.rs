//! Daily aggregate counters only. A damaged day never supplies evidence of
//! inactivity. Unknown usage is distinct from measured zero model calls.
use super::*;
use pyo3::types::PyFloat;
use std::collections::BTreeMap;

const CHANNELS: &[&str] = &["cockpit", "holostage", "native_speaker", "room", "telegram", "voice_realtime"];
const MEMBERS: &[&str] = &["turns_jaap", "turns_lola", "turns_shared_household"];
const COUNTERS: &[&str] = &[
    "rejected_non_household_attempts",
    "zero_token_idle_ticks",
    "reflex_organogenesis_hits",
    "proactive_staged_accepted",
    "proactive_staged_dismissed",
    "runtime_errors_detected",
    "self_repairs_verified",
    "measured_model_calls",
    "unpriced_model_calls",
];
const SAMPLES: &str = "reflex_latency_samples_ms";
const CRITICAL: &str = "unresolved_critical_errors";
const COST: &str = "known_cost_eur";
const UNKNOWN: &str = "unknown_subscription_or_partial_credits";
const API_OBSERVATION: &str = "eva.application.household_observation";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        household_day_turns,
        household_complete,
        household_record_usage,
        household_record,
        household_metrics,
        household_rollover,
        household_daily_rows,
        household_room_key,
        household_room_member
    );
    Ok(())
}

fn whole(v: &Obj<'_>) -> Option<i64> {
    if !v.is_exact_instance_of::<PyInt>() {
        return None;
    }
    v.extract::<i64>().ok().filter(|n| *n >= 0)
}
fn amount(v: &Obj<'_>) -> Option<f64> {
    if !(v.is_exact_instance_of::<PyInt>() || v.is_exact_instance_of::<PyFloat>()) {
        return None;
    }
    v.extract::<f64>().ok().filter(|n| n.is_finite() && *n >= 0.)
}
fn count(d: &Obj<'_>, k: &str) -> PyResult<i64> {
    Ok(get(d, k)?.extract::<i64>().unwrap_or_default())
}
fn add(d: &Obj<'_>, k: &str, n: i64) -> PyResult<()> {
    d.set_item(k, count(d, k)?.saturating_add(n))
}
fn rounded(py: Python<'_>, value: f64, digits: u8) -> PyResult<f64> {
    py.import("builtins")?.call_method1("round", (value, digits))?.extract()
}
fn zero_channels<'p>(py: Python<'p>) -> PyResult<Obj<'p>> {
    let d = PyDict::new(py);
    for k in CHANNELS {
        d.set_item(*k, 0)?;
    }
    Ok(d.into_any())
}

#[pyfunction]
fn household_day_turns(day: &str, b: &Obj<'_>) -> PyResult<Option<i64>> {
    if !b.is_instance_of::<PyDict>() || !get(b, "date")?.eq(day)? || b.contains("incomplete_activity")? {
        return Ok(None);
    }
    let ch = get(b, "channel_turns")?;
    if !ch.is_instance_of::<PyDict>() || ch.len()? + usize::from(!ch.contains("room")?) != CHANNELS.len() {
        return Ok(None);
    }
    let mut turns = 0i64;
    let mut by_channel = 0i64;
    for &k in CHANNELS {
        if k == "room" && !ch.contains(k)? {
            continue;
        }
        let Some(n) = whole(&get(&ch, k)?) else {
            return Ok(None);
        };
        let Some(sum) = by_channel.checked_add(n) else {
            return Ok(None);
        };
        by_channel = sum;
    }
    for &k in MEMBERS {
        let Some(n) = whole(&get(b, k)?) else {
            return Ok(None);
        };
        let Some(sum) = turns.checked_add(n) else {
            return Ok(None);
        };
        turns = sum;
    }
    if turns != by_channel || whole(&get(b, "runtime_errors_detected")?).is_none() {
        return Ok(None);
    }
    if turns == 0 {
        for k in [
            "release_id",
            "timed_replies",
            "reply_total_us",
            "measured_replies",
            "partial_replies",
            "unknown_replies",
            "input_tokens",
            "output_tokens",
        ] {
            if b.contains(k)? {
                return Ok(None);
            }
        }
        for k in ["measured_model_calls", "unpriced_model_calls", COST] {
            if get(b, k)?.is_truthy()? {
                return Ok(None);
            }
        }
    }
    Ok(Some(turns))
}

#[pyfunction]
fn household_complete(b: &Obj<'_>, release: &str) -> PyResult<bool> {
    if release.is_empty() || !get(b, "release_id")?.eq(release)? {
        return Ok(false);
    }
    let mut turns = 0i64;
    for v in b.get_item("channel_turns")?.call_method0("values")?.try_iter()? {
        let Some(n) = whole(&v?) else {
            return Ok(false);
        };
        let Some(sum) = turns.checked_add(n) else {
            return Ok(false);
        };
        turns = sum;
    }
    let mut values = [0; 7];
    for (i, key) in [
        "timed_replies",
        "reply_total_us",
        "measured_replies",
        "input_tokens",
        "output_tokens",
        "measured_model_calls",
        "unpriced_model_calls",
    ]
    .into_iter()
    .enumerate()
    {
        let Some(n) = whole(&get(b, key)?) else {
            return Ok(false);
        };
        values[i] = n;
    }
    let [timed, total, measured, input, output, calls, unpriced] = values;
    Ok(turns > 0
        && timed == turns
        && measured == turns
        && total <= turns.saturating_mul(86_400_000_000)
        && !get(b, "partial_replies")?.is_truthy()?
        && !get(b, "unknown_replies")?.is_truthy()?
        && unpriced <= calls
        && (calls > 0 || (input == 0 && output == 0)))
}

#[pyfunction]
fn household_record_usage(
    b: &Obj<'_>,
    release: &str,
    elapsed: &Obj<'_>,
    usage: &Obj<'_>,
    used: &Obj<'_>,
    cost: &Obj<'_>,
) -> PyResult<()> {
    b.call_method1("setdefault", ("release_id", release))?;
    if let Some(ms) = amount(elapsed).filter(|v| *v <= 86_400_000.) {
        add(b, "timed_replies", 1)?;
        add(b, "reply_total_us", (ms * 1000.).round_ties_even() as i64)?;
    }
    let mut attempts = 0;
    if !usage.is_none() && !usage.getattr("measurement")?.eq("unmeasured")? {
        attempts = usage.getattr("model_attempts")?.extract::<Option<i64>>()?.unwrap_or_default();
        for k in ["input_tokens", "output_tokens"] {
            add(b, k, usage.getattr(k)?.extract::<Option<i64>>()?.unwrap_or_default())?;
        }
        add(
            b,
            if usage.getattr("measurement")?.eq("partial")? { "partial_replies" } else { "measured_replies" },
            1,
        )?;
    } else if usage.is_none() && used.is(false.into_pyobject(b.py())?.as_any()) {
        add(b, "measured_replies", 1)?;
        for k in ["input_tokens", "output_tokens"] {
            add(b, k, 0)?;
        }
    } else {
        add(b, "unknown_replies", 1)?;
    }
    add(b, "measured_model_calls", attempts)?;
    if attempts > 0 || (used.is_truthy()? && usage.is_none() && !cost.is_none()) {
        if let Some(price) = amount(cost) {
            let previous = get(b, COST)?.extract::<f64>().unwrap_or_default();
            b.set_item(COST, rounded(b.py(), previous + price, 6)?)?;
        } else {
            add(b, "unpriced_model_calls", attempts)?;
        }
    }
    Ok(())
}

fn bucket<'p>(state: &Obj<'p>, day: &str) -> PyResult<Obj<'p>> {
    let py = state.py();
    let buckets = state.call_method1("setdefault", ("daily_buckets", PyDict::new(py)))?;
    let mut b = get(&buckets, day)?;
    let damaged = buckets.contains(day)? && household_day_turns(day, &b)?.is_none();
    if !b.is_instance_of::<PyDict>() {
        b = map!(py,"date"=>day,"channel_turns"=>zero_channels(py)?,SAMPLES=>PyList::empty(py),COST=>0.0);
        for k in MEMBERS.iter().chain(COUNTERS) {
            b.set_item(*k, 0)?;
        }
        buckets.set_item(day, &b)?;
    }
    if damaged {
        b.set_item("incomplete_activity", true)?;
    }
    Ok(b)
}

#[pyfunction]
fn household_record(state: &Obj<'_>, day: &str, kind: &str, args: &Obj<'_>) -> PyResult<()> {
    let b = bucket(state, day)?;
    let py = b.py();
    match kind {
        "turn" => {
            let member = match args
                .get_item(0)?
                .extract::<Option<String>>()?
                .unwrap_or_default()
                .trim()
                .to_lowercase()
                .as_str()
            {
                "owner-jaap" | "jaap" | "owner" => "turns_jaap",
                "family-lola" | "lola" => "turns_lola",
                s if s == "household-shared" || s.starts_with("household-device:") => {
                    "turns_shared_household"
                }
                _ => return add(&b, "rejected_non_household_attempts", 1),
            };
            add(&b, member, 1)?;
            let ch = args.get_item(1)?.extract::<String>().unwrap_or_default();
            if !b.contains("channel_turns")? {
                b.set_item("channel_turns", zero_channels(py)?)?;
            }
            if CHANNELS.contains(&ch.as_str()) {
                add(&b.get_item("channel_turns")?, &ch, 1)?;
            }
            household_record_usage(
                &b,
                &required(state, "current_release_id")?,
                &args.get_item(2)?,
                &args.get_item(3)?,
                &args.get_item(4)?,
                &args.get_item(5)?,
            )?;
        }
        "idle" => add(&b, "zero_token_idle_ticks", args.get_item(0)?.extract()?)?,
        "reflex" => {
            let ms = args.get_item(0)?.extract::<f64>()?.clamp(0., 10000.);
            add(&b, "reflex_organogenesis_hits", 1)?;
            let mut list = rows(&b, SAMPLES)?;
            list.drain(..list.len().saturating_sub(63));
            let out = PyList::new(py, list)?;
            out.append(rounded(py, ms, 3)?)?;
            b.set_item(SAMPLES, out)?;
        }
        "decision" => add(
            &b,
            if args.get_item(0)?.is_truthy()? {
                "proactive_staged_accepted"
            } else {
                "proactive_staged_dismissed"
            },
            1,
        )?,
        "error" => {
            add(&b, "runtime_errors_detected", 1)?;
            if args.get_item(1)?.is_truthy()? {
                add(&b, "self_repairs_verified", 1)?;
            } else if args.get_item(0)?.is_truthy()? {
                add(state, CRITICAL, 1)?;
            }
        }
        "repair" => {
            add(&b, "self_repairs_verified", 1)?;
            if args.get_item(0)?.is_truthy()? && count(state, CRITICAL)? > 0 {
                add(state, CRITICAL, -1)?;
            }
        }
        _ => return Err(error("unknown household observation")),
    }
    Ok(())
}

#[pyfunction]
fn household_room_key(principal: &str, conversation: &str) -> PyResult<Option<(&'static str, String)>> {
    let (key, value) = if let Some(mid) = principal.strip_prefix("household-member:") {
        if mid.is_empty() || conversation != format!("household:member:{mid}") {
            return Ok(None);
        }
        ("member_id", mid)
    } else if !principal.is_empty() && conversation == format!("voice:room:{principal}") {
        ("principal_id", principal)
    } else {
        return Ok(None);
    };
    Ok(Some((key, value.to_owned())))
}

#[pyfunction]
fn household_room_member(data: &Obj<'_>, key: &str, value: &str) -> PyResult<Option<&'static str>> {
    if !data.is_instance_of::<PyDict>() || !get(data, "contract")?.eq("EvaHouseholdHeadState/v1")? {
        return Ok(None);
    }
    let mut matched = false;
    for m in rows(data, "members")? {
        if !m.is_instance_of::<PyDict>() || !get(&m, key)?.eq(value)? {
            continue;
        }
        if matched
            || !matches!(text(&m, "role")?.as_str(), HEAD | "gezin")
            || !get(&m, "status")?.eq("active")?
            || !get(&m, "principal_id")?.is_truthy()?
        {
            return Ok(None);
        }
        matched = true;
    }
    Ok(matched.then_some("household-shared"))
}

fn date(o: &Obj<'_>) -> PyResult<String> {
    o.call_method0("date")?.call_method0("isoformat")?.extract()
}
fn stamp(o: &Obj<'_>) -> PyResult<String> {
    o.py().import(API_OBSERVATION)?.call_method1("_iso", (o,))?.extract()
}
fn elapsed(started: &Obj<'_>, now: &Obj<'_>) -> PyResult<f64> {
    let seconds = now.call_method1("__sub__", (started,))?.call_method0("total_seconds")?.extract::<f64>()?;
    Ok(seconds.max(0.) / 3600.)
}

#[pyfunction]
fn household_rollover(state: &Obj<'_>, now: &Obj<'_>, release: &str, limit: usize) -> PyResult<()> {
    let py = state.py();
    let current = text(state, "current_release_id")?;
    if current == release {
        return Ok(());
    }
    let start = py
        .import(API_OBSERVATION)?
        .call_method1("_parse_iso", (get(state, "release_started_at")?,))
        .unwrap_or_else(|_| now.clone());
    let from = date(&start)?;
    let today = date(now)?;
    let buckets = state.call_method1("setdefault", ("daily_buckets", PyDict::new(py)))?;
    let mut active = 0;
    let future = PyDict::new(py);
    for (day, value) in buckets.cast::<PyDict>()?.iter() {
        let key = day.extract::<String>()?;
        if key > today {
            future.set_item(day, value)?;
        } else if key >= from && household_day_turns(&key, &value)?.unwrap_or_default() > 0 {
            active += 1;
        }
    }
    let entry = map!(py,"release_id"=>if current.is_empty() {"unknown"} else {&current},
        "started_at"=>stamp(&start)?,"ended_at"=>stamp(now)?,"contiguous_hours"=>rounded(py,elapsed(&start,now)?,2)?,"distinct_active_days"=>active);
    let last = buckets.call_method1("pop", (&today, py.None()))?;
    if !last.is_none() {
        entry.set_item("last_day_bucket", last)?;
    }
    if !future.is_empty() {
        for (day, _) in future.iter() {
            buckets.del_item(day)?;
        }
        entry.set_item("future_buckets", future)?;
    }
    let mut prior = rows(state, "prior_release_windows")?;
    prior.push(entry);
    prior.drain(..prior.len().saturating_sub(limit));
    state.set_item("prior_release_windows", prior)?;
    state.set_item("current_release_id", release)?;
    state.set_item("release_started_at", stamp(now)?)?;
    state.set_item(CRITICAL, 0)?;
    state.set_item("owner_acceptance",map!(py,"accepted"=>false,"accepted_at"=>py.None(),"accepted_release_id"=>py.None(),"note"=>py.None()))
}

fn days<'p>(buckets: &Obj<'p>, start: &str, end: &str) -> PyResult<BTreeMap<String, Obj<'p>>> {
    let mut selected = BTreeMap::new();
    if buckets.is_truthy()? {
        for (k, v) in buckets.cast::<PyDict>()?.iter() {
            let key = k.extract::<String>()?;
            if start <= key.as_str() && key.as_str() <= end {
                selected.insert(key, v);
            }
        }
    }
    Ok(selected)
}

fn daily<'p>(day: &str, b: &Obj<'p>, turns: Option<i64>, release: &str) -> PyResult<Option<Obj<'p>>> {
    let py = b.py();
    if !b.is_instance_of::<PyDict>() {
        return Ok(None);
    }
    let Ok(date) = py.import("datetime")?.getattr("date")?.call_method1("fromisoformat", (day,)) else {
        return Ok(None);
    };
    if !date.call_method0("isoformat")?.eq(day)? {
        return Ok(None);
    }
    let valid = turns.unwrap_or_default() > 0 && household_complete(b, release)?;
    let timed = b.call_method1("get", ("timed_replies", 0))?;
    let total = get(b, "reply_total_us")?;
    let average = match (whole(&timed), whole(&total)) {
        (Some(t), Some(total)) if t > 0 && total <= t.saturating_mul(86_400_000_000) => {
            Some(rounded(py, total as f64 / (1000. * t as f64), 3)?)
        }
        _ => None,
    };
    let observed = count(b, "measured_replies")? > 0 || count(b, "partial_replies")? > 0;
    let priced = valid && !get(b, "unpriced_model_calls")?.is_truthy()?;
    let row = map!(py,"date"=>day,"release_id"=>get(b,"release_id")?.eq(release)?.then_some(release),
        "turns"=>turns,"errors"=>get(b,"runtime_errors_detected")?,"timed_replies"=>timed,"mean_reply_ms"=>average,
        "model_attempts"=>if observed {Some(get(b,"measured_model_calls")?)} else {None},
        "input_tokens"=>get(b,"input_tokens")?,"output_tokens"=>get(b,"output_tokens")?,
        "cost_eur"=>amount(&get(b,COST)?).filter(|_| priced),"complete"=>valid);
    for k in ["unknown_replies", "measured_replies", "partial_replies"] {
        row.set_item(k, b.call_method1("get", (k, 0))?)?;
    }
    Ok(Some(row))
}

#[pyfunction]
fn household_daily_rows<'p>(
    buckets: &Obj<'p>,
    start: &str,
    end: &str,
    turns: &Obj<'p>,
    release: &str,
) -> PyResult<Vec<Obj<'p>>> {
    let mut result = Vec::new();
    for (day, b) in days(buckets, start, end)? {
        if let Some(row) = daily(&day, &b, whole(&get(turns, &day)?), release)? {
            result.push(row);
        }
    }
    Ok(result)
}

#[pyfunction]
fn household_metrics<'p>(
    state: &Obj<'p>,
    now: &Obj<'p>,
    release: &str,
    hours: f64,
    required_days: usize,
) -> PyResult<Obj<'p>> {
    let py = state.py();
    let start =
        py.import(API_OBSERVATION)?.call_method1("_parse_iso", (state.get_item("release_started_at")?,))?;
    let duration = elapsed(&start, now)?;
    let today = date(now)?;
    let mut by_day = BTreeMap::new();
    let mut totals = BTreeMap::new();
    let mut channels = BTreeMap::new();
    for &k in CHANNELS {
        channels.insert(k, 0i64);
    }
    for k in MEMBERS.iter().chain(COUNTERS).chain(["unknown_replies"].iter()) {
        totals.insert(*k, 0i64);
    }
    let mut samples = Vec::new();
    let mut partial = false;
    let mut cost = 0.;
    let mut daily_rows = Vec::new();
    let mut measured = BTreeSet::new();
    for (day, b) in days(&get(state, "daily_buckets")?, &date(&start)?, &today)? {
        let turns = household_day_turns(&day, &b)?;
        by_day.insert(day.clone(), turns);
        if !b.is_instance_of::<PyDict>() {
            continue;
        }
        for (k, v) in &mut totals {
            *v = v.saturating_add(count(&b, k)?);
        }
        if let Ok(ch) = get(&b, "channel_turns")?.cast::<PyDict>() {
            for (k, v) in &mut channels {
                if let Some(n) = ch.get_item(*k)?.as_ref().and_then(whole) {
                    *v = v.saturating_add(n);
                }
            }
        }
        for sample in rows(&b, SAMPLES)? {
            if let Ok(n) = sample.extract::<f64>() {
                samples.push(n);
            }
        }
        partial |= get(&b, "partial_replies")?.is_truthy()?;
        cost += get(&b, COST)?.extract::<f64>().unwrap_or_default();
        if let Some(row) = daily(&day, &b, turns, release)? {
            if get(&row, "complete")?.is_truthy()? {
                measured.insert(day);
            }
            daily_rows.push(row);
        }
    }
    let p95 = if samples.is_empty() {
        None
    } else {
        let i = (95 * samples.len()).div_ceil(100) - 1;
        Some(rounded(py, *samples.select_nth_unstable_by(i, f64::total_cmp).1, 3)?)
    };
    let calls = totals["measured_model_calls"];
    let zero = totals["zero_token_idle_ticks"].saturating_add(totals["reflex_organogenesis_hits"]);
    let unknown = totals["unknown_replies"] > 0 || partial;
    let ratio = |n: i64, total: i64| -> PyResult<Option<f64>> {
        if total > 0 {
            Ok(Some(rounded(py, n as f64 / total as f64, 4)?))
        } else {
            Ok(None)
        }
    };
    let accepted = totals["proactive_staged_accepted"];
    let proactive = ratio(accepted, accepted.saturating_add(totals["proactive_staged_dismissed"]))?;
    let zero_ratio = if unknown { None } else { ratio(zero, zero.saturating_add(calls))? };
    let (price, status) = if unknown {
        (None, UNKNOWN)
    } else if calls == 0 {
        (Some(0.), "zero_model_calls")
    } else if totals["unpriced_model_calls"] > 0 {
        (None, UNKNOWN)
    } else {
        (Some(rounded(py, cost, 4)?), "measured_exact")
    };
    let metrics = map!(py,"channel_turns"=>channels,"reflex_p95_ms"=>p95,"zero_token_autonomy_ratio"=>zero_ratio,
        "proactive_acceptance_ratio"=>proactive,"estimated_runtime_cost_eur"=>price,"cost_measurement_status"=>status);
    for (k, n) in totals {
        metrics.set_item(k, n)?;
    }
    let active = by_day.values().filter(|n| n.unwrap_or_default() > 0).count();
    let mut cursor = now.call_method0("date")?;
    let one = py.import("datetime")?.getattr("timedelta")?.call1((1,))?;
    if by_day.get(&today).copied().unwrap_or(Some(0)) == Some(0) {
        cursor = cursor.call_method1("__sub__", (&one,))?;
    }
    let (mut streak, mut complete) = (0, 0);
    loop {
        let day = cursor.call_method0("isoformat")?.extract::<String>()?;
        if by_day.get(&day).copied().flatten().unwrap_or_default() == 0 {
            break;
        }
        if streak == complete && measured.contains(&day) {
            complete += 1;
        }
        streak += 1;
        cursor = cursor.call_method1("__sub__", (&one,))?;
    }
    let unresolved = whole(&get(state, CRITICAL)?);
    let ready = duration >= hours && complete >= required_days && unresolved == Some(0);
    let acceptance = get(state, "owner_acceptance")?;
    let accepted = ready
        && acceptance.is_instance_of::<PyDict>()
        && get(&acceptance, "accepted")?.is(true.into_pyobject(py)?.as_any())
        && get(&acceptance, "accepted_release_id")?.eq(state.get_item("current_release_id")?)?;
    let window = map!(py,"release_id"=>state.get_item("current_release_id")?,"started_at"=>state.get_item("release_started_at")?,
        "contiguous_hours"=>rounded(py,duration,2)?,"contiguous_days"=>(duration/24.).floor() as i64,
        "required_contiguous_hours"=>hours,"distinct_active_days"=>active,"consecutive_active_days"=>streak,
        "consecutive_measured_days"=>complete,"required_active_days"=>required_days,CRITICAL=>unresolved,
        "seven_day_gate_met"=>ready,"f2_1_status"=>if ready {"ready_for_owner_judgment"} else {"observing_in_progress"},
        "f2_2_owner_accepted"=>accepted,"prior_release_windows_count"=>rows(state,"prior_release_windows")?.len());
    let privacy = map!(py,"household_members"=>vec!["jaap","lola"],"stores_message_content"=>false,"stores_credentials_or_ips"=>false);
    Ok(
        map!(py,"contract"=>"EvaHouseholdObservation/v1","checked_at"=>stamp(now)?,"privacy_boundary"=>privacy,
        "release_window"=>window,"symbiotic_metrics"=>metrics,"daily_measurements"=>daily_rows),
    )
}

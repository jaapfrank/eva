//! Evaluate windows once. An empty control hour contributes to its stratum,
//! never to an unrelated service or an invented observation.
use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet};

type Times = BTreeMap<usize, Vec<f64>>;
type Counts = [usize; 24];
type Edge = (String, String, f64, f64, f64, f64, f64, usize, f64);

#[derive(Default)]
struct Evidence {
    matches: Counts,
    excluded: Counts,
    lags: Vec<f64>,
}

// Both lists are sorted. For every outcome only its last strictly earlier
// exposure can minimize the lag. Simultaneous events cannot be causes.
fn lag(xs: &[f64], ys: &[f64], horizon: f64) -> Option<f64> {
    let (mut i, mut best) = (0, f64::INFINITY);
    for &y in ys {
        while i < xs.len() && xs[i] < y {
            i += 1;
        }
        if i > 0 {
            best = best.min(y - xs[i - 1]);
        }
    }
    (best <= horizon).then_some(best)
}

fn circadian(t: f64) -> usize {
    // Match lexical order of the stored Dutch stratum names.
    match (t * 1e6)
        .round_ties_even()
        .div_euclid(3.6e9)
        .rem_euclid(24.0) as usize
    {
        18..=22 => 0,
        12..=17 => 1,
        6..=11 => 3,
        _ => 2,
    }
}

fn evaluate(events: Vec<(String, f64)>, horizon: f64) -> (Vec<Edge>, usize) {
    if events.len() < 4 {
        return (vec![], 0);
    }
    let names: Vec<_> = events
        .iter()
        .map(|(name, _)| name)
        .collect::<BTreeSet<_>>()
        .into_iter()
        .collect();
    if names.len() < 2 {
        return (vec![], 0);
    }
    let t0 = events[0].1;
    let last = events.last().unwrap().1;
    let multiple = t0.div_euclid(86400.) != last.div_euclid(86400.);
    let span = (6. * horizon).max(last - t0 + 2. * horizon);
    let width = if multiple {
        3600.
    } else {
        horizon.max(span / 256.)
    };
    let window = width.min(horizon);
    let slots = (span / width).ceil().clamp(6., 256.) as i64;
    let mut groups = BTreeMap::<i64, Times>::new();
    let mut days = BTreeSet::new();
    let mut hours = BTreeSet::new();
    for (name, t) in &events {
        let key = if multiple {
            let h = t.div_euclid(width) as i64;
            days.insert(h.div_euclid(24));
            hours.insert(h.rem_euclid(24));
            h
        } else {
            // Derive the quotient from the remainder as for Python float floor division.
            let dt = t - t0;
            (((dt - dt % width) / width).round() as i64).clamp(0, slots - 1)
        };
        let id = names.binary_search(&name).unwrap();
        groups
            .entry(key)
            .or_default()
            .entry(id)
            .or_default()
            .push(*t);
    }

    let keys: Vec<i64> = if multiple {
        days.iter()
            .flat_map(|d| hours.iter().map(move |h| d * 24 + h))
            .collect()
    } else {
        (0..slots).collect()
    };
    let mut totals: Counts = [0; 24];
    let mut baseline = vec![[0usize; 24]; names.len()];
    let mut exposures = vec![vec![]; names.len()];
    let mut outcomes = BTreeMap::new();
    for k in keys {
        let start = if multiple {
            k as f64 * width
        } else {
            t0 + k as f64 * width
        };
        let z = if multiple {
            k.rem_euclid(24) as usize
        } else {
            circadian(start + width / 2.)
        };
        totals[z] += 1;
        let mut ys = groups.get(&k).cloned().unwrap_or_default();
        if let Some(next) = groups.get(&(k + 1)) {
            for (&id, ts) in next {
                ys.entry(id).or_default().extend(ts);
            }
        }
        if ys.is_empty() {
            continue;
        }
        for (&id, ts) in &ys {
            if ts.iter().any(|t| (start..=start + window).contains(t)) {
                baseline[id][z] += 1;
            }
        }
        if let Some(xs) = groups.get(&k) {
            for (&id, times) in xs {
                exposures[id].push((k, z, start, times));
            }
            outcomes.insert(k, ys);
        }
    }

    let mut edges = Vec::new();
    let mut rejected = 0;
    for (cause, units) in exposures.iter().enumerate() {
        let n1 = units.len();
        if n1 < 2 {
            continue;
        }
        let n0 = totals.iter().sum::<usize>() - n1;
        if n0 == 0 {
            continue;
        }
        let mut observed: Counts = [0; 24];
        let mut results = BTreeMap::<usize, Evidence>::new();
        for &(k, z, start, xs) in units {
            observed[z] += 1;
            for (&effect, ys) in &outcomes[&k] {
                if effect == cause {
                    continue;
                }
                let e = results.entry(effect).or_default();
                if ys.iter().any(|t| (start..=start + window).contains(t)) {
                    e.excluded[z] += 1;
                }
                if let Some(seconds) = lag(xs, ys, window) {
                    e.matches[z] += 1;
                    e.lags.push(seconds);
                }
            }
        }
        let strata: Vec<_> = (0..24)
            .filter(|&z| observed[z] > 0 && observed[z] < totals[z])
            .collect();
        let denominator = strata.iter().map(|&z| totals[z]).sum::<usize>() as f64;
        for (effect, mut e) in results {
            let hits = e.lags.len();
            if hits < 2 {
                continue;
            }
            let controls = |z: usize| baseline[effect][z] - e.excluded[z];
            let y0 = (0..24).map(controls).sum::<usize>();
            let raw = (hits as f64 + 0.5) / (n1 as f64 + 1.) - (y0 as f64 + 0.5) / (n0 as f64 + 1.);
            let (mut p1, mut p0) = (0., 0.);
            for &z in &strata {
                let w = totals[z] as f64 / denominator;
                p1 += w * ((e.matches[z] as f64 + 0.25) / (observed[z] as f64 + 0.5));
                p0 += w * ((controls(z) as f64 + 0.25) / ((totals[z] - observed[z]) as f64 + 0.5));
            }
            let ace = p1 - p0;
            if raw >= 0.25 && ace < 0.14 {
                rejected += 1;
            }
            if ace < 0.18 {
                continue;
            }
            e.lags.sort_by(f64::total_cmp);
            let median = (e.lags[hits / 2] + e.lags[(hits - 1) / 2]) / 2.;
            let confidence = 0.35 * (1. - (-(hits as f64) / 3.).exp()) + 0.65 * ace;
            let round = |n: f64| format!("{n:.4}").parse::<f64>().unwrap();
            edges.push((
                names[cause].clone(),
                names[effect].clone(),
                round(ace),
                round(raw),
                round((ace / p1.max(1e-6)).min(1.)),
                round((ace / (1. - p0).max(1e-6)).min(1.)),
                format!("{median:.2}").parse::<f64>().unwrap(),
                hits,
                round(confidence).min(0.99),
            ));
        }
    }
    edges.sort_by(|a, b| (b.2 * b.8).total_cmp(&(a.2 * a.8)).then(b.7.cmp(&a.7)));
    edges.truncate(16);
    (edges, rejected)
}

#[pyfunction]
pub(super) fn causal_edges(
    py: Python<'_>,
    events: Vec<(String, f64)>,
    horizon: f64,
) -> PyResult<(Vec<Edge>, usize)> {
    if events.len() > 512
        || !horizon.is_finite()
        || horizon < 10.
        || events.iter().any(|(_, t)| !t.is_finite() || t.abs() > 3e11)
        || events.windows(2).any(|p| p[0].1 > p[1].1)
    {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "invalid causal observation window",
        ));
    }
    Ok(py.detach(|| evaluate(events, horizon)))
}

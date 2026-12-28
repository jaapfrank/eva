//! Score a fresh DSP utterance against the enrolled household, without keeping audio,
//! profile names or vectors between calls. A second pass never votes across speakers.
use super::voiceprint::extract;

const DIM: usize = 64;
const WIDTH: usize = DIM + 2; // local profile index, reference pitch (zero if unavailable), vector
const MIN_SCORE: f64 = 0.82;
const MIN_GAP: f64 = 0.085;

#[derive(Clone, Copy, Debug)]
struct Hit {
    index: usize,
    score: f64,
    gap: f64,
}

impl Hit {
    fn clear(self) -> bool {
        self.score >= MIN_SCORE && self.gap >= MIN_GAP
    }
}

pub(super) fn profile_scores(input: &[f64], pitch: f64, refs: &[f64]) -> Option<[f64; 64]> {
    score_rows(input, pitch, refs, false)
}

pub(super) fn score_rows(
    input: &[f64],
    pitch: f64,
    refs: &[f64],
    embedding: bool,
) -> Option<[f64; 64]> {
    if !(65.0..=380.0).contains(&pitch) && !(embedding && pitch == 0.) {
        return None;
    }
    let mut scores = [f64::NEG_INFINITY; 64];
    let mut eligible = false;
    let mut centroid = None;
    let mut seen = [false; 64];
    let mut exemplars = 0;
    for row in refs.chunks_exact(WIDTH) {
        let id = row[0] as usize;
        if id >= scores.len() || row[0] != id as f64 {
            return None;
        }
        // Only the centroid decides pitch eligibility. An exemplar cannot undo a veto.
        if row[1] == -1.0 {
            if centroid != Some(id) || exemplars >= 10 {
                return None;
            }
            exemplars += 1;
        } else {
            if seen[id] || (row[1] != 0.0 && !(65.0..=380.0).contains(&row[1])) {
                return None;
            }
            centroid = Some(id);
            seen[id] = true;
            exemplars = 0;
            eligible = if pitch > 0.0 && row[1] > 0.0 {
                (12.0 * (pitch / row[1]).log2()).abs() <= 5.2
            } else {
                let (x, y) = (input[49], row[51]);
                (x * y >= 0.0 || (x - y).abs() <= 0.035) && (x - y).abs() <= 0.065
            };
        }
        if eligible {
            // Preserve each route's original reduction order at the score boundary.
            let score: f64 = if embedding {
                super::neural::dot(input, &row[2..])
            } else {
                input.iter().zip(&row[2..]).map(|(x, y)| x * y).sum()
            };
            if !score.is_finite() {
                return None;
            }
            scores[id] = scores[id].max(score.clamp(-1.0, 1.0));
        }
    }
    Some(scores)
}

fn rank(input: &[f64], pitch: f64, refs: &[f64]) -> Option<Hit> {
    let (index, score, gap) = strongest(profile_scores(input, pitch, refs)?)?;
    Some(Hit { index, score, gap })
}

pub(super) fn strongest(scores: [f64; 64]) -> Option<(usize, f64, f64)> {
    let mut best = None;
    let mut second = f64::NEG_INFINITY;
    for (index, score) in scores
        .into_iter()
        .enumerate()
        .filter(|(_, s)| s.is_finite())
    {
        match best {
            None => best = Some((index, score)),
            Some((_, high)) if score > high => {
                second = high;
                best = Some((index, score));
            }
            _ => second = second.max(score),
        }
    }
    best.map(|(index, score)| {
        (
            index,
            score,
            if second.is_finite() {
                score - second
            } else {
                1.0
            },
        )
    })
}

fn corroborate(full: Hit, parts: [Hit; 2]) -> Option<Hit> {
    if full.score < MIN_SCORE
        || full.gap <= 0.0
        || !parts.iter().all(|p| p.index == full.index && p.clear())
    {
        return None;
    }
    Some(Hit {
        index: full.index,
        score: parts[0].score.min(parts[1].score),
        gap: parts[0].gap.min(parts[1].gap),
    })
}

pub(super) fn analyze(input: &[f64], pitch: f64, refs: &[f64], pcm: &[u8]) -> [f64; 3] {
    let Some(full) = rank(input, pitch, refs) else {
        return [-2.0, 0.0, 0.0];
    };
    let output = |h: Hit| [h.index as f64, h.score, h.gap];
    if full.clear() {
        return output(full);
    }
    // A close runner-up in a long utterance may come from averaging different
    // sounds. Require two independent, non-overlapping confirmations at the
    // normal thresholds. No rescue for a weak full score, pitch mismatch or tie.
    if pcm.len() >= 16000 && full.score >= MIN_SCORE && full.gap > 0.0 {
        let part = |audio: &[u8]| {
            let window = extract(audio)?;
            if window[64] < 10.0 || window[65] < 5.0 || window[67] < 0.2 {
                return None;
            }
            rank(&window[..DIM], window[66], refs)
        };
        let (a, b) = pcm.split_at(pcm.len() / 4 * 2);
        if let Some(hit) = part(a)
            .zip(part(b))
            .and_then(|(x, y)| corroborate(full, [x, y]))
        {
            return output(hit);
        }
    }
    // Distinguish an ambiguous choice between two qualifying household
    // references from an unrecognized voice. Neither authorizes a person.
    if full.score - full.gap >= MIN_SCORE {
        [-3.0, 0.0, 0.0]
    } else {
        [-1.0, 0.0, 0.0]
    }
}

/// # Safety
/// Caller provides readable slices of the stated lengths and three writable doubles.
/// Input and output must not overlap. The feature vector contains DIM doubles.
#[no_mangle]
pub unsafe extern "C" fn eva_live_speaker_v1(
    input: *const f64,
    pitch: f64,
    profiles: *const f64,
    count: usize,
    audio: *const u8,
    len: usize,
    out: *mut f64,
) -> i32 {
    if input.is_null()
        || profiles.is_null()
        || audio.is_null()
        || out.is_null()
        || !(6400..=320000).contains(&len)
        || len % 2 != 0
        || count == 0
        || count > 64 * 11 * WIDTH
        || count % WIDTH != 0
    {
        return -1;
    }
    std::panic::catch_unwind(|| {
        let v = unsafe { std::slice::from_raw_parts(input, DIM) };
        let refs = unsafe { std::slice::from_raw_parts(profiles, count) };
        if !v.iter().chain(refs).all(|x| x.is_finite()) {
            return -1;
        }
        let result = analyze(v, pitch, refs, unsafe {
            std::slice::from_raw_parts(audio, len)
        });
        unsafe { std::ptr::copy_nonoverlapping(result.as_ptr(), out, 3) };
        0
    })
    .unwrap_or(-1)
}

/// Veto only. A complete current utterance can contradict an independently
/// proposed candidate, but cannot select a replacement or consult earlier audio.
/// Returns 1 for a conflict, 0 otherwise, -1 for invalid input.
///
/// # Safety
/// Caller provides DIM readable aligned doubles in input and count in profiles.
#[no_mangle]
pub unsafe extern "C" fn eva_speaker_conflict_v1(
    input: *const f64,
    pitch: f64,
    profiles: *const f64,
    count: usize,
    candidate: usize,
) -> i32 {
    if input.is_null()
        || profiles.is_null()
        || candidate >= 64
        || count == 0
        || count > 64 * 11 * WIDTH
        || count % WIDTH != 0
    {
        return -1;
    }
    let v = unsafe { std::slice::from_raw_parts(input, DIM) };
    let refs = unsafe { std::slice::from_raw_parts(profiles, count) };
    if !v.iter().chain(refs).all(|x| x.is_finite()) {
        return -1;
    }
    let Some(scores) = profile_scores(v, pitch, refs) else {
        return -1;
    };
    let proposed = scores[candidate];
    i32::from(scores.iter().any(|&s| s >= MIN_SCORE && s > proposed))
}

#[cfg(test)]
mod tests {
    use super::*;
    fn conflict(rows: &[(f64, f64, f64)], pitch: f64, candidate: usize) -> i32 {
        let mut input = [0.0; DIM];
        input[0] = 1.0;
        let mut refs = vec![0.0; rows.len() * WIDTH];
        for (row, &(id, reference, cosine)) in refs.chunks_exact_mut(WIDTH).zip(rows) {
            row[..3].copy_from_slice(&[id, reference, cosine]);
            row[3] = (1.0 - cosine * cosine).sqrt();
        }
        unsafe {
            eva_speaker_conflict_v1(input.as_ptr(), pitch, refs.as_ptr(), refs.len(), candidate)
        }
    }

    #[test]
    fn only_a_strictly_stronger_qualifying_peer_can_veto() {
        let proposed = (2.0, 110.0, 0.81);
        let peer = (5.0, 100.0, 0.82);
        let rows = [proposed, peer];
        assert_eq!(conflict(&rows, 100.0, 2), 1);
        assert_eq!(conflict(&rows, 100.0, 5), 0);
        assert_eq!(conflict(&rows, 100.0, 1), 1);
        assert_eq!(conflict(&[proposed, (5.0, 100.0, 0.8199)], 100.0, 2), 0);
        assert_eq!(conflict(&[peer, (2.0, 100.0, 0.82)], 100.0, 2), 0);
        assert_eq!(conflict(&[proposed, (2.0, -1.0, 0.9), peer], 100.0, 2), 0);
        assert_eq!(
            conflict(&[proposed, (5.0, 100.0, 0.6), (5.0, -1.0, 0.83)], 100.0, 2),
            1
        );
    }

    #[test]
    fn veto_requires_a_pitch_eligible_peer_and_valid_rows() {
        let rows = [(0.0, 100.0, 0.85), (1.0, 200.0, 0.93), (1.0, -1.0, 1.0)];
        assert_eq!(conflict(&rows, 100.0, 0), 0);
        assert_eq!(conflict(&rows, 200.0, 0), 1);
        assert_eq!(conflict(&rows, 0.0, 0), -1);
        assert_eq!(conflict(&rows, f64::NAN, 0), -1);
        assert_eq!(conflict(&rows, 100.0, 64), -1);
        assert_eq!(conflict(&[rows[0], rows[2]], 100.0, 0), -1);
        assert_eq!(conflict(&[rows[0], rows[0]], 100.0, 0), -1);
        assert_eq!(conflict(&[(0.0, 100.0, f64::NAN)], 100.0, 0), -1);
    }

    #[test]
    fn only_concordant_parts_resolve_a_close_runner_up() {
        let full = Hit {
            index: 0,
            score: 0.91,
            gap: 0.07,
        };
        let yes = Hit {
            index: 0,
            score: 0.90,
            gap: 0.12,
        };
        assert!(corroborate(full, [yes, yes]).is_some());
        for miss in [
            Hit { index: 1, ..yes },
            Hit { index: 2, ..yes },
            Hit { gap: 0.084, ..yes },
            Hit { score: 0.81, ..yes },
        ] {
            assert!(corroborate(full, [miss, yes]).is_none());
            assert!(corroborate(full, [yes, miss]).is_none());
        }
        assert!(corroborate(
            Hit {
                score: 0.81,
                ..full
            },
            [yes, yes]
        )
        .is_none());
        assert!(corroborate(Hit { gap: 0.0, ..full }, [yes, yes]).is_none());
    }
    #[test]
    fn pitch_veto_includes_exemplars_and_silence_never_resolves_a_tie() {
        let mut v = [0.0; 64];
        v[0] = 1.0;
        let mut refs = [0.0; WIDTH * 3];
        refs[1] = 100.0;
        refs[2] = 0.95;
        refs[WIDTH + 1] = -1.0;
        refs[WIDTH + 2] = 1.0;
        refs[WIDTH * 2] = 1.0;
        refs[WIDTH * 2 + 1] = 101.0;
        refs[WIDTH * 2 + 2] = 0.94;
        assert_eq!(analyze(&v, 100.0, &refs, &[0; 16000])[0], -3.0);
        assert_eq!(analyze(&v, 200.0, &refs, &[0; 16000])[0], -2.0);
        assert_eq!(analyze(&v, 100.0, &refs[..WIDTH * 2], &[])[0], 0.0);
    }
}

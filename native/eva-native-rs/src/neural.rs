//! Borrow the current voiceprint snapshot only for this call. No profile cache,
//! network, file access or authority. Return a local index into the active list.
use super::{
    speaker::{profile_scores, strongest},
    Object,
};
use serde::Deserialize;
use serde_json::value::RawValue;
use std::collections::BTreeMap;

const SPACES: [(&str, usize); 5] = [
    ("dsp64", 64),
    ("ecapa192", 192),
    ("sherpa192", 192),
    ("sherpa256", 256),
    ("sherpa512", 512),
];

#[derive(Deserialize)]
struct Snapshot<'a> {
    contract: &'a str,
    #[serde(borrow)]
    profiles: BTreeMap<&'a str, Object<Member<'a>>>,
}

#[derive(Deserialize)]
struct Member<'a> {
    #[serde(borrow)]
    spaces: BTreeMap<&'a str, Object<Reference<'a>>>,
    #[serde(borrow)]
    f0_median_hz: Option<&'a RawValue>,
}

#[derive(Deserialize)]
struct Reference<'a> {
    #[serde(borrow)]
    vector: &'a RawValue,
    #[serde(borrow, default)]
    exemplars: Vec<&'a RawValue>,
    #[serde(borrow)]
    f0_median_hz: Option<&'a RawValue>,
}

impl Reference<'_> {
    fn pitch(&self, member: &Member) -> Option<f64> {
        for raw in [self.f0_median_hz, member.f0_median_hz]
            .into_iter()
            .flatten()
        {
            let f = raw.get().parse::<f64>().ok()?;
            if f != 0.0 {
                return Some(if (65.0..=380.0).contains(&f) { f } else { 0.0 });
            }
        }
        Some(0.0)
    }
    fn rows(&self) -> impl Iterator<Item = &RawValue> {
        std::iter::once(self.vector).chain(self.exemplars.iter().copied())
    }
}

// Use the original decimal lexemes. Rust's correctly rounded float conversion
// matches json.loads; the ordinary serde_json f64 fast path may differ by 1 ulp.
fn normalize(raw: &RawValue, buf: &mut [f64]) -> Option<()> {
    let mut parts = raw.get().strip_prefix('[')?.strip_suffix(']')?.split(',');
    let mut sq = 0.;
    for x in buf.iter_mut() {
        *x = parts.next()?.trim().parse::<f64>().ok()?;
        sq += *x * *x;
    }
    let norm: f64 = sq.sqrt();
    if parts.next().is_some() || !norm.is_finite() || norm <= 1e-9 {
        return None;
    }
    for x in buf {
        *x /= norm;
    }
    Some(())
}

pub(super) fn dot(x: &[f64], y: &[f64]) -> f64 {
    // Match the compensated float sum() used by Python 3.12+.
    let (mut sum, mut correction) = (0.0_f64, 0.0_f64);
    for (&a, &b) in x.iter().zip(y) {
        let v = a * b;
        let next = sum + v;
        correction += if sum.abs() >= v.abs() {
            (sum - next) + v
        } else {
            (v - next) + sum
        };
        sum = next;
    }
    (sum + correction).clamp(-1., 1.)
}

struct Household<'a> {
    state: Snapshot<'a>,
    ids: Vec<&'a str>,
}

impl<'a> Household<'a> {
    fn read(data: &'a [u8], allowed: &'a [u8]) -> Option<Self> {
        let Object(state): Object<Snapshot> = serde_json::from_slice(data).ok()?;
        let ids: Vec<&str> = serde_json::from_slice(allowed).ok()?;
        if state.contract != "EvaLocalVoiceprints/v1" || ids.len() > 64 || state.profiles.len() > 64
        {
            return None;
        }
        Some(Self { state, ids })
    }

    fn members(&self) -> impl Iterator<Item = (usize, &Member<'_>)> {
        self.ids
            .iter()
            .enumerate()
            .filter_map(|(i, id)| self.state.profiles.get(id).map(|p| (i, &p.0)))
    }

    fn spaces(&self) -> Option<i32> {
        let mut mask = 0;
        for (_, member) in self.members() {
            for (name, row) in &member.spaces {
                let contents = row.0.vector.get().strip_prefix('[')?.strip_suffix(']')?;
                if !contents.trim().is_empty() {
                    let i = SPACES.iter().position(|(s, _)| s == name)?;
                    mask |= 1 << i;
                }
            }
        }
        Some(mask)
    }

    fn dsp_veto(
        &self,
        vector: &[f64],
        pitch: f64,
        candidate: usize,
        live_score: Option<f64>,
    ) -> Option<Option<f64>> {
        let mut refs = Vec::new();
        let mut paired_pitch = None;
        let mut centers = [f64::NEG_INFINITY; 64];
        let mut buf = [0.; 64];
        for (i, member) in self.members() {
            let Some(Object(row)) = member.spaces.get("dsp64") else {
                continue;
            };
            if row.exemplars.len() > 10 {
                return None;
            }
            let f0 = row.pitch(member)?;
            if i == candidate {
                paired_pitch = Some(f0);
            }
            for (n, raw) in row.rows().enumerate() {
                normalize(raw, &mut buf)?;
                if n == 0 {
                    centers[i] = dot(vector, &buf);
                }
                refs.extend_from_slice(&[i as f64, if n == 0 { f0 } else { -1.0 }]);
                refs.extend_from_slice(&buf);
            }
        }
        let scores = profile_scores(vector, pitch, &refs)?;
        let proposed = scores[candidate];
        let centroid = centers[candidate];
        // Preserve the best-example veto and compare eligible centroids
        // separately. An isolated high example cannot silence a stronger
        // competing centroid. A candidate cannot veto itself.
        if scores.iter().enumerate().any(|(i, &s)| {
            i != candidate && s >= 0.82 && (s > proposed ||
                (live_score.is_some() && centers[i] >= 0.82 && centers[i] > centroid))
        }) {
            return Some(Some(-3.));
        }
        // A missing competitor is not positive evidence for the proposed
        // person. Only enforce corroboration when a DSP enrollment exists.
        if let (Some(score), Some(f0)) = (live_score, paired_pitch) {
            // A weak spectral match needs both a neural result at least
            // one margin above the minimum and pitch within one semitone.
            // This can only veto an existing match, never create one.
            // Do not combine a lucky neural exemplar with an unrelated
            // spectral exemplar. Only the centroid can corroborate a match.
            // Keep the original competitor veto over all exemplars.
            if proposed.min(centroid) < 0.82
                && (score < 0.56 + 0.085 || f0 <= 0.0 || 12. * (pitch / f0).log2().abs() > 1.)
            {
                return Some(Some(-1.));
            }
        }
        Some(None)
    }

    fn compare(
        &self,
        space: &str,
        v: &[f64],
        pitch: f64,
        require_pitch: u8,
        dsp: Option<&[f64]>,
    ) -> Option<[f64; 3]> {
        let count = self
            .members()
            .filter(|(_, m)| m.spaces.contains_key(space))
            .count();
        if count == 0 {
            return Some([-4., 0., 0.]);
        }
        let mut scores = [f64::NEG_INFINITY; 64];
        let mut divided = [false; 64];
        let mut buf = [0.; 512];
        for (i, member) in self.members() {
            let Some(Object(row)) = member.spaces.get(space) else {
                continue;
            };
            if row.exemplars.len() > 10 {
                return None;
            }
            let f0 = row.pitch(member)?;
            let buf = &mut buf[..v.len()];
            normalize(row.vector, buf)?;
            if f0 > 0.
                && ((pitch == 0. && require_pitch != 0 && count == 1)
                    || (pitch > 0. && 12. * (pitch / f0).log2().abs() > 5.2))
            {
                continue;
            }
            let mut score = dot(v, buf);
            let mut supporting = 0;
            for raw in &row.exemplars {
                normalize(raw, buf)?;
                let example = dot(v, buf);
                supporting += usize::from(example >= 0.56);
                score = score.max(example);
            }
            divided[i] = row.exemplars.len() >= 2 && supporting * 2 <= row.exemplars.len();
            scores[i] = score;
        }
        let Some((index, score, gap)) = strongest(scores) else {
            return Some([-2., 0., 0.]);
        };
        if score < 0.56 || gap < 0.085 {
            return Some([-1., 0., 0.]);
        }
        // Veto only after ranking. Reject a marginal hit when the actual
        // examples do not agree. Never promote the runner-up instead.
        if require_pitch >= 2 && score < 0.56 + 0.085 && divided[index] {
            return Some([-1., 0., 0.]);
        }
        if let Some(vector) = dsp {
            if require_pitch >= 2
                && pitch == 0.
                && self
                    .members()
                    .any(|(i, m)| i == index && m.spaces.contains_key("dsp64"))
            {
                return Some([-1., 0., 0.]);
            }
            if pitch > 0. {
                if let Some(code) =
                    self.dsp_veto(vector, pitch, index, (require_pitch >= 2).then_some(score))?
                {
                    return Some([code, 0., 0.]);
                }
            }
        }
        Some([index as f64, score, gap])
    }
}

fn valid_inputs(raw: *const u8, len: usize, ids: *const u8, n: usize) -> bool {
    !raw.is_null()
        && !ids.is_null()
        && (1..=8 * 1024 * 1024).contains(&len)
        && (2..=16384).contains(&n)
}

/// # Safety
/// Caller provides readable JSON slices of len and n bytes respectively.
/// Returns a bitmask of enrolled spaces, or -1 to use the original decoder.
#[no_mangle]
pub unsafe extern "C" fn eva_speaker_spaces_v1(
    raw: *const u8,
    len: usize,
    ids: *const u8,
    n: usize,
) -> i32 {
    if !valid_inputs(raw, len, ids, n) {
        return -1;
    }
    std::panic::catch_unwind(|| {
        let household = Household::read(unsafe { std::slice::from_raw_parts(raw, len) }, unsafe {
            std::slice::from_raw_parts(ids, n)
        })?;
        household.spaces()
    })
    .ok()
    .flatten()
    .unwrap_or(-1)
}

/// # Safety
/// Caller provides readable JSON slices, dim input doubles and optionally 64
/// DSP doubles. Pitch mode 2 additionally requires support from a paired
/// DSP reference on live speech. Mode 3 requests the current multi-example
/// check, so a client loading a previous binary will fall back safely.
/// Output holds three disjoint writable doubles. No data escapes.
#[no_mangle]
pub unsafe extern "C" fn eva_neural_speaker_v1(
    raw: *const u8,
    len: usize,
    ids: *const u8,
    n: usize,
    space: u8,
    input: *const f64,
    dim: usize,
    pitch: f64,
    require_pitch: u8,
    dsp: *const f64,
    out: *mut f64,
) -> i32 {
    if !valid_inputs(raw, len, ids, n)
        || input.is_null()
        || out.is_null()
        || require_pitch > 3
        || (require_pitch >= 2 && dsp.is_null())
        || space == 0
        || space as usize >= SPACES.len()
        || SPACES[space as usize].1 != dim
        || (pitch != 0. && !(65.0..=380.0).contains(&pitch))
    {
        return -1;
    }
    let result = std::panic::catch_unwind(|| {
        let household = Household::read(unsafe { std::slice::from_raw_parts(raw, len) }, unsafe {
            std::slice::from_raw_parts(ids, n)
        })?;
        let v = unsafe { std::slice::from_raw_parts(input, dim) };
        let d = (!dsp.is_null()).then(|| unsafe { std::slice::from_raw_parts(dsp, 64) });
        if !v
            .iter()
            .chain(d.into_iter().flatten())
            .all(|x| x.is_finite() && x.abs() <= 1.00000001)
        {
            return None;
        }
        household.compare(SPACES[space as usize].0, v, pitch, require_pitch, d)
    });
    let Ok(Some(row)) = result else {
        return -1;
    };
    unsafe {
        std::ptr::copy_nonoverlapping(row.as_ptr(), out, 3);
    }
    0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn decimal_conversion_and_compensated_sum_match_python() {
        let raw: &RawValue = serde_json::from_str("[ 3.0, -4e0 ]").unwrap();
        let mut v = [0.; 2];
        normalize(raw, &mut v).unwrap();
        assert_eq!(v, [0.6, -0.8]);
        assert_eq!(dot(&[1., 1., 1.], &[1., 1e-20, -1.]), 1e-20);
        for bad in ["[true,0]", "[0,0]", "[1e400,0]", "[1,2,3]", "[1]"] {
            let raw: &RawValue = serde_json::from_str(bad).unwrap();
            assert!(normalize(raw, &mut v).is_none());
        }
    }

    #[test]
    fn no_active_member_no_model_or_match() {
        let raw=br#"{"contract":"EvaLocalVoiceprints/v1","profiles":{"old":{"spaces":{"sherpa192":{"vector":[1,2]}}}}}"#;
        let h = Household::read(raw, br#"["active"]"#).unwrap();
        assert_eq!(h.spaces(), Some(0));
        assert_eq!(
            h.compare("sherpa192", &[0.; 192], 0., 0, None),
            Some([-4., 0., 0.])
        );
        assert!(Household::read(br#"["EvaLocalVoiceprints/v1",{}]"#, b"[]").is_none());
        assert!(Household::read(
            br#"{"contract":"EvaLocalVoiceprints/v1","profiles":{"old":[{}]}}"#,
            b"[]"
        )
        .is_none());
    }

    #[test]
    fn wrong_dimension_cannot_publish_output() {
        let mut output = [999.; 3];
        let input = [0.; 192];
        let rc = unsafe {
            eva_neural_speaker_v1(
                b"{}".as_ptr(),
                2,
                b"[]".as_ptr(),
                2,
                4,
                input.as_ptr(),
                input.len(),
                0.,
                0,
                std::ptr::null(),
                output.as_mut_ptr(),
            )
        };
        assert_eq!(rc, -1);
        assert_eq!(output, [999.; 3]);
    }
}

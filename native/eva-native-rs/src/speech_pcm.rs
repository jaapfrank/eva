//! PCM work shared by Silero detection, Sherpa embedding and playback.
//! No audio is retained. The detector's zero margins never enter the evidence.
use std::slice;

pub(super) const MAX_CLIP: usize = 320_000;
const MAX_PLAYBACK: usize = 8 * 1024 * 1024;
const FRAME: usize = 640; // 20 ms of 16 kHz s16le

pub(super) fn samples(raw: &[u8]) -> impl Iterator<Item = i16> + '_ {
    raw.chunks_exact(2)
        .map(|p| i16::from_le_bytes([p[0], p[1]]))
}

pub(super) fn gain(raw: &[u8], target: f64, upper: f64, lower: f64, ceiling: f64) -> Option<f64> {
    let (mut count, mut energy, mut peak) = (0u64, 0u64, 0u16);
    for value in samples(raw) {
        let abs = value.unsigned_abs();
        peak = peak.max(abs);
        if abs >= 220 {
            count += 1;
            energy += u64::from(abs).pow(2);
        }
    }
    if count < 32 || peak < 250 {
        return None;
    }
    let rms = (energy as f64 / count as f64).sqrt();
    let mut gain = lower.max(upper.min(target / rms));
    if f64::from(peak) * gain > ceiling {
        gain = gain.min(ceiling / f64::from(peak));
    }
    (!(0.94..=1.06).contains(&gain)).then_some(gain)
}

pub(super) fn scaled(sample: i16, gain: f64) -> i16 {
    (f64::from(sample) * gain)
        .round_ties_even()
        .clamp(-32767., 32767.) as i16
}

/// # Safety
/// Caller supplies len readable bytes and len non-overlapping writable bytes.
/// Return 1 when output is filled, 0 for unchanged input, -1 for fallback.
#[no_mangle]
pub unsafe extern "C" fn eva_speech_level_v1(
    raw: *const u8,
    len: usize,
    target: f64,
    upper: f64,
    lower: f64,
    ceiling: f64,
    output: *mut u8,
) -> i32 {
    if raw.is_null()
        || output.is_null()
        || !(64..=MAX_PLAYBACK).contains(&len)
        || len % 2 != 0
        || ![target, upper, lower, ceiling]
            .iter()
            .all(|v| v.is_finite() && *v >= 0.)
    {
        return -1;
    }
    let pcm = unsafe { slice::from_raw_parts(raw, len) };
    let Some(multiplier) = gain(pcm, target, upper, lower, ceiling) else {
        return 0;
    };
    let out = unsafe { slice::from_raw_parts_mut(output, len) };
    apply_gain(pcm, out, multiplier);
    1
}

pub(super) fn apply_gain(pcm: &[u8], out: &mut [u8], multiplier: f64) {
    for (sample, dest) in samples(pcm).zip(out.chunks_exact_mut(2)) {
        dest.copy_from_slice(&scaled(sample, multiplier).to_le_bytes());
    }
}

/// # Safety
/// Input contains len readable bytes. Output contains capacity writable aligned
/// floats, disjoint from the input. Return 0 for silence, 1 for valid audio.
#[no_mangle]
pub unsafe extern "C" fn eva_sherpa_input_v1(
    raw: *const u8,
    len: usize,
    detector: u8,
    margin: usize,
    output: *mut f32,
    capacity: usize,
) -> i32 {
    if raw.is_null()
        || output.is_null()
        || !(6400..=MAX_CLIP).contains(&len)
        || len % 2 != 0
        || detector > 1
        || !matches!(margin, 0 | 2560)
        || (detector == 0 && margin != 0)
        || capacity != len / 2 + 2 * margin
    {
        return -1;
    }
    let pcm = unsafe { slice::from_raw_parts(raw, len) };
    let out = unsafe { slice::from_raw_parts_mut(output, capacity) };
    i32::from(prepare(pcm, detector == 1, margin, out))
}

/// The detector and embedding bridge share identical gain and silence rules.
pub(super) fn prepare(pcm: &[u8], detector: bool, margin: usize, out: &mut [f32]) -> bool {
    let capacity = out.len();
    let multiplier = if detector {
        gain(pcm, 4800., 5., 0.35, 29500.)
    } else {
        None
    };
    let adjusted = |x| multiplier.map_or(x, |g| scaled(x, g));
    let peak = samples(pcm)
        .map(|v| adjusted(v).unsigned_abs())
        .max()
        .unwrap_or_default();
    if peak < 320 {
        return false;
    }
    let amplitude = if !detector && peak < 16000 {
        5f64.min(20000. / f64::from(peak))
    } else {
        1.
    };
    let scale = amplitude / 32768.;
    out[..margin].fill(0.);
    out[capacity - margin..].fill(0.);
    for (dest, sample) in out[margin..capacity - margin].iter_mut().zip(samples(pcm)) {
        *dest = (f64::from(adjusted(sample)) * scale).clamp(-1., 1.) as f32;
    }
    true
}

pub(super) fn edges(pcm: &[u8]) -> (usize, usize) {
    let power = |part: &[u8]| {
        let energy: i64 = samples(part).map(|s| i64::from(s).pow(2)).sum();
        energy as f64 / (part.len() / 2) as f64
    };
    let peak = pcm.chunks(FRAME).map(power).fold(0., f64::max);
    let active = |part: &[u8]| power(part) >= peak * (0.04 * 0.04);
    let start = pcm.chunks(FRAME).position(active).unwrap_or_default() * FRAME;
    let end =
        ((pcm.chunks(FRAME).rposition(active).unwrap_or_default() + 1) * FRAME).min(pcm.len());
    if end.saturating_sub(start) >= 8000 {
        (start, end)
    } else {
        (0, pcm.len())
    }
}

/// # Safety
/// Input contains len readable bytes. Bounds points to two writable aligned
/// size_t slots. Offsets refer to real samples in this clip only.
#[no_mangle]
pub unsafe extern "C" fn eva_speaker_edges_v1(
    raw: *const u8,
    len: usize,
    bounds: *mut usize,
) -> i32 {
    if raw.is_null() || bounds.is_null() || !(8000..=MAX_CLIP).contains(&len) || len % 2 != 0 {
        return -1;
    }
    let (start, end) = edges(unsafe { slice::from_raw_parts(raw, len) });
    unsafe {
        bounds.write(start);
        bounds.add(1).write(end);
    }
    0
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn edges_preserve_internal_silence_and_short_evidence() {
        let mut clip = vec![0; FRAME * 20];
        clip[FRAME * 2 + 1] = 100;
        clip[FRAME * 14 + 1] = 100;
        assert_eq!(edges(&clip), (2 * FRAME, 15 * FRAME));
        clip[FRAME * 14 + 1] = 0;
        assert_eq!(edges(&clip), (0, clip.len()));
    }

    #[test]
    fn normalization_rounds_ties_even_and_handles_full_scale() {
        assert_eq!(scaled(3, 0.5), 2);
        assert_eq!(scaled(-5, 0.5), -2);
        assert_eq!(scaled(i16::MIN, 2.), -32767);
        assert!(gain(&[0; 6400], 4800., 5., 0.35, 29500.).is_none());
    }

    #[test]
    fn invalid_float_capacity_and_margin_do_not_write() {
        let src = [0; 6400];
        let mut dst = [1f32; 3200];
        for (detector, margin) in [(1, 2560), (0, 1), (3, 0)] {
            assert_eq!(
                unsafe {
                    eva_sherpa_input_v1(
                        src.as_ptr(),
                        src.len(),
                        detector,
                        margin,
                        dst.as_mut_ptr(),
                        dst.len(),
                    )
                },
                -1
            );
        }
        assert_eq!(dst, [1f32; 3200]);
    }
}

pub(super) fn peak(raw: &[u8]) -> u16 {
    samples(raw)
        .map(i16::unsigned_abs)
        .max()
        .unwrap_or_default()
}

/// Maximum absolute amplitude for wake, transcription and playback.
/// # Safety
/// Caller supplies len readable bytes, ending at a whole sample.
#[no_mangle]
pub unsafe extern "C" fn eva_pcm_peak_v1(raw: *const u8, len: usize) -> i32 {
    if raw.is_null() || len > MAX_PLAYBACK || len % 2 != 0 {
        return -1;
    }
    i32::from(peak(unsafe { slice::from_raw_parts(raw, len) }))
}

pub(super) fn wake_factor(original: u16) -> Option<f64> {
    (320..18000)
        .contains(&original)
        .then(|| (21000. / f64::from(original)).min(6.))
}

/// Write Whisper input directly without materialising a second PCM buffer.
/// Preserve the integer truncation used by Vosk and the original quiet gate.
/// # Safety
/// Caller supplies len readable bytes and capacity disjoint, aligned f32 slots.
#[no_mangle]
pub unsafe extern "C" fn eva_whisper_input_v1(
    raw: *const u8,
    len: usize,
    output: *mut f32,
    capacity: usize,
) -> i32 {
    if raw.is_null()
        || output.is_null()
        || !(4..=640_000).contains(&len)
        || len % 2 != 0
        || capacity != len / 2
    {
        return -1;
    }
    let input = unsafe { slice::from_raw_parts(raw, len) };
    let out = unsafe { slice::from_raw_parts_mut(output, capacity) };
    i32::from(whisper(input, out))
}

pub(super) fn whisper(input: &[u8], out: &mut [f32]) -> u16 {
    let original = peak(input);
    let factor = wake_factor(original);
    for (sample, dest) in samples(input).zip(out) {
        let value = factor.map_or(sample, |gain| (f64::from(sample) * gain) as i16);
        *dest = f32::from(value) / 32768.;
    }
    original
}

#[test]
fn whisper_keeps_peak_and_truncates_before_scaling() {
    let mut out = [3_f32; 2];
    let input = [0xffu8, 0xff, 0x10, 0x27];
    let run = |out: &mut [f32]| unsafe {
        eva_whisper_input_v1(input.as_ptr(), input.len(), out.as_mut_ptr(), out.len())
    };
    assert_eq!(run(&mut out[..1]), -1);
    assert_eq!(out, [3., 3.]);
    assert_eq!(run(&mut out), 10000);
    assert_eq!(out, [-2. / 32768., 21000. / 32768.]);
}

/// Far-field gain for the offline decoder. Preserve the *original* peak for
/// the separate quiet-wake and prompt-echo checks. Truncate toward zero.
/// # Safety
/// Caller supplies len readable bytes and len non-overlapping writable bytes.
/// The output is populated only when the original peak is in 320..18000.
#[no_mangle]
pub unsafe extern "C" fn eva_wake_gain_v1(raw: *const u8, len: usize, output: *mut u8) -> i32 {
    if raw.is_null() || output.is_null() || !(4..=640_000).contains(&len) || len % 2 != 0 {
        return -1;
    }
    let input = unsafe { slice::from_raw_parts(raw, len) };
    let original = peak(input);
    if let Some(factor) = wake_factor(original) {
        let out = unsafe { slice::from_raw_parts_mut(output, len) };
        apply_wake(input, out, factor);
    }
    i32::from(original)
}

pub(super) fn apply_wake(input: &[u8], out: &mut [u8], factor: f64) {
    for (sample, dest) in samples(input).zip(out.chunks_exact_mut(2)) {
        dest.copy_from_slice(&((f64::from(sample) * factor) as i16).to_le_bytes());
    }
}

/// Bound internal digital zeros without deciding whether a pending run is a
/// trailing pause. Only an actual signal commits a removal. The caller emits
/// the remaining tail on EOF and discards it on cancellation.
/// # Safety
/// Caller supplies len readable bytes, len writable bytes and four aligned
/// writable u64 counters (seen, zeros, pending, removed), all disjoint.
#[no_mangle]
pub unsafe extern "C" fn eva_pcm_cadence_v1(
    raw: *const u8,
    len: usize,
    limit: u64,
    state: *mut u64,
    output: *mut u8,
) -> isize {
    if raw.is_null() || state.is_null() || output.is_null() || len > MAX_PLAYBACK || len % 2 != 0 {
        return -1;
    }
    let counters = unsafe { slice::from_raw_parts_mut(state, 4) };
    let pcm = unsafe { slice::from_raw_parts(raw, len) };
    let out = unsafe { slice::from_raw_parts_mut(output, len) };
    cadence(pcm, limit, counters, out)
}

pub(super) fn cadence(pcm: &[u8], limit: u64, counters: &mut [u64], out: &mut [u8]) -> isize {
    let len = pcm.len();
    let mut seen = counters[0];
    let mut zeros = counters[1];
    let mut pending = counters[2];
    let mut removed = counters[3];
    let count = (len / 2) as u64;
    if seen > 1
        || pending > zeros
        || (seen == 0 && zeros > 0)
        || zeros.checked_add(count).is_none()
        || removed
            .checked_add(pending)
            .and_then(|n| n.checked_add(count))
            .is_none()
    {
        return -1;
    }
    let mut used = 0;
    for pair in pcm.chunks_exact(2) {
        if pair != [0, 0] {
            seen = 1;
            removed += pending;
            pending = 0;
            zeros = 0;
        } else if seen != 0 {
            zeros += 1;
            if zeros > limit {
                pending += 1;
                continue;
            }
        }
        out[used..used + 2].copy_from_slice(pair);
        used += 2;
    }
    counters.copy_from_slice(&[seen, zeros, pending, removed]);
    used as isize
}

#[cfg(test)]
mod playback_tests {
    use super::*;

    #[test]
    fn wake_gain_boundaries_and_negative_full_scale() {
        for value in [i16::MIN, -18000, -17999, -3501, 0, 319, 320, 17999, 18000] {
            let pcm = [value, -123].map(i16::to_le_bytes).concat();
            let mut out = [42; 4];
            let original = unsafe { eva_wake_gain_v1(pcm.as_ptr(), pcm.len(), out.as_mut_ptr()) };
            assert_eq!(original, unsafe {
                eva_pcm_peak_v1(pcm.as_ptr(), pcm.len())
            });
            assert_eq!(original, i32::from(value).abs().max(123));
            if (320..18000).contains(&original) {
                let gain = (21000. / f64::from(original)).min(6.);
                assert_eq!(out[2..], ((-123. * gain) as i16).to_le_bytes());
            } else {
                assert_eq!(out, [42; 4]);
            }
        }
    }

    #[test]
    fn cadence_commits_only_on_a_signal_and_rejects_bad_state() {
        let mut state = [0; 4];
        let mut out = [0; 10];
        let pcm = [0, 0, 1, 0, 0, 0, 0, 0, 0, 0];
        let push = |c: &mut [u64; 4], output: &mut [u8; 10], n| unsafe {
            eva_pcm_cadence_v1(pcm.as_ptr(), n, 1, c.as_mut_ptr(), output.as_mut_ptr())
        };
        assert_eq!(push(&mut state, &mut out, 10), 6);
        assert_eq!(state, [1, 3, 2, 0]);
        assert_eq!(push(&mut state, &mut out, 4), 2);
        assert_eq!(&out[..2], &[1, 0]);
        assert_eq!(state, [1, 0, 0, 3]);
        assert_eq!(push(&mut state, &mut out, 3), -1);
        state[1] = u64::MAX;
        assert_eq!(push(&mut state, &mut out, 2), -1);
        assert_eq!(state, [1, u64::MAX, 0, 3]);
    }
}

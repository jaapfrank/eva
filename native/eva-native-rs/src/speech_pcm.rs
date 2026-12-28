//! PCM work shared by Silero detection, Sherpa embedding and playback.
//! No audio is retained. The detector's zero margins never enter the evidence.
use std::slice;

pub(super) const MAX_CLIP: usize = 320_000;
const MAX_PLAYBACK: usize = 8 * 1024 * 1024;
const FRAME: usize = 640; // 20 ms of 16 kHz s16le

fn samples(raw: &[u8]) -> impl Iterator<Item = i16> + '_ {
    raw.chunks_exact(2)
        .map(|p| i16::from_le_bytes([p[0], p[1]]))
}

fn gain(raw: &[u8], target: f64, upper: f64, lower: f64, ceiling: f64) -> Option<f64> {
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

fn scaled(sample: i16, gain: f64) -> i16 {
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
    for (sample, dest) in samples(pcm).zip(out.chunks_exact_mut(2)) {
        dest.copy_from_slice(&scaled(sample, multiplier).to_le_bytes());
    }
    1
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

fn edges(pcm: &[u8]) -> (usize, usize) {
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

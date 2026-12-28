//! Synchronous use of the already-loaded Sherpa-ONNX detector. Quiet margins
//! are detector context only. Only bytes from this utterance can leave.
use super::speech_pcm::{prepare, MAX_CLIP};
use std::ffi::c_void;

const FRAME: usize = 512;
const MARGIN: usize = 2560;
const MIN_SPEECH: usize = 4000; // 250 ms, in samples
const MAX_SEGMENTS: usize = 1024; // Over three times the maximum number of windows

#[repr(C)]
struct SpeechSegment {
    start: i32,
    samples: *const f32,
    n: i32,
}

type Action = unsafe extern "C" fn(*mut c_void);

/// Borrowed C functions, in the same order as the ctypes table. Do not retain.
#[repr(C)]
pub struct SileroApi {
    reset: Option<Action>,
    accept: Option<unsafe extern "C" fn(*mut c_void, *const f32, i32)>,
    flush: Option<Action>,
    empty: Option<unsafe extern "C" fn(*mut c_void) -> i32>,
    front: Option<unsafe extern "C" fn(*mut c_void) -> *const SpeechSegment>,
    destroy: Option<unsafe extern "C" fn(*const SpeechSegment)>,
    pop: Option<Action>,
}

struct Reset(*mut c_void, Action);
impl Drop for Reset {
    fn drop(&mut self) {
        unsafe { (self.1)(self.0) };
    }
}

#[derive(Default)]
struct Selection {
    spans: Vec<(usize, usize)>,
    count: usize,
}

impl Selection {
    fn add(&mut self, start: i32, n: i32, margin: usize, original: usize) {
        // Widen before subtracting padding or adding the length. The detector
        // can report negative starts and a final span beyond the last window.
        let first = i64::from(start) - margin as i64;
        let end = (first + i64::from(n)).min(original as i64);
        let begin = first.max(0);
        if begin < end {
            self.spans.push((begin as usize, end as usize));
        }
    }

    fn finish(&mut self) {
        self.spans.sort_unstable();
        let mut previous = 0;
        self.spans.retain_mut(|(begin, end)| {
            *begin = (*begin).max(previous);
            if *begin >= *end {
                return false;
            }
            self.count += *end - *begin;
            previous = *end;
            true
        });
    }

    fn copy(&self, pcm: &[u8], out: &mut [u8]) -> usize {
        let mut written = 0;
        for &(start, end) in &self.spans {
            let part = &pcm[start * 2..end * 2];
            out[written..written + part.len()].copy_from_slice(part);
            written += part.len();
        }
        written
    }
}

/// # Safety
/// Caller holds exclusive access to a valid Sherpa detector and its C API for
/// this entire call. Each non-null Front result is owned until Destroy.
unsafe fn detect(
    api: &SileroApi,
    vad: *mut c_void,
    audio: &[f32],
    margin: usize,
) -> Option<Selection> {
    let (reset, accept, flush, empty, front, destroy, pop) = (
        api.reset?,
        api.accept?,
        api.flush?,
        api.empty?,
        api.front?,
        api.destroy?,
        api.pop?,
    );
    let mut result = Selection::default();
    let original = audio.len();
    unsafe {
        reset(vad);
        let _finally = Reset(vad, reset);
        // Reject stale segments if a faulty detector failed to reset.
        if empty(vad) != 1 {
            return None;
        }
        // The retry adds five complete quiet windows at the front. Join the
        // final partial frame to trailing silence without allocating another
        // padded clip or changing the C detector's window boundaries.
        let total = original + margin * 2;
        for offset in (0..total).step_by(FRAME) {
            let count = FRAME.min(total - offset);
            let start = offset.saturating_sub(margin).min(original);
            let end = (offset + count).saturating_sub(margin).min(original);
            let real = &audio[start..end];
            if real.len() == count {
                accept(vad, real.as_ptr(), count as i32);
            } else {
                let mut padded = [0.; FRAME];
                padded[..real.len()].copy_from_slice(real);
                accept(vad, padded.as_ptr(), count as i32);
            }
        }
        flush(vad);
        for index in 0..=MAX_SEGMENTS {
            match empty(vad) {
                1 => {
                    result.finish();
                    return Some(result);
                }
                0 if index < MAX_SEGMENTS => {}
                _ => break,
            }
            let ptr = front(vad);
            if !ptr.is_null() {
                let (start, n) = ((*ptr).start, (*ptr).n);
                destroy(ptr);
                result.add(start, n, margin, original);
            }
            pop(vad);
        }
    }
    // A non-draining queue cannot be passed to the unbounded legacy loop.
    None
}

/// # Safety
/// Caller supplies live, synchronous C functions from the same Sherpa library
/// as the detector, holds the detector lock throughout, and provides disjoint
/// buffers of len input bytes and capacity initialized float samples. Once
/// detection finishes, overwrite the scratch prefix with selected PCM. Return
/// bytes written. -1 permits fallback before touching the detector. An invalid
/// detector result is treated as no confirmed speech.
#[no_mangle]
pub unsafe extern "C" fn eva_silero_vad_v1(
    api: *const SileroApi,
    vad: *mut c_void,
    raw: *const u8,
    len: usize,
    scratch: *mut f32,
    capacity: usize,
) -> i32 {
    if api.is_null()
        || vad.is_null()
        || raw.is_null()
        || scratch.is_null()
        || !scratch.is_aligned()
        || !(6400..=MAX_CLIP).contains(&len)
        || len % 2 != 0
    {
        return -1;
    }
    let n = len / 2;
    if capacity != n {
        return -1;
    }
    let api = unsafe { &*api };
    std::panic::catch_unwind(|| {
        let pcm = unsafe { std::slice::from_raw_parts(raw, len) };
        let audio = unsafe { std::slice::from_raw_parts_mut(scratch, capacity) };
        if !prepare(pcm, true, 0, audio) {
            return Some(0);
        }
        let mut selected = unsafe { detect(api, vad, audio, 0) }?;
        if n >= MIN_SPEECH && selected.count < MIN_SPEECH {
            let retry = unsafe { detect(api, vad, audio, MARGIN) }?;
            if retry.count > selected.count {
                selected = retry;
            }
        }
        // The detector has reset. No sample reference survives this point.
        let out = unsafe { std::slice::from_raw_parts_mut(scratch.cast::<u8>(), len) };
        Some(selected.copy(pcm, out) as i32)
    })
    .ok()
    .flatten()
    .unwrap_or(0)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn clips_both_edges_and_never_counts_overlaps_twice() {
        let mut s = Selection::default();
        for (start, n) in [(7, 9), (0, 5), (2, 4), (-3, 5), (4, -1), (i32::MAX, 1)] {
            s.add(start, n, 0, 10);
        }
        s.add(i32::MIN, i32::MAX, MARGIN, 10);
        s.finish();
        assert_eq!(s.spans, [(0, 2), (2, 5), (5, 6), (7, 10)]);
        assert_eq!(s.count, 9);
        let mut out = [0; 20];
        assert_eq!(s.copy(b"0123456789abcdefghij", &mut out), 18);
        assert_eq!(&out[..18], b"0123456789abefghij");
    }

    #[test]
    fn retry_padding_never_contributes_to_speech() {
        let mut s = Selection::default();
        s.add(0, MARGIN as i32, MARGIN, 4000);
        s.add((MARGIN + 4000) as i32, MARGIN as i32, MARGIN, 4000);
        s.add((MARGIN - 5) as i32, 11, MARGIN, 4000);
        s.finish();
        assert_eq!(s.spans, [(0, 6)]);
        assert_eq!(s.count, 6);
    }
}

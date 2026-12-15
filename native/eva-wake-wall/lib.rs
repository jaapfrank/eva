//! Offline inference for one Web Worker. No microphone, network or filesystem imports.
mod features;

const SAMPLES: usize = 63 * 320 + 400;
const PARAMS: usize = (24 * 5 + 1) * 32 + (32 * 5 + 1) * 48 + 2 * (48 * 3 + 1) * 48 + 48 * 4 + 1;

// Each worker owns a separate, single-threaded WebAssembly instance. The host writes
// PCM and weights only between calls. No pointers or audio are returned to the page.
static mut INPUT: [i16; SAMPLES] = [0; SAMPLES];
static mut WEIGHTS: [f32; PARAMS] = [0.; PARAMS];

#[no_mangle]
pub extern "C" fn input_ptr() -> *mut i16 {
    std::ptr::addr_of_mut!(INPUT).cast()
}

#[no_mangle]
pub extern "C" fn model_ptr() -> *mut f32 {
    std::ptr::addr_of_mut!(WEIGHTS).cast()
}

#[no_mangle]
pub extern "C" fn model_bytes() -> usize {
    PARAMS * 4
}

// Same-padding convolution with folded batch normalization, ReLU and max-pooling.
// Accumulate contiguous time slices. Each layer halves the number of frames.
fn block<const C: usize, const D: usize, const K: usize, const T: usize>(
    input: &[f32],
    out: &mut [f32],
    params: &mut &[f32],
) {
    let (weights, rest) = params.split_at(D * C * K);
    let (bias, rest) = rest.split_at(D);
    *params = rest;
    for d in 0..D {
        let mut sum = [bias[d]; T];
        for c in 0..C {
            let samples = &input[c * T..(c + 1) * T];
            for tap in 0..K {
                let w = weights[(d * C + c) * K + tap];
                let left = (K / 2).saturating_sub(tap);
                let right = tap.saturating_sub(K / 2);
                for (acc, &x) in sum[left..T - right].iter_mut().zip(&samples[right..]) {
                    *acc += w * x;
                }
            }
        }
        for t in 0..T / 2 {
            out[d * (T / 2) + t] = sum[2 * t].max(sum[2 * t + 1]).max(0.);
        }
    }
}

fn classify(pcm: &[i16], mut params: &[f32]) -> f32 {
    let mut a = [0.; 24 * 64];
    let mut b = [0.; 32 * 32];
    features::features(pcm, &mut a);
    block::<24, 32, 5, 64>(&a, &mut b, &mut params);
    block::<32, 48, 5, 32>(&b, &mut a, &mut params);
    block::<48, 48, 3, 16>(&a, &mut b, &mut params);
    block::<48, 48, 3, 8>(&b, &mut a, &mut params);
    params[192]
        + a.iter()
            .zip(&params[..192])
            .map(|(x, w)| x * w)
            .sum::<f32>()
}

#[no_mangle]
pub extern "C" fn score(len: usize) -> f32 {
    if !(3200..=SAMPLES).contains(&len) {
        return f32::NEG_INFINITY;
    }
    // SAFETY: single-threaded, non-reentrant wasm32 worker with no host imports.
    unsafe {
        let input = std::slice::from_raw_parts(input_ptr(), len);
        let weights = std::slice::from_raw_parts(model_ptr(), PARAMS);
        classify(input, weights)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn padding_and_pooling() {
        let mut out = [0.; 2];
        let mut params: &[f32] = &[1., 2., -3., 1., 9.];
        block::<1, 1, 3, 4>(&[1., 2., 3., 4.], &mut out, &mut params);
        assert_eq!(out, [0., 12.]);
        assert_eq!(params, &[9.]);
    }

    #[test]
    fn reject_invalid_windows() {
        assert!(!score(SAMPLES + 1).is_finite());
        assert!(!score(0).is_finite());
    }
}

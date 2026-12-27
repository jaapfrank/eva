//! Log-mel input for the wall wake-word model. No host math imports or heap.

const FRAMES: usize = 64;
const BANDS: usize = 24;
const HOP: usize = 320;
const WINDOW: usize = 400;
const FFT: usize = 512;
type Complex = (f64, f64);

// Generate the tables once per call to keep the WebAssembly payload small.
fn hann() -> [f64; WINDOW] {
    const STEP: f64 = 0.9998760133359882; // cos(2π / 399)
    let mut window = [0.0; WINDOW];
    let (mut prev, mut cos) = (STEP, 1.0);
    for i in 0..WINDOW / 2 {
        window[i] = (1.0 - cos) * (0.5 / 32768.0);
        window[WINDOW - 1 - i] = window[i];
        (prev, cos) = (cos, 2.0 * STEP * cos - prev);
    }
    window
}

fn roots() -> [Complex; FFT / 2] {
    // exp(-2πi / 512)
    let (c, s) = (0.9999247018391445, -0.012271538285719925);
    let mut table = [(0.0, 0.0); FFT / 2];
    let (mut re, mut im) = (1.0, 0.0);
    for v in &mut table {
        *v = (re, im);
        (re, im) = (re * c - im * s, re * s + im * c);
    }
    table
}

// In-place radix-2 FFT on bit-reversed input.
fn fft(data: &mut [Complex; FFT], roots: &[Complex; FFT / 2]) {
    let mut width = 2;
    while width <= FFT {
        let step = FFT / width;
        for block in data.chunks_exact_mut(width) {
            let (left, right) = block.split_at_mut(width / 2);
            for (i, (a, b)) in left.iter_mut().zip(right).enumerate() {
                let (c, s) = roots[i * step];
                let (re, im) = (b.0 * c - b.1 * s, b.0 * s + b.1 * c);
                *b = (a.0 - re, a.1 - im);
                *a = (a.0 + re, a.1 + im);
            }
        }
        width *= 2;
    }
}

// Equally spaced in ln(1 + Hz/700), expressed in fractional FFT bins.
fn mel_edges() -> [f64; BANDS + 2] {
    const RATIO: f64 = 1.0992066309199215; // ((7600+700)/(80+700))^(1/25)
    let mut edges = [0.0; BANDS + 2];
    let mut shifted_hz = 780.0;
    for edge in &mut edges {
        *edge = (shifted_hz - 700.0) * (FFT as f64 / 16000.0);
        shifted_hz *= RATIO;
    }
    edges
}

// The energy floor guarantees a positive normal f64. Reduce the mantissa
// to [1/√2, √2] so ln(m) = 2 atanh(z) with |z| < 0.172.
fn log_energy(energy: f64) -> f32 {
    let bits = energy.max(1e-10).to_bits();
    let mut power = (bits >> 52) as i32 - 1023;
    let mut m = f64::from_bits((bits & ((1 << 52) - 1)) | 1.0f64.to_bits());
    if m > core::f64::consts::SQRT_2 {
        power += 1;
        m *= 0.5;
    }
    let z = (m - 1.0) / (m + 1.0);
    let square = z * z;
    let mut sum = 1.0 / 11.0;
    for denominator in [9.0, 7.0, 5.0, 3.0, 1.0] {
        sum = 1.0 / denominator + square * sum;
    }
    (power as f64 * core::f64::consts::LN_2 + 2.0 * z * sum) as f32
}

/// Consume up to 20,560 mono 16 kHz samples, zero-padding on the right.
/// The CNN expects 24 contiguous rows of 64 frames, normalized together.
pub fn features(pcm: &[i16], out: &mut [f32; BANDS * FRAMES]) {
    let window = hann();
    let roots = roots();
    let edges = mel_edges();
    let mut data = [(0.0, 0.0); FFT];
    let mut peak = f32::NEG_INFINITY;
    for frame in 0..FRAMES {
        data.fill((0.0, 0.0));
        let input = pcm.get(frame * HOP..).unwrap_or_default();
        for (i, (&x, &w)) in input.iter().zip(&window).enumerate() {
            data[i.reverse_bits() >> (usize::BITS - FFT.ilog2())].0 = x as f64 * w;
        }
        fft(&mut data, &roots);
        for (band, edge) in edges.windows(3).enumerate() {
            let (lo, mid, hi) = (edge[0], edge[1], edge[2]);
            let rise = 1.0 / (mid - lo);
            let fall = 1.0 / (hi - mid);
            let mut energy = 0.0;
            for k in lo as usize + 1..=hi as usize {
                let (re, im) = data[k];
                let weight = ((k as f64 - lo) * rise).min((hi - k as f64) * fall);
                energy += (re * re + im * im) * weight;
            }
            let value = log_energy(energy);
            out[band * FRAMES + frame] = value;
            peak = peak.max(value);
        }
    }
    for value in out {
        *value = ((*value - peak) / 5.0 + 1.0).clamp(-2.0, 1.0);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const SAMPLES: usize = (FRAMES - 1) * HOP + WINDOW;

    #[test]
    fn silent_input_has_no_contrast() {
        let mut out = [f32::NAN; FRAMES * BANDS];
        features(&[], &mut out);
        // All energies are at the same floor and thus equal to the peak.
        assert!(out.iter().all(|&x| x == 1.0));
    }

    #[test]
    fn right_padding_and_truncation_preserve_frame_alignment() {
        let mut samples = [0; SAMPLES + 100];
        samples[199] = i16::MIN;
        let mut short = [0.0; FRAMES * BANDS];
        let mut long = [0.0; FRAMES * BANDS];
        features(&samples[..200], &mut short);
        samples[SAMPLES..].fill(i16::MAX);
        features(&samples, &mut long);
        assert_eq!(short, long);
        for band in short.chunks_exact(FRAMES) {
            assert!(band[0] > -2.0);
            assert!(band[1..].iter().all(|&x| x == -2.0));
        }
    }

    #[test]
    fn matches_numpy_reference_across_bands_and_frames() {
        let samples: [i16; SAMPLES] =
            core::array::from_fn(|i| ((i * 1483 + 403) % 31007) as i16 - 15600);
        let mut out = [0.0; FRAMES * BANDS];
        features(&samples, &mut out);
        // Float64 reference: np.hanning(400), abs(np.fft.rfft(x, 512))**2,
        // unnormalized linear triangles at the 26 mel-spaced edges.
        for (band, frame, expected) in [
            (0, 0, -0.31702796),
            (0, 14, -0.3496878),
            (1, 8, -0.6445265),
            (4, 16, -0.46878663),
            (5, 47, 0.8635602),
            (6, 12, 0.99997383),
            (7, 34, -0.2062565),
            (11, 18, 0.35789782),
            (14, 0, 0.35932288),
            (20, 13, 0.2866678),
            (23, 63, 0.32367146),
        ] {
            let actual = out[band * FRAMES + frame];
            assert!(
                (actual - expected).abs() < 1e-6,
                "band {band}, frame {frame}"
            );
        }
    }
}

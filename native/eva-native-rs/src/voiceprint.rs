//! Eva's 64-component voice features. One input slice, no per-frame FFI.
use std::f64::consts::PI;
use std::sync::OnceLock;

pub fn fft_power_spectrum_512(windowed: &[f64; 512]) -> [f64; 257] {
    let mut re_buf = [0.0f64; 512];
    let mut im_buf = [0.0f64; 512];
    for i in 0..512usize {
        let rev = i.reverse_bits() >> (usize::BITS - 9);
        re_buf[i] = windowed[rev];
    }
    let mut length = 2usize;
    while length <= 512 {
        let half = length / 2;
        let angle = -2.0 * PI / (length as f64);
        let wlen_r = angle.cos();
        let wlen_i = angle.sin();
        let mut start = 0usize;
        while start < 512 {
            let mut wr = 1.0f64;
            let mut wi = 0.0f64;
            for j in 0..half {
                let u_idx = start + j;
                let v_idx = u_idx + half;
                let vr = re_buf[v_idx] * wr - im_buf[v_idx] * wi;
                let vi = re_buf[v_idx] * wi + im_buf[v_idx] * wr;
                let ur = re_buf[u_idx];
                let ui = im_buf[u_idx];
                re_buf[u_idx] = ur + vr;
                im_buf[u_idx] = ui + vi;
                re_buf[v_idx] = ur - vr;
                im_buf[v_idx] = ui - vi;
                let next_wr = wr * wlen_r - wi * wlen_i;
                wi = wr * wlen_i + wi * wlen_r;
                wr = next_wr;
            }
            start += length;
        }
        length <<= 1;
    }
    let mut out = [0.0f64; 257];
    for k in 0..257 {
        out[k] = re_buf[k] * re_buf[k] + im_buf[k] * im_buf[k];
    }
    out
}

pub(super) fn pitch_correlations(frame: &[u8], out: &mut [f64]) {
    let mut samples = [0i64; 512];
    for (sample, bytes) in samples.iter_mut().zip(frame.chunks_exact(2)) {
        *sample = i16::from_le_bytes([bytes[0], bytes[1]]) as i64;
    }
    // Products of i16 samples and their 256-term sums are exact in both
    // i64 and the reference Python floats. Multiply norms only after casting.
    let reference = &samples[..256];
    let norm: i64 = reference.iter().map(|x| x * x).sum();
    if norm <= 1 {
        out.fill(0.0);
        return;
    }
    let mut shifted_norm: i64 = samples[44..300].iter().map(|x| x * x).sum();
    for (lag, value) in (44..=222).zip(out) {
        let shifted = &samples[lag..lag + 256];
        let dot: i64 = reference.iter().zip(shifted).map(|(x, y)| x * y).sum();
        *value = dot as f64 / (norm as f64 * shifted_norm.max(1) as f64).sqrt();
        let entering = samples[lag + 256];
        shifted_norm += entering * entering - shifted[0] * shifted[0];
    }
}

struct Tables {
    window: [f64; 512],
    filters: [Vec<(usize, f64)>; 24],
    basis: [[f64; 24]; 16],
}

fn tables() -> &'static Tables {
    static TABLES: OnceLock<Tables> = OnceLock::new();
    TABLES.get_or_init(|| {
        let mel = |hz: f64| 2595.0 * (1.0 + hz / 700.0).log10();
        let bin = |i: usize| {
            let m = mel(80.0) + i as f64 * (mel(7600.0) - mel(80.0)) / 25.0;
            let hz = 700.0 * (10.0_f64.powf(m / 2595.0) - 1.0);
            ((513.0 * hz / 16000.0) as usize).clamp(1, 256)
        };
        Tables {
            window: std::array::from_fn(|i| 0.54 - 0.46 * (2.0 * PI * i as f64 / 511.0).cos()),
            filters: std::array::from_fn(|i| {
                let left = bin(i);
                let center = bin(i + 1).max(left + 1);
                let right = bin(i + 2).max(center + 1);
                (left + 1..right.min(257))
                    .map(|k| {
                        let weight = if k < center {
                            (k - left) as f64 / (center - left) as f64
                        } else {
                            (right - k) as f64 / (right - center) as f64
                        };
                        (k, weight)
                    })
                    .collect()
            }),
            basis: std::array::from_fn(|i| {
                std::array::from_fn(|n| (PI * (i + 1) as f64 * (n as f64 + 0.5) / 24.0).cos())
            }),
        }
    })
}

// Compensated sum as in the Python 3.12 reference.
fn sum(iter: impl Iterator<Item = f64>) -> f64 {
    let (mut s, mut c) = (0.0_f64, 0.0);
    for v in iter {
        let next = s + v;
        c += if s.abs() >= v.abs() {
            (s - next) + v
        } else {
            (v - next) + s
        };
        s = next;
    }
    s + c
}
fn stats(values: &[f64]) -> (f64, f64) {
    let n = values.len() as f64;
    let mean = sum(values.iter().copied()) / n;
    let std = (sum(values.iter().map(|x| (x - mean).powi(2))) / n).sqrt();
    (mean, std)
}
fn pitch(frame: &[u8]) -> Option<f64> {
    let mut corr = [0.0; 223];
    pitch_correlations(frame, &mut corr[44..]);
    let mut k = 44;
    for i in 45..=222 {
        if corr[i] > corr[k] {
            k = i;
        }
    }
    if k <= 111 && corr[k * 2] >= corr[k] * 0.88 {
        k *= 2;
    }
    if corr[k] < 0.45 {
        return None;
    }
    let mut lag = k as f64;
    if (45..=221).contains(&k) {
        let denom = corr[k - 1] - 2.0 * corr[k] + corr[k + 1];
        if denom.abs() > 1e-6 {
            lag += (0.5 * (corr[k - 1] - corr[k + 1]) / denom).clamp(-0.5, 0.5);
        }
    }
    Some(16000.0 / lag)
}

pub(super) fn extract(raw: &[u8]) -> Option<[f64; 69]> {
    let t = tables();
    let mut features: Vec<[f64; 16]> = Vec::new();
    let mut energy = Vec::new();
    let mut tilts = Vec::new();
    let mut f0 = Vec::new();
    let count = (raw.len() - 1024) / 512 + 1;
    for index in (0..count).step_by((count / 180).max(1)) {
        let frame = &raw[index * 512..index * 512 + 1024];
        let samples: [f64; 512] =
            std::array::from_fn(|i| i16::from_le_bytes([frame[2 * i], frame[2 * i + 1]]) as f64);
        let rms = (samples.iter().map(|s| s * s).sum::<f64>() / 512.0).sqrt();
        if rms < 180.0 {
            continue;
        }
        energy.push(rms);
        let gain = 1.0 / rms;
        let windowed = std::array::from_fn(|i| {
            let prev = if i == 0 { 0.0 } else { samples[i - 1] * gain };
            (samples[i] * gain - 0.97 * prev) * t.window[i]
        });
        let spectrum = fft_power_spectrum_512(&windowed);
        let mut bands: [f64; 24] = std::array::from_fn(|i| {
            sum(t.filters[i].iter().map(|(k, w)| spectrum[*k] * w))
                .max(1e-8)
                .ln()
        });
        let mean = sum(bands.iter().copied()) / 24.0;
        for v in &mut bands {
            *v -= mean;
        }
        features.push(std::array::from_fn(|i| {
            sum(bands.iter().zip(t.basis[i]).map(|(x, w)| x * w))
        }));
        tilts.push(sum(bands[..8].iter().copied()) / 8.0 - sum(bands[16..].iter().copied()) / 8.0);
        if let Some(hz) = pitch(frame) {
            f0.push(hz);
        }
    }
    if features.len() < 8 {
        return None;
    }
    let n = features.len() as f64;
    let mut out = [0.0; 69];
    for i in 0..16 {
        let mean = sum(features.iter().map(|x| x[i])) / n;
        out[i] = mean;
        out[i + 16] = (sum(features.iter().map(|x| (x[i] - mean).powi(2))) / n).sqrt();
        out[i + 32] = sum(features.windows(2).map(|w| (w[1][i] - w[0][i]).abs())) / (n - 1.0);
    }
    f0.sort_unstable_by(f64::total_cmp);
    let (mean, std, median) = if f0.is_empty() {
        (150.0, 10.0, 150.0)
    } else {
        let (m, s) = stats(&f0);
        (m, s, f0[f0.len() / 2])
    };
    let ratio = f0.len() as f64 / n;
    let (tilt, spread) = stats(&tilts);
    let tail = [
        (mean - 165.0) / 35.0,
        (median - 165.0) / 35.0,
        std / 25.0,
        ratio * 2.0,
        tilt * 0.5,
        spread * 0.5,
        out[0] - out[1],
        out[1] - out[2],
        out[2] - out[3],
        out[3] - out[4],
        out[16] - out[17],
        out[17] - out[18],
        out[32] - out[33],
        out[33] - out[34],
        sum(out[..4].iter().copied()) * 0.25,
        sum(out[4..12].iter().copied()) * 0.25,
    ];
    out[48..64].copy_from_slice(&tail);
    let norm = out[..64].iter().map(|x| x * x).sum::<f64>().sqrt();
    if !norm.is_finite() || norm <= 1e-9 {
        return None;
    }
    for v in &mut out[..64] {
        *v /= norm;
    }
    out[64..].copy_from_slice(&[
        n,
        f0.len() as f64,
        median,
        ratio,
        sum(energy.into_iter()) / n,
    ]);
    Some(out)
}

/// A 64-D unit vector followed by voiced and pitched counts, median F0, ratio and RMS.
///
/// # Safety
/// Caller provides non-overlapping readable input and aligned writable output.
#[no_mangle]
pub unsafe extern "C" fn eva_voiceprint_s16le_v1(
    input: *const u8,
    len: usize,
    output: *mut f64,
    capacity: usize,
) -> i32 {
    if input.is_null()
        || output.is_null()
        || !(6400..=320000).contains(&len)
        || len % 2 != 0
        || capacity != 69
    {
        return -1;
    }
    std::panic::catch_unwind(|| {
        let Some(data) = extract(unsafe { std::slice::from_raw_parts(input, len) }) else {
            return -2;
        };
        unsafe { std::ptr::copy_nonoverlapping(data.as_ptr(), output, 69) };
        0
    })
    .unwrap_or(-1)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn bounded_and_silent() {
        let raw = [0; 6400];
        let mut dst = [1.0; 69];
        unsafe {
            for n in [0, 6398, 6399] {
                assert_eq!(
                    eva_voiceprint_s16le_v1(raw.as_ptr(), n, dst.as_mut_ptr(), 69),
                    -1
                );
            }
            assert_eq!(
                eva_voiceprint_s16le_v1(raw.as_ptr(), 6400, dst.as_mut_ptr(), 68),
                -1
            );
            assert_eq!(
                eva_voiceprint_s16le_v1(raw.as_ptr(), 6400, dst.as_mut_ptr(), 69),
                -2
            );
        }
        assert_eq!(dst, [1.0; 69]);
    }
}

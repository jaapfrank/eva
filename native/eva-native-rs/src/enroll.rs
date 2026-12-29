//! Compute an enrollment update in one pass over the existing vectors.
//! The caller owns the locked snapshot and commits all feature spaces together.
//! No names, recordings or references are retained across calls.
use std::slice;

const APPEND: i32 = 10;
const FIRST: i32 = 11;

pub(super) fn normalize(row: &mut [f64]) -> Option<()> {
    let magnitude = row.iter().map(|x| x * x).sum::<f64>().sqrt();
    if !magnitude.is_finite() || magnitude <= 1e-9 {
        return None;
    }
    for value in row {
        *value /= magnitude;
    }
    Some(())
}

pub(super) fn update(input: &[f64], dim: usize, count: usize, output: &mut [f64]) -> Option<i32> {
    let mut rows = input.chunks_exact(dim);
    let sample = rows.next()?;
    let (centroid, exemplar) = output.split_at_mut(dim);
    exemplar.copy_from_slice(sample);
    if !input.iter().all(|v| v.is_finite()) {
        return None;
    }
    let norm = sample.iter().map(|x| x * x).sum::<f64>().sqrt();
    if !norm.is_finite() || norm <= 1e-9 {
        return None;
    }
    let Some(previous) = rows.next() else {
        centroid.copy_from_slice(sample);
        return (count == 1).then_some(FIRST);
    };
    if count < 2 {
        return None;
    }
    centroid.copy_from_slice(previous);
    normalize(centroid)?;
    for (c, x) in centroid.iter_mut().zip(sample) {
        *c = *c * (count - 1) as f64 + x;
    }
    normalize(centroid)?;
    let mut scratch = [0.0; 512];
    // Preserve the first qualifying exemplar and the caller's current order.
    for (idx, old) in rows.enumerate() {
        let row = &mut scratch[..dim];
        row.copy_from_slice(old);
        normalize(row)?;
        if super::neural::dot(sample, row) >= 0.975 {
            for ((out, prior), current) in exemplar.iter_mut().zip(row).zip(sample) {
                *out = *prior * 0.5 + *current * 0.5;
            }
            normalize(exemplar)?;
            return Some(idx as i32);
        }
    }
    Some(APPEND)
}

/// The input contains the new vector followed by an optional centroid and
/// one to ten historical examples. Output is the centroid and one example.
/// Returns the example slot, 10 for append, 11 for new, -1 for fallback.
///
/// # Safety
/// Caller provides aligned disjoint slices of len and capacity doubles.
#[no_mangle]
pub unsafe extern "C" fn eva_enroll_vectors_v1(
    data: *const f64,
    len: usize,
    dim: usize,
    count: usize,
    output: *mut f64,
    capacity: usize,
) -> i32 {
    if !matches!(dim, 64 | 192 | 256 | 512)
        || data.is_null()
        || output.is_null()
        || len % dim != 0
        || !matches!(len / dim, 1 | 3..=12)
        || capacity != 2 * dim
        || !(1..=32).contains(&count)
    {
        return -1;
    }
    let input = unsafe { slice::from_raw_parts(data, len) };
    let out = unsafe { slice::from_raw_parts_mut(output, capacity) };
    update(input, dim, count, out).unwrap_or(-1)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn first_duplicate_new_and_invalid() {
        let mut rows = [0.; 192];
        let mut out = [0.; 128];
        rows[0] = 1.;
        assert_eq!(update(&rows[..64], 64, 1, &mut out), Some(FIRST));
        assert_eq!(out[0], 1.);
        assert_eq!(out[64], 1.);
        rows[64] = 1.;
        rows[128] = 1.;
        assert_eq!(update(&rows, 64, 2, &mut out), Some(0));
        rows[0] = 0.;
        rows[1] = 1.;
        assert_eq!(update(&rows, 64, 2, &mut out), Some(APPEND));
        assert_eq!(out[0], out[1]);
        rows[64] = 0.;
        rows[65] = -1.;
        assert_eq!(update(&rows, 64, 2, &mut out), None);
        rows[65] = f64::NAN;
        assert_eq!(update(&rows, 64, 2, &mut out), None);
    }
}

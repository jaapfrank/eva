//! `eva-native-rs` — GIL-free native Rust audio DSP, speaker similarity & Lean 4 policy kernel (#14).

use std::f64::consts::PI;
use std::panic;
use std::slice;

// =========================================================================
// 1. Formally Verified Policy Mirror (`EvaPolicy.lean` — 100% equivalent)
// =========================================================================

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PrincipalRole {
    Owner,
    Family,
    Guest,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ResourceKind {
    PublicStage,
    HouseholdData,
    PersonMemory(u64),
    VaultSecret,
    SystemExec,
    SudoAction,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Decision {
    Allow,
    Deny,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct AccessContext {
    pub role: PrincipalRole,
    pub person_id: u64,
    pub guest_shield: bool,
    pub mandate_valid: bool,
}

pub fn decide_access(ctx: AccessContext, res: ResourceKind) -> Decision {
    match res {
        ResourceKind::PublicStage => Decision::Allow,
        ResourceKind::HouseholdData => {
            if ctx.guest_shield {
                Decision::Deny
            } else {
                match ctx.role {
                    PrincipalRole::Owner | PrincipalRole::Family => Decision::Allow,
                    PrincipalRole::Guest => Decision::Deny,
                }
            }
        }
        ResourceKind::PersonMemory(target_id) => {
            if ctx.guest_shield {
                Decision::Deny
            } else {
                match ctx.role {
                    PrincipalRole::Guest => Decision::Deny,
                    PrincipalRole::Owner | PrincipalRole::Family => {
                        if ctx.person_id == target_id {
                            Decision::Allow
                        } else {
                            Decision::Deny
                        }
                    }
                }
            }
        }
        ResourceKind::VaultSecret | ResourceKind::SystemExec | ResourceKind::SudoAction => {
            if ctx.guest_shield {
                Decision::Deny
            } else {
                match ctx.role {
                    PrincipalRole::Owner if ctx.mandate_valid => Decision::Allow,
                    _ => Decision::Deny,
                }
            }
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BudgetConfig {
    pub max_tokens: u64,
    pub max_steps: u64,
    pub min_cooldown_sec: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BudgetState {
    pub tokens_spent: u64,
    pub steps_taken: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BudgetRequest {
    pub requested_tokens: u64,
    pub elapsed_cooldown_sec: u64,
    pub duplicate_payload: bool,
}

pub fn decide_background_budget(
    cfg: BudgetConfig,
    st: BudgetState,
    req: BudgetRequest,
) -> Decision {
    if req.duplicate_payload {
        return Decision::Deny;
    }
    let within_tokens = st
        .tokens_spent
        .checked_add(req.requested_tokens)
        .map(|sum| sum <= cfg.max_tokens)
        .unwrap_or(false);
    if within_tokens && st.steps_taken < cfg.max_steps && cfg.min_cooldown_sec <= req.elapsed_cooldown_sec {
        Decision::Allow
    } else {
        Decision::Deny
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SecFetchSite {
    Empty,
    NoneSite,
    SameOrigin,
    SameSite,
    CrossSite,
    Invalid,
}

impl SecFetchSite {
    pub fn parse(raw: &str) -> Self {
        match raw.trim().to_ascii_lowercase().as_str() {
            "" => Self::Empty,
            "none" => Self::NoneSite,
            "same-origin" => Self::SameOrigin,
            "same-site" => Self::SameSite,
            "cross-site" => Self::CrossSite,
            _ => Self::Invalid,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct OwnerEdgeRequest {
    pub is_loopback: bool,
    pub valid_host_and_path: bool,
    pub has_origin: bool,
    pub origin_matches_expected: bool,
    pub is_voice_route_invalid: bool,
    pub is_voice_post: bool,
    pub is_package_callback: bool,
    pub is_embedded_dest: bool,
    pub is_dashboard_path: bool,
    pub is_shell_nav_path: bool,
    pub is_top_level_get_doc: bool,
    pub sec_fetch_site: SecFetchSite,
}

pub fn decide_owner_edge(req: OwnerEdgeRequest) -> Decision {
    if !req.is_loopback || !req.valid_host_and_path || req.is_voice_route_invalid {
        return Decision::Deny;
    }
    if req.is_voice_post && (!req.has_origin || !req.origin_matches_expected) {
        return Decision::Deny;
    }
    if req.has_origin && !req.origin_matches_expected && !req.is_package_callback {
        return Decision::Deny;
    }
    if req.is_embedded_dest
        && req.sec_fetch_site != SecFetchSite::Empty
        && req.sec_fetch_site != SecFetchSite::SameOrigin
    {
        return Decision::Deny;
    }
    let site_ok = match req.sec_fetch_site {
        SecFetchSite::Empty | SecFetchSite::NoneSite | SecFetchSite::SameOrigin => true,
        SecFetchSite::CrossSite => {
            req.is_package_callback || (req.is_top_level_get_doc && req.is_shell_nav_path)
        }
        SecFetchSite::SameSite => {
            req.is_package_callback || (req.is_top_level_get_doc && req.is_dashboard_path)
        }
        SecFetchSite::Invalid => false,
    };
    if site_ok && req.is_dashboard_path {
        Decision::Allow
    } else {
        Decision::Deny
    }
}

// =========================================================================
// 2. Native Audio DSP & Speaker Biometrics
// =========================================================================

pub fn normalize_pcm_to_16k_mono_s16le(
    raw_pcm: &[u8],
    sample_rate: u32,
    width: u32,
    channels: u32,
) -> Vec<u8> {
    if raw_pcm.is_empty() {
        return Vec::new();
    }
    if sample_rate == 16000 && width == 2 && channels == 1 {
        let usable = raw_pcm.len() - (raw_pcm.len() % 2);
        return raw_pcm[..usable].to_vec();
    }
    let ch = channels.max(1) as usize;
    let frame_bytes = ((width as usize) * ch).max(1);
    let usable = raw_pcm.len() - (raw_pcm.len() % frame_bytes);
    if usable == 0 {
        return Vec::new();
    }

    let mut mono_samples: Vec<i16> = Vec::with_capacity(usable / frame_bytes);
    match width {
        2 => {
            let total_shorts = usable / 2;
            let mut idx = 0usize;
            while idx + ch <= total_shorts {
                let mut sum: i64 = 0;
                for c in 0..ch {
                    let off = (idx + c) * 2;
                    let s = i16::from_le_bytes([raw_pcm[off], raw_pcm[off + 1]]) as i64;
                    sum += s;
                }
                let avg = sum.div_euclid(ch as i64).clamp(-32768, 32767) as i16;
                mono_samples.push(avg);
                idx += ch;
            }
        }
        1 => {
            let mut idx = 0usize;
            while idx < usable {
                let val = ((raw_pcm[idx] as i32) - 128) * 256;
                mono_samples.push(val.clamp(-32768, 32767) as i16);
                idx += ch;
            }
        }
        4 => {
            let total_i32 = usable / 4;
            let mut idx = 0usize;
            while idx < total_i32 {
                let off = idx * 4;
                let v = i32::from_le_bytes([
                    raw_pcm[off],
                    raw_pcm[off + 1],
                    raw_pcm[off + 2],
                    raw_pcm[off + 3],
                ]);
                mono_samples.push((v >> 16).clamp(-32768, 32767) as i16);
                idx += ch;
            }
        }
        _ => return Vec::new(),
    }

    if mono_samples.is_empty() {
        return Vec::new();
    }

    let resampled: Vec<i16> = if sample_rate != 16000 && sample_rate > 0 {
        let ratio = (sample_rate as f64) / 16000.0;
        let out_len = (((mono_samples.len() as f64) / ratio) as usize).max(1);
        let max_idx = mono_samples.len() - 1;
        (0..out_len)
            .map(|i| {
                let src_idx = (((i as f64) * ratio) as usize).min(max_idx);
                mono_samples[src_idx]
            })
            .collect()
    } else {
        mono_samples
    };

    let mut out = Vec::with_capacity(resampled.len() * 2);
    for s in resampled {
        out.extend_from_slice(&s.to_le_bytes());
    }
    out
}

pub fn cosine_similarity_f64(a: &[f64], b: &[f64]) -> f64 {
    if a.is_empty() || a.len() != b.len() {
        return 0.0;
    }
    let mut dot = 0.0f64;
    let mut na = 0.0f64;
    let mut nb = 0.0f64;
    for (&x, &y) in a.iter().zip(b.iter()) {
        if !x.is_finite() || !y.is_finite() {
            return 0.0;
        }
        dot += x * y;
        na += x * x;
        nb += y * y;
    }
    let denom = (na * nb).sqrt();
    if !denom.is_finite() || denom <= 1e-12 {
        0.0
    } else {
        (dot / denom).clamp(-1.0, 1.0)
    }
}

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

// =========================================================================
// 3. Safe C-ABI Exports for Python `ctypes` (`libeva_native_rs.so`)
// =========================================================================

#[no_mangle]
pub extern "C" fn eva_pcm_normalize_16k_mono(
    in_ptr: *const u8,
    in_len: usize,
    sample_rate: u32,
    width: u32,
    channels: u32,
    out_ptr: *mut u8,
    out_cap: usize,
) -> isize {
    let res = panic::catch_unwind(|| {
        if in_ptr.is_null() || out_ptr.is_null() {
            return -1isize;
        }
        let raw = unsafe { slice::from_raw_parts(in_ptr, in_len) };
        let normalized = normalize_pcm_to_16k_mono_s16le(raw, sample_rate, width, channels);
        if normalized.len() > out_cap {
            return -(normalized.len() as isize);
        }
        unsafe {
            std::ptr::copy_nonoverlapping(normalized.as_ptr(), out_ptr, normalized.len());
        }
        normalized.len() as isize
    });
    res.unwrap_or(-1)
}

#[no_mangle]
pub extern "C" fn eva_cosine_similarity_f64(
    a_ptr: *const f64,
    b_ptr: *const f64,
    len: usize,
) -> f64 {
    let res = panic::catch_unwind(|| {
        if a_ptr.is_null() || b_ptr.is_null() || len == 0 {
            return 0.0;
        }
        let a = unsafe { slice::from_raw_parts(a_ptr, len) };
        let b = unsafe { slice::from_raw_parts(b_ptr, len) };
        cosine_similarity_f64(a, b)
    });
    res.unwrap_or(0.0)
}

#[no_mangle]
pub extern "C" fn eva_fft_power_512(in_ptr: *const f64, out_ptr: *mut f64) -> i32 {
    let res = panic::catch_unwind(|| {
        if in_ptr.is_null() || out_ptr.is_null() {
            return -1i32;
        }
        let inp_slice = unsafe { slice::from_raw_parts(in_ptr, 512) };
        let mut arr = [0.0f64; 512];
        arr.copy_from_slice(inp_slice);
        let power = fft_power_spectrum_512(&arr);
        unsafe {
            std::ptr::copy_nonoverlapping(power.as_ptr(), out_ptr, 257);
        }
        0i32
    });
    res.unwrap_or(-1)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde::Deserialize;

    #[derive(Deserialize)]
    struct ResourceVec {
        kind: String,
        target_person_id: u64,
    }

    #[derive(Deserialize)]
    struct AccessVec {
        name: String,
        role: String,
        person_id: u64,
        guest_shield: bool,
        mandate_valid: bool,
        resource: ResourceVec,
        expected: String,
    }

    #[derive(Deserialize)]
    struct BudgetVec {
        name: String,
        max_tokens: u64,
        max_steps: u64,
        min_cooldown_sec: u64,
        tokens_spent: u64,
        steps_taken: u64,
        requested_tokens: u64,
        elapsed_cooldown_sec: u64,
        duplicate_payload: bool,
        expected: String,
    }

    #[derive(Deserialize)]
    struct EdgeVec {
        name: String,
        is_loopback: bool,
        valid_host_and_path: bool,
        has_origin: bool,
        origin_matches_expected: bool,
        is_voice_route_invalid: bool,
        is_voice_post: bool,
        is_package_callback: bool,
        is_embedded_dest: bool,
        is_dashboard_path: bool,
        is_shell_nav_path: bool,
        is_top_level_get_doc: bool,
        sec_fetch_site: String,
        expected: String,
    }

    #[derive(Deserialize)]
    struct GoldenFile {
        contract: String,
        access_vectors: Vec<AccessVec>,
        budget_vectors: Vec<BudgetVec>,
        edge_vectors: Vec<EdgeVec>,
    }

    fn dec_str(d: Decision) -> &'static str {
        match d {
            Decision::Allow => "allow",
            Decision::Deny => "deny",
        }
    }

    #[test]
    fn matches_lean4_golden_vectors() {
        let raw = include_str!("../../eva-policy-lean/golden_vectors.json");
        let parsed: GoldenFile = serde_json::from_str(raw).expect("valid golden_vectors.json");
        assert_eq!(parsed.contract, "EvaLeanPolicyVectors/v1");

        for v in parsed.access_vectors {
            let role = match v.role.as_str() {
                "owner" => PrincipalRole::Owner,
                "family" => PrincipalRole::Family,
                _ => PrincipalRole::Guest,
            };
            let res = match v.resource.kind.as_str() {
                "public_stage" => ResourceKind::PublicStage,
                "household_data" => ResourceKind::HouseholdData,
                "person_memory" => ResourceKind::PersonMemory(v.resource.target_person_id),
                "vault_secret" => ResourceKind::VaultSecret,
                "system_exec" => ResourceKind::SystemExec,
                _ => ResourceKind::SudoAction,
            };
            let got = decide_access(
                AccessContext {
                    role,
                    person_id: v.person_id,
                    guest_shield: v.guest_shield,
                    mandate_valid: v.mandate_valid,
                },
                res,
            );
            assert_eq!(dec_str(got), v.expected, "access vector failed: {}", v.name);
        }

        for v in parsed.budget_vectors {
            let got = decide_background_budget(
                BudgetConfig {
                    max_tokens: v.max_tokens,
                    max_steps: v.max_steps,
                    min_cooldown_sec: v.min_cooldown_sec,
                },
                BudgetState {
                    tokens_spent: v.tokens_spent,
                    steps_taken: v.steps_taken,
                },
                BudgetRequest {
                    requested_tokens: v.requested_tokens,
                    elapsed_cooldown_sec: v.elapsed_cooldown_sec,
                    duplicate_payload: v.duplicate_payload,
                },
            );
            assert_eq!(dec_str(got), v.expected, "budget vector failed: {}", v.name);
        }

        for v in parsed.edge_vectors {
            let got = decide_owner_edge(OwnerEdgeRequest {
                is_loopback: v.is_loopback,
                valid_host_and_path: v.valid_host_and_path,
                has_origin: v.has_origin,
                origin_matches_expected: v.origin_matches_expected,
                is_voice_route_invalid: v.is_voice_route_invalid,
                is_voice_post: v.is_voice_post,
                is_package_callback: v.is_package_callback,
                is_embedded_dest: v.is_embedded_dest,
                is_dashboard_path: v.is_dashboard_path,
                is_shell_nav_path: v.is_shell_nav_path,
                is_top_level_get_doc: v.is_top_level_get_doc,
                sec_fetch_site: SecFetchSite::parse(&v.sec_fetch_site),
            });
            assert_eq!(dec_str(got), v.expected, "edge vector failed: {}", v.name);
        }
    }

    #[test]
    fn dsp_pcm_resampling_and_cosine_work() {
        let mut stereo_48k = Vec::new();
        for s in [1000i16, 1000, 2000, 2000, 3000, 3000] {
            stereo_48k.extend_from_slice(&s.to_le_bytes());
        }
        let out = normalize_pcm_to_16k_mono_s16le(&stereo_48k, 48000, 2, 2);
        assert_eq!(out.len(), 2);
        assert_eq!(i16::from_le_bytes([out[0], out[1]]), 1000);

        let a = [1.0, 0.0, 0.0];
        let b = [1.0, 0.0, 0.0];
        let c = [0.0, 1.0, 0.0];
        assert!((cosine_similarity_f64(&a, &b) - 1.0).abs() < 1e-9);
        assert!(cosine_similarity_f64(&a, &c).abs() < 1e-9);
    }
}

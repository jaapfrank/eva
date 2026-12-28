//! `eva-native-rs` — GIL-free native Rust audio DSP, speaker similarity & Lean 4 policy kernel (#14, #281).

use std::f64::consts::PI;
use std::panic;
use std::slice;
use serde::Deserialize;

// Serde structs also accept positional arrays. Only accept JSON objects.
// A malformed row must never create a control or speaker candidate.
struct Object<T>(T);
impl<'de, T: Deserialize<'de>> Deserialize<'de> for Object<T> {
    fn deserialize<D: serde::Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        struct Map<T>(std::marker::PhantomData<T>);
        impl<'de, T: Deserialize<'de>> serde::de::Visitor<'de> for Map<T> {
            type Value = Object<T>;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("a JSON object")
            }
            fn visit_map<A: serde::de::MapAccess<'de>>(
                self,
                map: A,
            ) -> Result<Self::Value, A::Error> {
                T::deserialize(serde::de::value::MapAccessDeserializer::new(map)).map(Object)
            }
        }
        d.deserialize_map(Map(std::marker::PhantomData))
    }
}

// The existing appliance and CI source stamp both include lib.rs. Bind the
// split modules to it so the release check rejects stale prebuilt binaries.
// Refresh with: cat src/{inventory,schedule,voiceprint,speaker,speech_pcm,neural,silero,enroll,gate}.rs | tr -d '\r' | sha256sum
#[test]
fn native_release_includes_split_sources() {
    use sha2::{Digest, Sha256};
    let mut sha = Sha256::new();
    for source in [include_str!("inventory.rs"), include_str!("schedule.rs"), include_str!("voiceprint.rs"), include_str!("speaker.rs"), include_str!("speech_pcm.rs"), include_str!("neural.rs"), include_str!("silero.rs"), include_str!("enroll.rs"), include_str!("gate.rs")] {
        sha.update(source.replace('\r', "").as_bytes());
    }
    assert_eq!(format!("{:x}", sha.finalize()), "659d9fb9174b846ebc5cea1430d212b5d218ecfa5d073d0567fcf6f8ffd06061");
}

mod enroll;
mod gate;
mod silero;
mod neural;
mod voiceprint;
mod speaker;
mod speech_pcm;
mod inventory;
mod schedule;

// =========================================================================
// 1. Formally Verified Policy Mirror (`EvaPolicy.lean` — 100% equivalent)
// =========================================================================

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PrincipalRole {
    Owner,
    Family,
    ExternalFamily,
    KnownContact,
    Guest,
}

impl PrincipalRole {
    pub fn from_code(code: u8) -> Option<Self> {
        match code {
            0 => Some(Self::Owner),
            1 => Some(Self::Family),
            2 => Some(Self::ExternalFamily),
            3 => Some(Self::KnownContact),
            4 => Some(Self::Guest),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ResourceKind {
    PublicStage,
    HouseholdData,
    SmartHomeControl,
    PersonMemory(u64),
    VaultSecret,
    SystemExec,
    SudoAction,
}

impl ResourceKind {
    pub fn from_code(code: u8, target_person_id: u64) -> Option<Self> {
        match code {
            0 => Some(Self::PublicStage),
            1 => Some(Self::HouseholdData),
            2 => Some(Self::SmartHomeControl),
            3 => Some(Self::PersonMemory(target_person_id)),
            4 => Some(Self::VaultSecret),
            5 => Some(Self::SystemExec),
            6 => Some(Self::SudoAction),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Decision {
    Allow,
    Deny,
}

impl Decision {
    pub fn to_c_i32(self) -> i32 {
        match self {
            Self::Allow => 1,
            Self::Deny => 0,
        }
    }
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
        ResourceKind::HouseholdData | ResourceKind::SmartHomeControl => {
            if ctx.guest_shield {
                Decision::Deny
            } else {
                match ctx.role {
                    PrincipalRole::Owner | PrincipalRole::Family => Decision::Allow,
                    PrincipalRole::ExternalFamily
                    | PrincipalRole::KnownContact
                    | PrincipalRole::Guest => Decision::Deny,
                }
            }
        }
        ResourceKind::PersonMemory(target_id) => {
            if ctx.guest_shield {
                Decision::Deny
            } else {
                match ctx.role {
                    PrincipalRole::KnownContact | PrincipalRole::Guest => Decision::Deny,
                    PrincipalRole::Owner
                    | PrincipalRole::Family
                    | PrincipalRole::ExternalFamily => {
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

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HaDomainClass {
    SafeHome,
    SecurityCritical,
    PrivilegedExec,
}

impl HaDomainClass {
    pub fn from_code(code: u8) -> Option<Self> {
        match code {
            0 => Some(Self::SafeHome),
            1 => Some(Self::SecurityCritical),
            2 => Some(Self::PrivilegedExec),
            _ => None,
        }
    }

    pub fn to_code(self) -> i32 {
        match self {
            Self::SafeHome => 0,
            Self::SecurityCritical => 1,
            Self::PrivilegedExec => 2,
        }
    }
}

/// Classify a Home Assistant domain, handler, or `domain.object_id` entity.
/// Fail-closed: empty, >256-byte, multi-dot, path-traversal, or malformed identifiers are `PrivilegedExec`.
pub fn classify_ha_domain(raw: &str) -> HaDomainClass {
    if raw.is_empty() || raw.len() > 256 {
        return HaDomainClass::PrivilegedExec;
    }
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return HaDomainClass::PrivilegedExec;
    }
    let is_ident = |part: &str| -> bool {
        !part.is_empty()
            && part
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'_')
    };
    let domain = match trimmed.split_once('.') {
        None => {
            if !is_ident(trimmed) {
                return HaDomainClass::PrivilegedExec;
            }
            trimmed
        }
        Some((dom, obj)) => {
            if !is_ident(dom) || !is_ident(obj) {
                return HaDomainClass::PrivilegedExec;
            }
            dom
        }
    };
    match domain.to_ascii_lowercase().as_str() {
        "lock" | "alarm_control_panel" => HaDomainClass::SecurityCritical,
        "backup"
        | "command_line"
        | "folder_watcher"
        | "hassio"
        | "homeassistant_hardware"
        | "python_script"
        | "script"
        | "shell_command"
        | "ssh" => HaDomainClass::PrivilegedExec,
        _ => HaDomainClass::SafeHome,
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SmartHomeRequest {
    pub role: PrincipalRole,
    pub guest_shield: bool,
    pub guest_mode: bool,
    pub domain_class: HaDomainClass,
    pub is_mutation: bool,
}

pub fn decide_smart_home_action(req: SmartHomeRequest) -> Decision {
    if req.domain_class != HaDomainClass::SafeHome {
        return Decision::Deny;
    }
    if req.guest_shield || req.guest_mode {
        return Decision::Deny;
    }
    match req.role {
        PrincipalRole::Owner | PrincipalRole::Family => Decision::Allow,
        PrincipalRole::ExternalFamily | PrincipalRole::KnownContact | PrincipalRole::Guest => {
            Decision::Deny
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CloudFailoverRequest {
    pub auto_fallback_enabled: bool,
    pub primary_on_cooldown: bool,
    pub is_target_paid_api: bool,
    pub target_ready: bool,
    pub explicit_owner_override: bool,
}

pub fn decide_cloud_failover(req: CloudFailoverRequest) -> Decision {
    if !req.target_ready {
        return Decision::Deny;
    }
    if req.explicit_owner_override {
        return Decision::Allow;
    }
    if !req.primary_on_cooldown {
        return Decision::Deny;
    }
    if req.is_target_paid_api {
        if req.auto_fallback_enabled {
            Decision::Allow
        } else {
            Decision::Deny
        }
    } else {
        Decision::Allow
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

// Shared by the full voiceprint and legacy pitch-only entry points.
const PITCH_FRAME_BYTES: usize = 512 * 2;
const PITCH_LAGS: usize = 222 - 44 + 1;

fn pitch_correlations(frame: &[u8], out: &mut [f64]) {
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

/// Normalized correlations for lags 44 through 222, in frame-major order.
///
/// # Safety
/// The caller supplies non-overlapping readable input bytes and aligned,
/// writable output doubles for the indicated lengths.
#[no_mangle]
pub unsafe extern "C" fn eva_pitch_correlations_s16le_512(
    in_ptr: *const u8,
    in_len: usize,
    out_ptr: *mut f64,
    out_len: usize,
) -> i32 {
    if in_ptr.is_null()
        || out_ptr.is_null()
        || in_len == 0
        || in_len > 1024 * PITCH_FRAME_BYTES
        || in_len % PITCH_FRAME_BYTES != 0
        || out_len != in_len / PITCH_FRAME_BYTES * PITCH_LAGS
    {
        return -1;
    }
    panic::catch_unwind(|| {
        let input = unsafe { slice::from_raw_parts(in_ptr, in_len) };
        let output = unsafe { slice::from_raw_parts_mut(out_ptr, out_len) };
        for (frame, row) in input
            .chunks_exact(PITCH_FRAME_BYTES)
            .zip(output.chunks_exact_mut(PITCH_LAGS))
        {
            pitch_correlations(frame, row);
        }
        0
    })
    .unwrap_or(-1)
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

#[no_mangle]
pub extern "C" fn eva_policy_decide_access(
    role_code: u8,
    person_id: u64,
    guest_shield: u8,
    mandate_valid: u8,
    res_code: u8,
    target_person_id: u64,
) -> i32 {
    let res = panic::catch_unwind(|| {
        let Some(role) = PrincipalRole::from_code(role_code) else {
            return -1i32;
        };
        let Some(resource) = ResourceKind::from_code(res_code, target_person_id) else {
            return -1i32;
        };
        decide_access(
            AccessContext {
                role,
                person_id,
                guest_shield: guest_shield != 0,
                mandate_valid: mandate_valid != 0,
            },
            resource,
        )
        .to_c_i32()
    });
    res.unwrap_or(-1)
}

#[no_mangle]
pub extern "C" fn eva_policy_decide_background_budget(
    max_tokens: u64,
    max_steps: u64,
    min_cooldown_sec: u64,
    tokens_spent: u64,
    steps_taken: u64,
    requested_tokens: u64,
    elapsed_cooldown_sec: u64,
    duplicate_payload: u8,
) -> i32 {
    let res = panic::catch_unwind(|| {
        decide_background_budget(
            BudgetConfig {
                max_tokens,
                max_steps,
                min_cooldown_sec,
            },
            BudgetState {
                tokens_spent,
                steps_taken,
            },
            BudgetRequest {
                requested_tokens,
                elapsed_cooldown_sec,
                duplicate_payload: duplicate_payload != 0,
            },
        )
        .to_c_i32()
    });
    res.unwrap_or(-1)
}

#[no_mangle]
pub extern "C" fn eva_policy_classify_ha_domain(
    domain_ptr: *const u8,
    domain_len: usize,
) -> i32 {
    let res = panic::catch_unwind(|| {
        if domain_ptr.is_null() || domain_len == 0 || domain_len > 256 {
            return HaDomainClass::PrivilegedExec.to_code();
        }
        let raw = unsafe { slice::from_raw_parts(domain_ptr, domain_len) };
        match std::str::from_utf8(raw) {
            Ok(s) => classify_ha_domain(s).to_code(),
            Err(_) => HaDomainClass::PrivilegedExec.to_code(),
        }
    });
    res.unwrap_or(HaDomainClass::PrivilegedExec.to_code())
}

#[no_mangle]
pub extern "C" fn eva_policy_decide_smart_home(
    role_code: u8,
    guest_shield: u8,
    guest_mode: u8,
    domain_class_code: u8,
    is_mutation: u8,
) -> i32 {
    let res = panic::catch_unwind(|| {
        let Some(role) = PrincipalRole::from_code(role_code) else {
            return -1i32;
        };
        let Some(domain_class) = HaDomainClass::from_code(domain_class_code) else {
            return -1i32;
        };
        decide_smart_home_action(SmartHomeRequest {
            role,
            guest_shield: guest_shield != 0,
            guest_mode: guest_mode != 0,
            domain_class,
            is_mutation: is_mutation != 0,
        })
        .to_c_i32()
    });
    res.unwrap_or(-1)
}

#[no_mangle]
pub extern "C" fn eva_policy_decide_cloud_failover(
    auto_fallback_enabled: u8,
    primary_on_cooldown: u8,
    is_target_paid_api: u8,
    target_ready: u8,
    explicit_owner_override: u8,
) -> i32 {
    let res = panic::catch_unwind(|| {
        decide_cloud_failover(CloudFailoverRequest {
            auto_fallback_enabled: auto_fallback_enabled != 0,
            primary_on_cooldown: primary_on_cooldown != 0,
            is_target_paid_api: is_target_paid_api != 0,
            target_ready: target_ready != 0,
            explicit_owner_override: explicit_owner_override != 0,
        })
        .to_c_i32()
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
    struct SmartHomeVec {
        name: String,
        role: String,
        guest_shield: bool,
        guest_mode: bool,
        domain_class: String,
        is_mutation: bool,
        expected: String,
    }

    #[derive(Deserialize)]
    struct CloudFailoverVec {
        name: String,
        auto_fallback_enabled: bool,
        primary_on_cooldown: bool,
        is_target_paid_api: bool,
        target_ready: bool,
        explicit_owner_override: bool,
        expected: String,
    }

    #[derive(Deserialize)]
    struct GoldenFile {
        contract: String,
        access_vectors: Vec<AccessVec>,
        budget_vectors: Vec<BudgetVec>,
        edge_vectors: Vec<EdgeVec>,
        smart_home_vectors: Vec<SmartHomeVec>,
        cloud_failover_vectors: Vec<CloudFailoverVec>,
    }

    fn dec_str(d: Decision) -> &'static str {
        match d {
            Decision::Allow => "allow",
            Decision::Deny => "deny",
        }
    }

    fn parse_role(s: &str) -> (PrincipalRole, u8) {
        match s {
            "owner" => (PrincipalRole::Owner, 0),
            "family" => (PrincipalRole::Family, 1),
            "external_family" => (PrincipalRole::ExternalFamily, 2),
            "known_contact" => (PrincipalRole::KnownContact, 3),
            "guest" => (PrincipalRole::Guest, 4),
            other => panic!("unexpected role in golden vectors: {other}"),
        }
    }

    fn parse_domain_class(s: &str) -> (HaDomainClass, u8) {
        match s {
            "safe_home" => (HaDomainClass::SafeHome, 0),
            "security_critical" => (HaDomainClass::SecurityCritical, 1),
            "privileged_exec" => (HaDomainClass::PrivilegedExec, 2),
            other => panic!("unexpected domain_class in golden vectors: {other}"),
        }
    }

    #[test]
    fn matches_lean4_golden_vectors() {
        let raw = include_str!("../../eva-policy-lean/golden_vectors.json");
        let parsed: GoldenFile = serde_json::from_str(raw).expect("valid golden_vectors.json");
        assert_eq!(parsed.contract, "EvaLeanPolicyVectors/v2");

        for v in parsed.access_vectors {
            let (role, role_code) = parse_role(&v.role);
            let (res, res_code) = match v.resource.kind.as_str() {
                "public_stage" => (ResourceKind::PublicStage, 0u8),
                "household_data" => (ResourceKind::HouseholdData, 1u8),
                "smart_home_control" => (ResourceKind::SmartHomeControl, 2u8),
                "person_memory" => (ResourceKind::PersonMemory(v.resource.target_person_id), 3u8),
                "vault_secret" => (ResourceKind::VaultSecret, 4u8),
                "system_exec" => (ResourceKind::SystemExec, 5u8),
                "sudo_action" => (ResourceKind::SudoAction, 6u8),
                other => panic!("unexpected resource kind: {other}"),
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
            let c_got = eva_policy_decide_access(
                role_code,
                v.person_id,
                u8::from(v.guest_shield),
                u8::from(v.mandate_valid),
                res_code,
                v.resource.target_person_id,
            );
            assert_eq!(c_got, got.to_c_i32(), "C-ABI access mismatch: {}", v.name);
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
            let c_got = eva_policy_decide_background_budget(
                v.max_tokens,
                v.max_steps,
                v.min_cooldown_sec,
                v.tokens_spent,
                v.steps_taken,
                v.requested_tokens,
                v.elapsed_cooldown_sec,
                u8::from(v.duplicate_payload),
            );
            assert_eq!(c_got, got.to_c_i32(), "C-ABI budget mismatch: {}", v.name);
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

        for v in parsed.smart_home_vectors {
            let (role, role_code) = parse_role(&v.role);
            let (domain_class, domain_code) = parse_domain_class(&v.domain_class);
            let got = decide_smart_home_action(SmartHomeRequest {
                role,
                guest_shield: v.guest_shield,
                guest_mode: v.guest_mode,
                domain_class,
                is_mutation: v.is_mutation,
            });
            assert_eq!(dec_str(got), v.expected, "smart_home vector failed: {}", v.name);
            let c_got = eva_policy_decide_smart_home(
                role_code,
                u8::from(v.guest_shield),
                u8::from(v.guest_mode),
                domain_code,
                u8::from(v.is_mutation),
            );
            assert_eq!(c_got, got.to_c_i32(), "C-ABI smart_home mismatch: {}", v.name);
        }

        for v in parsed.cloud_failover_vectors {
            let got = decide_cloud_failover(CloudFailoverRequest {
                auto_fallback_enabled: v.auto_fallback_enabled,
                primary_on_cooldown: v.primary_on_cooldown,
                is_target_paid_api: v.is_target_paid_api,
                target_ready: v.target_ready,
                explicit_owner_override: v.explicit_owner_override,
            });
            assert_eq!(dec_str(got), v.expected, "cloud_failover vector failed: {}", v.name);
            let c_got = eva_policy_decide_cloud_failover(
                u8::from(v.auto_fallback_enabled),
                u8::from(v.primary_on_cooldown),
                u8::from(v.is_target_paid_api),
                u8::from(v.target_ready),
                u8::from(v.explicit_owner_override),
            );
            assert_eq!(c_got, got.to_c_i32(), "C-ABI cloud_failover mismatch: {}", v.name);
        }
    }

    #[test]
    fn ha_domain_classification_and_c_abi_fail_closed() {
        assert_eq!(classify_ha_domain("light.woonkamer"), HaDomainClass::SafeHome);
        assert_eq!(classify_ha_domain("hue"), HaDomainClass::SafeHome);
        assert_eq!(classify_ha_domain("lock.voordeur"), HaDomainClass::SecurityCritical);
        assert_eq!(classify_ha_domain("alarm_control_panel"), HaDomainClass::SecurityCritical);
        assert_eq!(classify_ha_domain("shell_command"), HaDomainClass::PrivilegedExec);
        assert_eq!(classify_ha_domain("script.nacht"), HaDomainClass::PrivilegedExec);
        assert_eq!(classify_ha_domain("hassio"), HaDomainClass::PrivilegedExec);
        assert_eq!(classify_ha_domain(""), HaDomainClass::PrivilegedExec);
        assert_eq!(classify_ha_domain("../lock"), HaDomainClass::PrivilegedExec);
        assert_eq!(classify_ha_domain("light."), HaDomainClass::PrivilegedExec);
        assert_eq!(classify_ha_domain("light.../lock"), HaDomainClass::PrivilegedExec);
        assert_eq!(classify_ha_domain("light.foo/../../lock"), HaDomainClass::PrivilegedExec);
        assert_eq!(classify_ha_domain("light .foo"), HaDomainClass::PrivilegedExec);
        let overlong = format!("light.{}", "a".repeat(300));
        assert_eq!(classify_ha_domain(&overlong), HaDomainClass::PrivilegedExec);

        // C-ABI invalid codes fail closed (-1) and null pointers classify as PrivilegedExec (2)
        assert_eq!(eva_policy_decide_access(99, 1, 0, 1, 0, 0), -1);
        assert_eq!(eva_policy_decide_access(0, 1, 0, 1, 99, 0), -1);
        assert_eq!(eva_policy_decide_smart_home(99, 0, 0, 0, 1), -1);
        assert_eq!(eva_policy_decide_smart_home(0, 0, 0, 99, 1), -1);
        assert_eq!(eva_policy_classify_ha_domain(std::ptr::null(), 0), 2);
        let d = b"lock.front_door";
        assert_eq!(eva_policy_classify_ha_domain(d.as_ptr(), d.len()), 1);
        let s = b"light.kitchen";
        assert_eq!(eva_policy_classify_ha_domain(s.as_ptr(), s.len()), 0);
    }

    #[test]
    fn pitch_matches_independent_full_window_sums_for_every_lag() {
        let samples: Vec<i16> = (0..512).map(|i| (i * 7919 + i * i) as i16).collect();
        let pcm: Vec<u8> = samples.iter().flat_map(|x| x.to_le_bytes()).collect();
        let mut row = [0.0; PITCH_LAGS];
        pitch_correlations(&pcm, &mut row);
        for lag in 44..=222 {
            let mut norm = 0.0;
            let mut shifted_norm = 0.0;
            let mut dot = 0.0;
            for i in 0..256 {
                let x = f64::from(samples[i]);
                let y = f64::from(samples[i + lag]);
                norm += x * x;
                shifted_norm += y * y;
                dot += x * y;
            }
            assert_eq!(row[lag - 44], dot / (norm * shifted_norm).sqrt());
        }
    }

    #[test]
    fn pitch_batch_preserves_frame_order_and_checks_lengths() {
        let mut pcm = [0u8; PITCH_FRAME_BYTES * 2];
        for pair in pcm[PITCH_FRAME_BYTES..].chunks_exact_mut(2) {
            pair.copy_from_slice(&i16::MIN.to_le_bytes());
        }
        let mut out = [f64::NAN; PITCH_LAGS * 2];
        let mut run = |n, cap| unsafe {
            eva_pitch_correlations_s16le_512(pcm.as_ptr(), n, out.as_mut_ptr(), cap)
        };
        assert_eq!(run(0, 0), -1);
        assert_eq!(run(pcm.len() - 1, PITCH_LAGS), -1);
        assert_eq!(run(pcm.len(), PITCH_LAGS), -1);
        assert_eq!(run(pcm.len(), 2 * PITCH_LAGS), 0);
        assert_eq!(&out[..PITCH_LAGS], &[0.0; PITCH_LAGS]);
        assert_eq!(&out[PITCH_LAGS..], &[1.0; PITCH_LAGS]);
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

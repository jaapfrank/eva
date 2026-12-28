//! Native Rust/ONNX wake-word & Silero VAD worker (`eva-edge-rs wake-worker`, #77).
//!
//! Replaces the 274 MB / 38% CPU Python `faster-whisper-base` wake-word subprocess and
//! in-process `faster_whisper.vad` import with a ~50 MB RSS / <2% CPU native worker backed
//! by `sherpa-onnx` (`libsherpa-onnx-c-api.so` + `libonnxruntime.so`) loaded via `dlopen`.
//!
//! Protocol (JSON lines over stdin/stdout):
//!   Startup stdout: {"ready":true,"engine":"rust-sherpa-kws-3.3m","vad":true,"keywords":11}
//!   Request stdin:  {"pcm_b64":"<16kHz mono s16le PCM>","language":"nl"}
//!   Response stdout:{"ok":true,"detected":true,"engine":"rust-sherpa-kws-3.3m","vad":true,"wake_phrase":"hey eva","keyword_id":"hey_eva","sleep_requested":false,"latency_ms":23}

use base64::engine::general_purpose::STANDARD as BASE64_STANDARD;
use base64::Engine;
use serde_json::{json, Value};
use std::collections::HashSet;
use std::fs;
use std::io::{self, BufRead, Write};
use std::path::{Path, PathBuf};
use std::time::Instant;

const MIN_PCM_BYTES: usize = 3_200;
const MAX_PCM_BYTES: usize = 256_000;
const LEAD_SILENCE_SAMPLES: usize = 1_600;
const SECOND_PASS_LEAD_SILENCE_SAMPLES: usize = 4_160; // +160ms breaks Zipformer chunk-16 (640ms) phase blind spots
const ENERGY_PEAK_THRESHOLD: f32 = 320.0;
const AGC_TARGET_PEAK: f32 = 21_000.0;
const AGC_TRIGGER_PEAK: f32 = 18_000.0;
const AGC_MAX_GAIN: f32 = 6.0;
const AGC_MIN_GAIN: f32 = 1.15;

/// Default BPE keyword definitions for `sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01`.
/// Each line is validated against `tokens.txt` before passing to sherpa-onnx so missing
/// BPE pieces can never abort spotter creation.
pub const DEFAULT_KEYWORDS: &[&str] = &[
    // Direct Hey / Hé + Eva / Ava / Efa / Afa (clean + Dutch phonetic)
    "▁HE Y ▁E V A :1.9 #0.18 @hey_eva",
    "▁HE ▁E V A :1.9 #0.18 @he_eva",
    "▁HE Y ▁A V A :1.9 #0.18 @hey_ava",
    "▁HE ▁A V A :1.8 #0.22 @he_ava",
    "▁HA Y ▁E V A :1.9 #0.18 @hay_eva",
    "▁HA Y ▁A V A :1.9 #0.18 @hay_ava",
    "▁E Y ▁E V A :2.2 #0.12 @ey_eva",
    "▁E Y ▁A V A :2.2 #0.12 @ey_ava",
    "▁HE Y ▁E F A :1.9 #0.18 @hey_efa",
    "▁HE ▁E F A :1.9 #0.18 @he_efa",
    "▁HE Y ▁A F A :1.9 #0.18 @hey_afa",
    "▁HE ▁A F A :2.2 #0.12 @he_afa",
    "▁HA Y ▁E F A :2.2 #0.12 @hay_efa",
    "▁HA Y ▁A F A :2.2 #0.12 @hay_afa",
    // Fluent Dutch vowel elision ('Hey-va' / 'Hé-va' / 'Hey-fa' / 'Hey-ee-fa')
    "▁HE Y V A :2.2 #0.12 @hey_eva_merged",
    "▁HE Y F A :1.8 #0.20 @hey_efa_merged",
    "▁HA Y V A :2.2 #0.14 @hay_eva_merged",
    "▁HE Y ▁E VER :2.0 #0.14 @hey_ever",
    "▁HE Y ▁E E F A :2.2 #0.12 @hey_eefa",
    "▁HE Y ▁A Y V A :2.2 #0.12 @hey_ayva",
    // Hoi / Hoy Eva
    "▁HO I ▁E V A :2.2 #0.12 @hoi_eva",
    "▁HO I ▁A V A :2.2 #0.12 @hoi_ava",
    "▁HO Y ▁E V A :2.2 #0.12 @hoy_eva",
    "▁HO Y ▁A V A :2.2 #0.12 @hoy_ava",
    "▁HO Y V A :2.2 #0.12 @hoy_eva_merged",
    "▁HO Y VER :2.0 #0.14 @hoy_ever",
    "▁HO I V A :2.2 #0.12 @hoi_eva_merged",
    "▁HO Y ▁E F A :2.2 #0.12 @hoy_efa",
    // Hallo / Hello Eva (matches actual GigaSpeech LL + O BPE tokens)
    "▁HA LL O ▁E V A :1.5 #0.28 @hallo_eva",
    "▁HA LL O ▁A V A :1.5 #0.28 @hallo_ava",
    "▁HA LL O ▁E F A :1.5 #0.28 @hallo_efa",
    "▁HE LL O ▁E V A :1.5 #0.28 @hello_eva",
    "▁HE LL O ▁A V A :1.5 #0.28 @hello_ava",
    "▁HE LL O ▁E F A :1.5 #0.28 @hello_efa",
    // Hi Eva
    "▁HI ▁E V A :2.2 #0.12 @hi_eva",
    "▁HI ▁A V A :2.2 #0.12 @hi_ava",
    "▁HI ▁E F A :2.2 #0.12 @hi_efa",
    // Okay / Oké Eva (matches actual single ▁OKAY BPE token)
    "▁OKAY ▁E V A :2.2 #0.12 @okay_eva",
    "▁OKAY ▁A V A :2.2 #0.12 @okay_ava",
    "▁OKAY ▁E F A :2.2 #0.12 @okay_efa",
    "▁OKAY ▁E VER :2.0 #0.14 @okay_ever",
    "▁O K ▁E V A :2.2 #0.12 @ok_eva",
    "▁O KE ▁E V A :2.2 #0.12 @oke_eva",
];

/// Convert 16 kHz mono signed 16-bit little-endian PCM bytes into normalized `f32` samples
/// (`[-1.0, 1.0]`) with far-field peak AGC. Returns `None` if the clip is below the silence
/// peak gate (`< 320`), avoiding any ONNX inference on digital silence.
pub fn pcm16_le_to_f32_with_agc(raw_pcm: &[u8]) -> Option<Vec<f32>> {
    let n_bytes = raw_pcm.len() - (raw_pcm.len() % 2);
    if n_bytes < MIN_PCM_BYTES {
        return None;
    }
    let n_samples = n_bytes / 2;
    let mut peak: f32 = 0.0;
    let mut samples = Vec::with_capacity(n_samples);
    for chunk in raw_pcm[..n_bytes].chunks_exact(2) {
        let s = i16::from_le_bytes([chunk[0], chunk[1]]) as f32;
        let abs = s.abs();
        if abs > peak {
            peak = abs;
        }
        samples.push(s);
    }
    if peak < ENERGY_PEAK_THRESHOLD {
        return None;
    }
    let gain = if peak < AGC_TRIGGER_PEAK {
        let g = (AGC_TARGET_PEAK / peak).min(AGC_MAX_GAIN);
        if g > AGC_MIN_GAIN { g } else { 1.0 }
    } else {
        1.0
    };
    for s in &mut samples {
        let boosted = (*s * gain).clamp(-32768.0, 32767.0);
        *s = boosted / 32768.0;
    }
    Some(samples)
}

/// Filter candidate BPE keyword lines against the model's `tokens.txt` vocabulary.
pub fn filter_keywords_against_tokens(candidates: &[&str], tokens_txt: &str) -> (String, usize) {
    let vocab: HashSet<&str> = tokens_txt
        .lines()
        .filter_map(|line| line.split_whitespace().next())
        .collect();
    let mut valid = Vec::new();
    for line in candidates {
        let ok = line
            .split_whitespace()
            .filter(|tok| !tok.starts_with(':') && !tok.starts_with('#') && !tok.starts_with('@'))
            .all(|tok| vocab.contains(tok));
        if ok {
            valid.push(*line);
        }
    }
    let count = valid.len();
    let mut buf = valid.join("\n");
    if !buf.is_empty() {
        buf.push('\n');
    }
    (buf, count)
}

/// Map a sherpa-onnx keyword label to `(detected, sleep_requested, human_phrase)`.
pub fn map_keyword_hit(keyword_id: &str) -> (bool, bool, &'static str) {
    let trimmed = keyword_id.trim();
    if trimmed.is_empty() {
        return (false, false, "");
    }
    if trimmed.starts_with("sleep_") {
        return (false, true, "slaap eva");
    }
    let phrase = match trimmed {
        "hey_eva"
        | "hey_ava"
        | "hay_eva"
        | "hay_ava"
        | "ey_eva"
        | "ey_ava"
        | "hey_efa"
        | "hey_afa"
        | "hay_efa"
        | "hay_afa"
        | "hey_eva_merged"
        | "hey_efa_merged"
        | "hay_eva_merged"
        | "hey_ever"
        | "hey_eefa"
        | "hey_ayva" => "hey eva",
        "he_eva" | "he_ava" | "he_efa" | "he_afa" => "hé eva",
        "hoi_eva"
        | "hoi_ava"
        | "hoy_eva"
        | "hoy_ava"
        | "hoy_eva_merged"
        | "hoy_ever"
        | "hoi_eva_merged"
        | "hoy_efa" => "hoi eva",
        "hallo_eva" | "hallo_ava" | "hallo_efa" | "hello_eva" | "hello_ava" | "hello_efa" => {
            "hallo eva"
        }
        "hi_eva" | "hi_ava" | "hi_efa" => "hi eva",
        "okay_eva"
        | "okay_ava"
        | "okay_efa"
        | "okay_ever"
        | "ok_eva"
        | "oke_eva" => "oké eva",
        _ => "hey eva",
    };
    (true, false, phrase)
}

struct WorkerArgs {
    model_dir: PathBuf,
    lib_dir: PathBuf,
    vad_model: Option<PathBuf>,
    threads: i32,
    keywords_score: f32,
    keywords_threshold: f32,
    vad_threshold: f32,
}

fn parse_args(args: &[String]) -> Result<WorkerArgs, String> {
    let mut model_dir: Option<PathBuf> = None;
    let mut lib_dir: Option<PathBuf> = None;
    let mut vad_model: Option<PathBuf> = None;
    let mut threads: i32 = 1;
    let mut keywords_score: f32 = 2.2;
    let mut keywords_threshold: f32 = 0.12;
    let mut vad_threshold: f32 = 0.30;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--model-dir" if i + 1 < args.len() => {
                model_dir = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--lib-dir" if i + 1 < args.len() => {
                lib_dir = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--vad-model" if i + 1 < args.len() => {
                vad_model = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--threads" if i + 1 < args.len() => {
                threads = args[i + 1].parse().map_err(|_| "invalid --threads")?;
                i += 2;
            }
            "--keywords-score" if i + 1 < args.len() => {
                keywords_score = args[i + 1].parse().map_err(|_| "invalid --keywords-score")?;
                i += 2;
            }
            "--keywords-threshold" if i + 1 < args.len() => {
                keywords_threshold = args[i + 1]
                    .parse()
                    .map_err(|_| "invalid --keywords-threshold")?;
                i += 2;
            }
            "--vad-threshold" if i + 1 < args.len() => {
                vad_threshold = args[i + 1].parse().map_err(|_| "invalid --vad-threshold")?;
                i += 2;
            }
            other => return Err(format!("unknown wake-worker flag: {other}")),
        }
    }

    let model_dir = model_dir.ok_or_else(|| "--model-dir is required".to_string())?;
    let lib_dir = lib_dir.ok_or_else(|| "--lib-dir is required".to_string())?;
    Ok(WorkerArgs {
        model_dir,
        lib_dir,
        vad_model,
        threads: threads.clamp(1, 4),
        keywords_score,
        keywords_threshold,
        vad_threshold,
    })
}

fn find_model_file(model_dir: &Path, prefix: &str) -> Result<PathBuf, String> {
    let entries = fs::read_dir(model_dir)
        .map_err(|e| format!("cannot read model dir {}: {e}", model_dir.display()))?;
    let mut fallback: Option<PathBuf> = None;
    for entry in entries.flatten() {
        let name = entry.file_name();
        let name_str = name.to_string_lossy();
        if name_str.starts_with(prefix) && name_str.ends_with(".onnx") {
            if name_str.ends_with(".int8.onnx") {
                return Ok(entry.path());
            }
            if fallback.is_none() {
                fallback = Some(entry.path());
            }
        }
    }
    fallback.ok_or_else(|| {
        format!(
            "missing {prefix}*.onnx in model dir {}",
            model_dir.display()
        )
    })
}

#[cfg(unix)]
mod sherpa_ffi {
    use super::*;
    use std::ffi::{CStr, CString};
    use std::os::raw::{c_char, c_float, c_int, c_void};
    use std::ptr;

    #[repr(C)]
    struct SherpaOnnxFeatureConfig {
        sample_rate: c_int,
        feature_dim: c_int,
    }

    #[repr(C)]
    struct SherpaOnnxOnlineTransducerModelConfig {
        encoder: *const c_char,
        decoder: *const c_char,
        joiner: *const c_char,
    }

    #[repr(C)]
    struct SherpaOnnxOnlineParaformerModelConfig {
        encoder: *const c_char,
        decoder: *const c_char,
    }

    #[repr(C)]
    struct SherpaOnnxOnlineZipformer2CtcModelConfig {
        model: *const c_char,
    }

    #[repr(C)]
    struct SherpaOnnxOnlineNemoCtcModelConfig {
        model: *const c_char,
    }

    #[repr(C)]
    struct SherpaOnnxOnlineToneCtcModelConfig {
        model: *const c_char,
    }

    #[repr(C)]
    struct SherpaOnnxOnlineModelConfig {
        transducer: SherpaOnnxOnlineTransducerModelConfig,
        paraformer: SherpaOnnxOnlineParaformerModelConfig,
        zipformer2_ctc: SherpaOnnxOnlineZipformer2CtcModelConfig,
        tokens: *const c_char,
        num_threads: c_int,
        provider: *const c_char,
        debug: c_int,
        model_type: *const c_char,
        modeling_unit: *const c_char,
        bpe_vocab: *const c_char,
        tokens_buf: *const c_char,
        tokens_buf_size: c_int,
        nemo_ctc: SherpaOnnxOnlineNemoCtcModelConfig,
        t_one_ctc: SherpaOnnxOnlineToneCtcModelConfig,
    }

    #[repr(C)]
    struct SherpaOnnxKaldiModelConfig {
        model_dir: *const c_char,
    }

    // 2.0.4 appended this field to the *embedded* online model config,
    // shifting all subsequent keyword-spotter fields by one pointer.
    #[repr(C)]
    struct OnlineModel204 {
        common: SherpaOnnxOnlineModelConfig,
        kaldi: SherpaOnnxKaldiModelConfig,
    }

    #[repr(C)]
    struct SherpaOnnxKeywordSpotterConfig<Model> {
        feat_config: SherpaOnnxFeatureConfig,
        model_config: Model,
        max_active_paths: c_int,
        num_trailing_blanks: c_int,
        keywords_score: c_float,
        keywords_threshold: c_float,
        keywords_file: *const c_char,
        keywords_buf: *const c_char,
        keywords_buf_size: c_int,
    }

    #[repr(C)]
    struct SherpaOnnxKeywordResult {
        keyword: *const c_char,
        tokens: *const c_char,
        tokens_arr: *const *const c_char,
        count: c_int,
        timestamps: *const c_float,
        start_time: c_float,
        json: *const c_char,
    }

    #[repr(C)]
    struct SherpaOnnxSileroVadModelConfig {
        model: *const c_char,
        threshold: c_float,
        min_silence_duration: c_float,
        min_speech_duration: c_float,
        window_size: c_int,
        max_speech_duration: c_float,
    }

    #[repr(C)]
    struct SherpaOnnxTenVadModelConfig {
        model: *const c_char,
        threshold: c_float,
        min_silence_duration: c_float,
        min_speech_duration: c_float,
        window_size: c_int,
        max_speech_duration: c_float,
    }

    #[repr(C)]
    struct SherpaOnnxVadModelConfig {
        silero_vad: SherpaOnnxSileroVadModelConfig,
        sample_rate: c_int,
        num_threads: c_int,
        provider: *const c_char,
        debug: c_int,
        ten_vad: SherpaOnnxTenVadModelConfig,
    }

    type CreateKws<Model> =
        unsafe extern "C" fn(*const SherpaOnnxKeywordSpotterConfig<Model>) -> *mut c_void;

    enum FnCreateKws {
        V203(CreateKws<SherpaOnnxOnlineModelConfig>),
        V204(CreateKws<OnlineModel204>),
    }

    impl FnCreateKws {
        unsafe fn load(handle: *mut c_void) -> Result<Self, String> {
            let version: unsafe extern "C" fn() -> *const c_char =
                load_sym(handle, "SherpaOnnxGetVersionStr")?;
            let raw = version();
            if raw.is_null() {
                return Err("Sherpa-ONNX did not report a wake-worker ABI".into());
            }
            let name = "SherpaOnnxCreateKeywordSpotter";
            match CStr::from_ptr(raw).to_bytes() {
                b"2.0.3" => Ok(Self::V203(load_sym(handle, name)?)),
                b"2.0.4" => Ok(Self::V204(load_sym(handle, name)?)),
                _ => Err("unsupported Sherpa-ONNX wake-worker ABI (expected 2.0.3 or 2.0.4)".into()),
            }
        }

        unsafe fn create(
            &self,
            model: SherpaOnnxOnlineModelConfig,
            args: &WorkerArgs,
            keywords: &CStr,
        ) -> *mut c_void {
            fn config<M>(model: M, args: &WorkerArgs, keywords: &CStr) -> SherpaOnnxKeywordSpotterConfig<M> {
                SherpaOnnxKeywordSpotterConfig {
                    feat_config: SherpaOnnxFeatureConfig {
                        sample_rate: 16_000,
                        feature_dim: 80,
                    },
                    model_config: model,
                    max_active_paths: 8,
                    num_trailing_blanks: 1,
                    keywords_score: args.keywords_score,
                    keywords_threshold: args.keywords_threshold,
                    keywords_file: ptr::null(),
                    keywords_buf: keywords.as_ptr(),
                    keywords_buf_size: keywords.to_bytes().len() as c_int,
                }
            }

            match self {
                Self::V203(create) => create(&config(model, args, keywords)),
                Self::V204(create) => {
                    let extended = OnlineModel204 {
                        common: model,
                        kaldi: SherpaOnnxKaldiModelConfig { model_dir: ptr::null() },
                    };
                    create(&config(extended, args, keywords))
                }
            }
        }
    }

    #[cfg(all(test, target_pointer_width = "64"))]
    #[test]
    fn sherpa_keyword_layout_matches_release_c_headers() {
        use std::mem::{offset_of, size_of};
        type Config203 = SherpaOnnxKeywordSpotterConfig<SherpaOnnxOnlineModelConfig>;
        type Config204 = SherpaOnnxKeywordSpotterConfig<OnlineModel204>;
        assert_eq!(size_of::<SherpaOnnxOnlineModelConfig>(), 136);
        assert_eq!(offset_of!(OnlineModel204, kaldi), 136);
        assert_eq!(size_of::<OnlineModel204>(), 144);
        assert_eq!(size_of::<Config203>(), 184);
        assert_eq!(size_of::<Config204>(), 192);
        assert_eq!(offset_of!(Config203, max_active_paths), 144);
        assert_eq!(offset_of!(Config204, max_active_paths), 152);
        assert_eq!(offset_of!(Config203, keywords_buf), 168);
        assert_eq!(offset_of!(Config204, keywords_buf), 176);
        assert_eq!(offset_of!(Config203, keywords_buf_size), 176);
        assert_eq!(offset_of!(Config204, keywords_buf_size), 184);
        assert_eq!(size_of::<SherpaOnnxKeywordResult>(), 56);
        assert_eq!(size_of::<SherpaOnnxVadModelConfig>(), 88);
    }

    type FnDestroyKws = unsafe extern "C" fn(*mut c_void);
    type FnCreateStream = unsafe extern "C" fn(*mut c_void) -> *mut c_void;
    type FnDestroyStream = unsafe extern "C" fn(*mut c_void);
    type FnAcceptWaveform = unsafe extern "C" fn(*mut c_void, c_int, *const c_float, c_int);
    type FnInputFinished = unsafe extern "C" fn(*mut c_void);
    type FnIsReady = unsafe extern "C" fn(*mut c_void, *mut c_void) -> c_int;
    type FnDecodeStream = unsafe extern "C" fn(*mut c_void, *mut c_void);
    type FnGetResult =
        unsafe extern "C" fn(*mut c_void, *mut c_void) -> *const SherpaOnnxKeywordResult;
    type FnDestroyResult = unsafe extern "C" fn(*const SherpaOnnxKeywordResult);

    type FnCreateVad =
        unsafe extern "C" fn(*const SherpaOnnxVadModelConfig, c_float) -> *mut c_void;
    type FnDestroyVad = unsafe extern "C" fn(*mut c_void);
    type FnVadAccept = unsafe extern "C" fn(*mut c_void, *const c_float, c_int);
    type FnVadEmpty = unsafe extern "C" fn(*mut c_void) -> c_int;
    type FnVadDetected = unsafe extern "C" fn(*mut c_void) -> c_int;
    type FnVadFlush = unsafe extern "C" fn(*mut c_void);
    type FnVadReset = unsafe extern "C" fn(*mut c_void);

    struct SherpaApi {
        _ort_handle: *mut c_void,
        _api_handle: *mut c_void,
        create_kws: FnCreateKws,
        destroy_kws: FnDestroyKws,
        create_stream: FnCreateStream,
        destroy_stream: FnDestroyStream,
        accept_waveform: FnAcceptWaveform,
        input_finished: FnInputFinished,
        is_ready: FnIsReady,
        decode_stream: FnDecodeStream,
        get_result: FnGetResult,
        destroy_result: FnDestroyResult,
        create_vad: FnCreateVad,
        destroy_vad: FnDestroyVad,
        vad_accept: FnVadAccept,
        vad_empty: FnVadEmpty,
        vad_detected: FnVadDetected,
        vad_flush: FnVadFlush,
        vad_reset: FnVadReset,
    }

    unsafe fn dlopen_path(path: &Path, flags: c_int) -> Result<*mut c_void, String> {
        let c_path = CString::new(path.to_string_lossy().as_bytes())
            .map_err(|_| format!("invalid path with NUL: {}", path.display()))?;
        let handle = libc::dlopen(c_path.as_ptr(), flags);
        if handle.is_null() {
            let err_ptr = libc::dlerror();
            let err = if err_ptr.is_null() {
                "unknown dlopen error".to_string()
            } else {
                CStr::from_ptr(err_ptr).to_string_lossy().into_owned()
            };
            return Err(format!("dlopen({}) failed: {err}", path.display()));
        }
        Ok(handle)
    }

    unsafe fn load_sym<T: Copy>(handle: *mut c_void, name: &str) -> Result<T, String> {
        let c_name = CString::new(name).map_err(|_| format!("invalid symbol: {name}"))?;
        let sym = libc::dlsym(handle, c_name.as_ptr());
        if sym.is_null() {
            return Err(format!("missing symbol {name} in libsherpa-onnx-c-api.so"));
        }
        Ok(std::mem::transmute_copy(&sym))
    }

    impl SherpaApi {
        fn load(lib_dir: &Path) -> Result<Self, String> {
            let ort_path = lib_dir.join("libonnxruntime.so");
            let api_path = lib_dir.join("libsherpa-onnx-c-api.so");
            unsafe {
                let ort_handle = dlopen_path(&ort_path, libc::RTLD_NOW | libc::RTLD_GLOBAL)?;
                let api_handle = dlopen_path(&api_path, libc::RTLD_NOW | libc::RTLD_LOCAL)?;
                Ok(Self {
                    _ort_handle: ort_handle,
                    _api_handle: api_handle,
                    create_kws: FnCreateKws::load(api_handle)?,
                    destroy_kws: load_sym(api_handle, "SherpaOnnxDestroyKeywordSpotter")?,
                    create_stream: load_sym(api_handle, "SherpaOnnxCreateKeywordStream")?,
                    destroy_stream: load_sym(api_handle, "SherpaOnnxDestroyOnlineStream")?,
                    accept_waveform: load_sym(api_handle, "SherpaOnnxOnlineStreamAcceptWaveform")?,
                    input_finished: load_sym(api_handle, "SherpaOnnxOnlineStreamInputFinished")?,
                    is_ready: load_sym(api_handle, "SherpaOnnxIsKeywordStreamReady")?,
                    decode_stream: load_sym(api_handle, "SherpaOnnxDecodeKeywordStream")?,
                    get_result: load_sym(api_handle, "SherpaOnnxGetKeywordResult")?,
                    destroy_result: load_sym(api_handle, "SherpaOnnxDestroyKeywordResult")?,
                    create_vad: load_sym(api_handle, "SherpaOnnxCreateVoiceActivityDetector")?,
                    destroy_vad: load_sym(api_handle, "SherpaOnnxDestroyVoiceActivityDetector")?,
                    vad_accept: load_sym(
                        api_handle,
                        "SherpaOnnxVoiceActivityDetectorAcceptWaveform",
                    )?,
                    vad_empty: load_sym(api_handle, "SherpaOnnxVoiceActivityDetectorEmpty")?,
                    vad_detected: load_sym(api_handle, "SherpaOnnxVoiceActivityDetectorDetected")?,
                    vad_flush: load_sym(api_handle, "SherpaOnnxVoiceActivityDetectorFlush")?,
                    vad_reset: load_sym(api_handle, "SherpaOnnxVoiceActivityDetectorReset")?,
                })
            }
        }
    }

    pub struct WakeEngine {
        api: SherpaApi,
        kws: *mut c_void,
        vad: *mut c_void,
        pub keyword_count: usize,
    }

    impl WakeEngine {
        pub fn new(args: &WorkerArgs) -> Result<Self, String> {
            let api = SherpaApi::load(&args.lib_dir)?;

            let encoder_path = find_model_file(&args.model_dir, "encoder-")?;
            let decoder_path = find_model_file(&args.model_dir, "decoder-")?;
            let joiner_path = find_model_file(&args.model_dir, "joiner-")?;
            let tokens_path = args.model_dir.join("tokens.txt");
            let tokens_txt = fs::read_to_string(&tokens_path)
                .map_err(|e| format!("cannot read {}: {e}", tokens_path.display()))?;
            let (kw_buf, keyword_count) =
                filter_keywords_against_tokens(DEFAULT_KEYWORDS, &tokens_txt);
            if keyword_count == 0 {
                return Err("no valid BPE wake keywords matched tokens.txt".to_string());
            }

            let c_encoder = CString::new(encoder_path.to_string_lossy().as_bytes())
                .map_err(|_| "invalid encoder path")?;
            let c_decoder = CString::new(decoder_path.to_string_lossy().as_bytes())
                .map_err(|_| "invalid decoder path")?;
            let c_joiner = CString::new(joiner_path.to_string_lossy().as_bytes())
                .map_err(|_| "invalid joiner path")?;
            let c_tokens = CString::new(tokens_path.to_string_lossy().as_bytes())
                .map_err(|_| "invalid tokens path")?;
            let c_provider = CString::new("cpu").unwrap();
            let c_kw_buf = CString::new(kw_buf.as_bytes()).map_err(|_| "invalid keyword buffer")?;

            let model = SherpaOnnxOnlineModelConfig {
                transducer: SherpaOnnxOnlineTransducerModelConfig {
                    encoder: c_encoder.as_ptr(),
                    decoder: c_decoder.as_ptr(),
                    joiner: c_joiner.as_ptr(),
                },
                paraformer: SherpaOnnxOnlineParaformerModelConfig {
                    encoder: ptr::null(),
                    decoder: ptr::null(),
                },
                zipformer2_ctc: SherpaOnnxOnlineZipformer2CtcModelConfig { model: ptr::null() },
                tokens: c_tokens.as_ptr(),
                num_threads: args.threads,
                provider: c_provider.as_ptr(),
                debug: 0,
                model_type: ptr::null(),
                modeling_unit: ptr::null(),
                bpe_vocab: ptr::null(),
                tokens_buf: ptr::null(),
                tokens_buf_size: 0,
                nemo_ctc: SherpaOnnxOnlineNemoCtcModelConfig { model: ptr::null() },
                t_one_ctc: SherpaOnnxOnlineToneCtcModelConfig { model: ptr::null() },
            };
            let kws = unsafe { api.create_kws.create(model, args, &c_kw_buf) };
            if kws.is_null() {
                return Err("SherpaOnnxCreateKeywordSpotter returned NULL".to_string());
            }

            let mut vad = ptr::null_mut();
            if let Some(vad_path) = &args.vad_model {
                if vad_path.is_file() {
                    let c_vad = CString::new(vad_path.to_string_lossy().as_bytes())
                        .map_err(|_| "invalid vad path")?;
                    let vcfg = SherpaOnnxVadModelConfig {
                        silero_vad: SherpaOnnxSileroVadModelConfig {
                            model: c_vad.as_ptr(),
                            threshold: args.vad_threshold,
                            min_silence_duration: 0.25,
                            min_speech_duration: 0.14,
                            window_size: 512,
                            max_speech_duration: 15.0,
                        },
                        sample_rate: 16_000,
                        num_threads: 1,
                        provider: c_provider.as_ptr(),
                        debug: 0,
                        ten_vad: SherpaOnnxTenVadModelConfig {
                            model: ptr::null(),
                            threshold: 0.5,
                            min_silence_duration: 0.25,
                            min_speech_duration: 0.14,
                            window_size: 256,
                            max_speech_duration: 15.0,
                        },
                    };
                    vad = unsafe { (api.create_vad)(&vcfg, 30.0) };
                }
            }

            Ok(Self {
                api,
                kws,
                vad,
                keyword_count,
            })
        }

        pub fn has_vad(&self) -> bool {
            !self.vad.is_null()
        }

        pub fn has_speech(&self, samples: &[f32]) -> bool {
            if self.vad.is_null() {
                return true;
            }
            unsafe {
                (self.api.vad_reset)(self.vad);
                let mut offset = 0usize;
                while offset < samples.len() {
                    let chunk = (samples.len() - offset).min(512);
                    (self.api.vad_accept)(self.vad, samples.as_ptr().add(offset), chunk as c_int);
                    offset += chunk;
                }
                (self.api.vad_flush)(self.vad);
                (self.api.vad_empty)(self.vad) == 0 || (self.api.vad_detected)(self.vad) != 0
            }
        }

        pub fn spot_keyword(&self, samples: &[f32]) -> Option<(String, u64)> {
            self.spot_keyword_with_lead(samples, LEAD_SILENCE_SAMPLES)
                .or_else(|| self.spot_keyword_with_lead(samples, SECOND_PASS_LEAD_SILENCE_SAMPLES))
        }

        fn spot_keyword_with_lead(
            &self,
            samples: &[f32],
            lead_samples: usize,
        ) -> Option<(String, u64)> {
            unsafe {
                let stream = (self.api.create_stream)(self.kws);
                if stream.is_null() {
                    return None;
                }
                static LEAD_ZEROS: [f32; SECOND_PASS_LEAD_SILENCE_SAMPLES] =
                    [0.0f32; SECOND_PASS_LEAD_SILENCE_SAMPLES];
                let lead = &LEAD_ZEROS[..lead_samples.min(LEAD_ZEROS.len())];
                (self.api.accept_waveform)(stream, 16_000, lead.as_ptr(), lead.len() as c_int);
                (self.api.accept_waveform)(
                    stream,
                    16_000,
                    samples.as_ptr(),
                    samples.len() as c_int,
                );
                let tail = [0.0f32; 4_800];
                (self.api.accept_waveform)(stream, 16_000, tail.as_ptr(), tail.len() as c_int);
                (self.api.input_finished)(stream);

                let lead_sec = lead_samples as f64 / 16_000.0;
                let mut hit: Option<(String, u64)> = None;
                while (self.api.is_ready)(self.kws, stream) != 0 {
                    (self.api.decode_stream)(self.kws, stream);
                    let res = (self.api.get_result)(self.kws, stream);
                    if !res.is_null() {
                        let kw_ptr = (*res).keyword;
                        if !kw_ptr.is_null() {
                            let kw = CStr::from_ptr(kw_ptr).to_string_lossy().trim().to_string();
                            if !kw.is_empty() && hit.is_none() {
                                let count = (*res).count;
                                let ts_ptr = (*res).timestamps;
                                let end_sec = if count > 0 && !ts_ptr.is_null() {
                                    let last_ts = *ts_ptr.add((count - 1) as usize);
                                    ((last_ts.max(0.0) as f64) - lead_sec + 0.18).max(0.0)
                                } else {
                                    (((*res).start_time.max(0.0) as f64) - lead_sec + 0.75).max(0.0)
                                };
                                hit = Some((kw, (end_sec * 1000.0).round() as u64));
                            }
                        }
                        (self.api.destroy_result)(res);
                    }
                }
                (self.api.destroy_stream)(stream);
                hit
            }
        }
    }

    impl Drop for WakeEngine {
        fn drop(&mut self) {
            unsafe {
                if !self.vad.is_null() {
                    (self.api.destroy_vad)(self.vad);
                }
                if !self.kws.is_null() {
                    (self.api.destroy_kws)(self.kws);
                }
            }
        }
    }
}

#[cfg(unix)]
pub fn cmd_wake_worker(args: &[String]) -> Result<(), String> {
    let parsed = parse_args(args)?;
    let engine = sherpa_ffi::WakeEngine::new(&parsed)?;

    let stdout = io::stdout();
    let mut out = stdout.lock();
    let ready = json!({
        "ready": true,
        "engine": "rust-sherpa-kws-3.3m",
        "vad": engine.has_vad(),
        "keywords": engine.keyword_count,
    });
    writeln!(out, "{ready}").map_err(|e| format!("stdout write failed: {e}"))?;
    out.flush().map_err(|e| format!("stdout flush failed: {e}"))?;

    let stdin = io::stdin();
    for line_res in stdin.lock().lines() {
        let line = match line_res {
            Ok(l) => l,
            Err(_) => break,
        };
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let t0 = Instant::now();
        let response = match serde_json::from_str::<Value>(trimmed) {
            Ok(req) => {
                let b64 = req.get("pcm_b64").and_then(|v| v.as_str()).unwrap_or("");
                match BASE64_STANDARD.decode(b64.trim()) {
                    Ok(raw_pcm) if raw_pcm.len() >= MIN_PCM_BYTES && raw_pcm.len() <= MAX_PCM_BYTES => {
                        match pcm16_le_to_f32_with_agc(&raw_pcm) {
                            None => json!({
                                "ok": true,
                                "detected": false,
                                "engine": "rust-energy-gate",
                                "vad": false,
                                "sleep_requested": false,
                                "latency_ms": t0.elapsed().as_millis() as u64,
                            }),
                            Some(samples) => {
                                if !engine.has_speech(&samples) {
                                    json!({
                                        "ok": true,
                                        "detected": false,
                                        "engine": "rust-silero-vad-gate",
                                        "vad": false,
                                        "sleep_requested": false,
                                        "latency_ms": t0.elapsed().as_millis() as u64,
                                    })
                                } else {
                                    let audio_duration_ms = (samples.len() as u64 * 1000) / 16_000;
                                    let (kw_id, keyword_end_ms) = engine
                                        .spot_keyword(&samples)
                                        .unwrap_or_else(|| (String::new(), 0));
                                    let (detected, sleep_requested, phrase) = map_keyword_hit(&kw_id);
                                    json!({
                                        "ok": true,
                                        "detected": detected,
                                        "engine": "rust-sherpa-kws-3.3m",
                                        "vad": true,
                                        "wake_phrase": phrase,
                                        "keyword_id": kw_id,
                                        "keyword_end_ms": keyword_end_ms,
                                        "audio_duration_ms": audio_duration_ms,
                                        "sleep_requested": sleep_requested,
                                        "latency_ms": t0.elapsed().as_millis() as u64,
                                    })
                                }
                            }
                        }
                    }
                    Ok(_) => json!({
                        "ok": true,
                        "detected": false,
                        "engine": "rust-energy-gate",
                        "vad": false,
                        "sleep_requested": false,
                        "latency_ms": t0.elapsed().as_millis() as u64,
                    }),
                    Err(e) => json!({
                        "ok": false,
                        "detected": false,
                        "error": format!("invalid base64: {e}"),
                        "latency_ms": t0.elapsed().as_millis() as u64,
                    }),
                }
            }
            Err(e) => json!({
                "ok": false,
                "detected": false,
                "error": format!("invalid json: {e}"),
                "latency_ms": t0.elapsed().as_millis() as u64,
            }),
        };
        if writeln!(out, "{response}").is_err() || out.flush().is_err() {
            break;
        }
    }
    Ok(())
}

#[cfg(not(unix))]
pub fn cmd_wake_worker(_args: &[String]) -> Result<(), String> {
    Err("wake-worker is supported on Unix/Linux appliances only".to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn silence_is_rejected_before_onnx() {
        let zeros = vec![0u8; 6400];
        assert!(pcm16_le_to_f32_with_agc(&zeros).is_none());

        // Quiet hum below 320 peak
        let mut quiet = Vec::with_capacity(6400);
        for _ in 0..3200 {
            quiet.extend_from_slice(&200i16.to_le_bytes());
        }
        assert!(pcm16_le_to_f32_with_agc(&quiet).is_none());
    }

    #[test]
    fn far_field_speech_is_boosted_and_normalized() {
        let mut pcm = Vec::with_capacity(6400);
        for i in 0..3200 {
            let v: i16 = if i % 2 == 0 { 3500 } else { -3500 };
            pcm.extend_from_slice(&v.to_le_bytes());
        }
        let samples = pcm16_le_to_f32_with_agc(&pcm).expect("speech should pass energy gate");
        assert_eq!(samples.len(), 3200);
        // 3500 * 6.0 = 21000 -> 21000 / 32768 = ~0.6408
        assert!(samples[0] > 0.60 && samples[0] < 0.68);
        assert!(samples[1] < -0.60 && samples[1] > -0.68);
    }

    #[test]
    fn loud_speech_is_not_over_amplified() {
        let mut pcm = Vec::with_capacity(6400);
        for _ in 0..3200 {
            pcm.extend_from_slice(&24000i16.to_le_bytes());
        }
        let samples = pcm16_le_to_f32_with_agc(&pcm).expect("loud speech should pass");
        let expected = 24000.0 / 32768.0;
        assert!((samples[0] - expected).abs() < 1e-4);
    }

    #[test]
    fn keyword_filter_drops_unknown_bpe_pieces() {
        let tokens = "<blk> 0\n▁HE 1\nY 2\n▁E 3\nV 4\nA 5\n";
        let (buf, count) = filter_keywords_against_tokens(
            &[
                "▁HE Y ▁E V A :1.8 #0.20 @hey_eva",
                "▁MISSING ▁E V A :1.8 #0.20 @bad",
            ],
            tokens,
        );
        assert_eq!(count, 1);
        assert_eq!(buf, "▁HE Y ▁E V A :1.8 #0.20 @hey_eva\n");
    }

    #[test]
    fn keyword_mapping_distinguishes_wake_and_sleep() {
        assert_eq!(map_keyword_hit("hey_eva"), (true, false, "hey eva"));
        assert_eq!(map_keyword_hit("hey_eva_merged"), (true, false, "hey eva"));
        assert_eq!(map_keyword_hit("he_eva"), (true, false, "hé eva"));
        assert_eq!(map_keyword_hit("he_afa"), (true, false, "hé eva"));
        assert_eq!(map_keyword_hit("hoi_eva"), (true, false, "hoi eva"));
        assert_eq!(map_keyword_hit("hoy_eva_merged"), (true, false, "hoi eva"));
        assert_eq!(map_keyword_hit("hallo_efa"), (true, false, "hallo eva"));
        assert_eq!(map_keyword_hit("okay_ever"), (true, false, "oké eva"));
        assert_eq!(map_keyword_hit("sleep_eva"), (false, true, "slaap eva"));
        assert_eq!(map_keyword_hit(""), (false, false, ""));
    }
}

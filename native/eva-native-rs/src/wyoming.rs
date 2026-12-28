//! Incremental Wyoming STT transport. One decoder belongs to one authorised
//! connection. No socket, callback, speaker identity or retained conversation.
use serde::Deserialize;

// Both the embedded decoder and the C ABI require JSON objects, never positional arrays.
pub(super) struct Object<T>(pub(super) T);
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

// Only scalar metadata has meaning. Consume other values as invalid without
// letting any key in an arbitrary object select a serde_json representation.
#[derive(Deserialize, Default)]
#[serde(untagged)]
enum Field {
    #[default]
    Null,
    Integer(u64),
    Text(String),
    Invalid(serde::de::IgnoredAny),
}

const HEADER_LIMIT: usize = 65_536;
const DATA_LIMIT: usize = 262_144;
const PAYLOAD_LIMIT: usize = 4 * 1024 * 1024;
const MAX_TURN: usize = 45 * 16_000 * 2;

// Keep absent keys distinct from explicit null. Extra metadata replaces
// inline data before interpreting only the fields of the current event type.
fn present<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Option<Field>, D::Error> {
    Field::deserialize(d).map(Some)
}

#[derive(Default, Deserialize)]
struct Fields {
    #[serde(default, deserialize_with = "present")]
    language: Option<Field>,
    #[serde(default, deserialize_with = "present")]
    rate: Option<Field>,
    #[serde(default, deserialize_with = "present")]
    width: Option<Field>,
    #[serde(default, deserialize_with = "present")]
    channels: Option<Field>,
}

#[derive(Deserialize)]
struct Header {
    #[serde(rename = "type")]
    kind: String,
    data: Option<Object<Fields>>,
    #[serde(default)]
    data_length: usize,
    #[serde(default)]
    payload_length: usize,
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct Format {
    rate: usize,
    width: usize,
    channels: usize,
}

impl Default for Format {
    fn default() -> Self {
        Self {
            rate: 16000,
            width: 2,
            channels: 1,
        }
    }
}

impl Format {
    fn update(self, inline: Fields, extra: Fields) -> Option<Self> {
        fn integer(value: Option<Field>, default: usize) -> Option<usize> {
            match value {
                None => Some(default),
                Some(Field::Integer(v)) => usize::try_from(v).ok(),
                _ => None,
            }
        }
        let f = Self {
            rate: integer(extra.rate.or(inline.rate), self.rate)?,
            width: integer(extra.width.or(inline.width), self.width)?,
            channels: integer(extra.channels.or(inline.channels), self.channels)?,
        };
        ((8000..=192000).contains(&f.rate)
            && matches!(f.width, 1 | 2 | 4)
            && (1..=8).contains(&f.channels))
        .then_some(f)
    }

    fn sample(self, frame: &[u8]) -> i16 {
        match self.width {
            1 => (i16::from(frame[0]) - 128) * 256,
            2 => {
                let sum: i32 = frame
                    .chunks_exact(2)
                    .map(|pair| i32::from(i16::from_le_bytes([pair[0], pair[1]])))
                    .sum();
                sum.div_euclid(self.channels as i32) as i16
            }
            // Existing PCM convention uses the first channel for 8 and 32 bit.
            _ => i16::from_le_bytes([frame[2], frame[3]]),
        }
    }
}

/// Shared by the older batch PCM ABI and the edge CLI. Address only the
/// selected input frames, without constructing channel or resampling vectors.
pub(super) fn normalize(raw: &[u8], rate: u32, width: u32, channels: u32) -> Option<Vec<u8>> {
    let fmt = Format::default().update(
        Fields::default(),
        Fields {
            rate: Some(Field::Integer(rate.into())),
            width: Some(Field::Integer(width.into())),
            channels: Some(Field::Integer(channels.into())),
            language: None,
        },
    )?;
    let step = fmt.width * fmt.channels;
    let frames = raw.len() / step;
    if frames == 0 {
        return Some(Vec::new());
    }
    let ratio = fmt.rate as f64 / 16000.;
    let samples = ((frames as f64 / ratio) as usize).max(1);
    if samples > 16_000_000 {
        return None;
    }
    if fmt == Format::default() {
        return Some(raw[..frames * 2].to_vec());
    }
    let mut out = Vec::with_capacity(samples * 2);
    for i in 0..samples {
        let start = (((i as f64 * ratio) as usize).min(frames - 1)) * step;
        out.extend_from_slice(&fmt.sample(&raw[start..start + step]).to_le_bytes());
    }
    Some(out)
}

#[derive(Default)]
struct Turn {
    format: Format,
    input_bytes: usize,
    tail: [u8; 32],
    pcm: Vec<u8>,
}

impl Turn {
    fn extend(&mut self, mut bytes: &[u8]) -> Option<()> {
        let fmt = self.format;
        let width = fmt.channels * fmt.width;
        let before = self.input_bytes;
        self.input_bytes = before.checked_add(bytes.len())?;
        if self.input_bytes > fmt.rate * width * 45 {
            return None;
        }
        if fmt == Format::default() {
            self.pcm.extend_from_slice(bytes);
            return Some(());
        }
        let ratio = fmt.rate as f64 / 16000.;
        let mut start = before / width;
        let partial = before % width;
        if partial > 0 {
            let count = (width - partial).min(bytes.len());
            self.tail[partial..partial + count].copy_from_slice(&bytes[..count]);
            bytes = &bytes[count..];
            if partial + count < width {
                return Some(());
            }
            let frame = fmt.sample(&self.tail[..width]);
            while ((self.pcm.len() / 2) as f64 * ratio) as usize == start {
                self.pcm.extend_from_slice(&frame.to_le_bytes());
            }
            start += 1;
        }
        // Keep the global sampling position across both event and TCP splits.
        let end = self.input_bytes / width;
        loop {
            let index = ((self.pcm.len() / 2) as f64 * ratio) as usize;
            if index >= end {
                break;
            }
            let offset = (index - start) * width;
            let sample = fmt.sample(&bytes[offset..offset + width]);
            self.pcm.extend_from_slice(&sample.to_le_bytes());
        }
        let rem = self.input_bytes % width;
        self.tail[..rem].copy_from_slice(&bytes[bytes.len() - rem..]);
        Some(())
    }

    fn finish(mut self) -> Vec<u8> {
        let fmt = self.format;
        let frames = self.input_bytes / (fmt.width * fmt.channels);
        let samples = if frames == 0 {
            0
        } else {
            ((frames as f64 / (fmt.rate as f64 / 16000.)) as usize).max(1)
        };
        self.pcm.truncate((samples * 2).min(MAX_TURN));
        self.pcm
    }
}

#[derive(Default)]
pub struct Decoder {
    wire: Vec<u8>,
    pending: Option<Header>,
    remaining: usize,
    chunk: bool,
    pub(super) language: String,
    turn: Turn,
    pub(super) ready: Vec<u8>,
    failed: bool,
}

impl Decoder {
    fn event(&mut self, header: Header, extra: Fields) -> Option<i32> {
        let inline = header.data.map(|d| d.0).unwrap_or_default();
        let kind = header.kind.as_str();
        self.chunk = kind == "audio-chunk";
        self.remaining = header.payload_length;
        if self.remaining != 0
            && matches!(
                kind,
                "describe" | "transcribe" | "asr-start" | "audio-start" | "audio-stop"
            )
        {
            return None;
        }
        match kind {
            "describe" => return Some(1),
            "transcribe" | "asr-start" => {
                let value = extra.language.or(inline.language).unwrap_or_default();
                let language = match &value {
                    Field::Null => "",
                    Field::Text(s) => s.as_str(),
                    _ => return None,
                };
                if language.len() > 64 || language.chars().any(char::is_control) {
                    return None;
                }
                self.language = language.trim().to_owned();
                self.turn = Turn::default();
            }
            "audio-start" => {
                self.turn = Turn {
                    format: Format::default().update(inline, extra)?,
                    ..Turn::default()
                };
            }
            "audio-chunk" => {
                let f = self.turn.format.update(inline, extra)?;
                if self.turn.input_bytes > 0 && self.turn.format != f {
                    return None;
                }
                if self.remaining > 45 * f.rate * f.width * f.channels - self.turn.input_bytes {
                    return None;
                }
                self.turn.format = f;
            }
            "audio-stop" => {
                self.ready = std::mem::take(&mut self.turn).finish();
                return Some(2);
            }
            _ => {} // Consume unknown extension events without interpreting their payload.
        }
        Some(0)
    }

    // Stop exactly at the first response boundary so Python can preserve
    // request/reply ordering and apply backpressure on a pipelined socket.
    pub(super) fn feed(&mut self, bytes: &[u8], used: &mut usize) -> Option<i32> {
        let mut complete = false;
        while *used < bytes.len() {
            let rest = &bytes[*used..];
            if self.remaining > 0 {
                let n = self.remaining.min(rest.len());
                if self.chunk {
                    self.turn.extend(&rest[..n])?;
                }
                self.remaining -= n;
                *used += n;
                complete |= self.remaining == 0;
                continue;
            }
            if self.pending.is_none() {
                let lf = rest.iter().position(|&b| b == b'\n');
                let n = lf.map_or(rest.len(), |i| i + 1);
                if n + self.wire.len() > HEADER_LIMIT {
                    return None;
                }
                self.wire.extend_from_slice(&rest[..n]);
                *used += n;
                if lf.is_none() {
                    break;
                }
                let Object(header): Object<Header> = serde_json::from_slice(&self.wire).ok()?;
                self.wire.clear();
                if header.data_length > DATA_LIMIT
                    || header.payload_length > PAYLOAD_LIMIT
                    || header.kind.trim().is_empty()
                    || header.kind.len() > 128
                    || header.kind.chars().any(char::is_control)
                {
                    return None;
                }
                self.pending = Some(header);
            }
            let len = self.pending.as_ref()?.data_length;
            let n = (len - self.wire.len()).min(bytes.len() - *used);
            self.wire.extend_from_slice(&bytes[*used..*used + n]);
            *used += n;
            if self.wire.len() != len {
                break;
            }
            let extra = if len == 0 {
                Fields::default()
            } else {
                serde_json::from_slice::<Object<Fields>>(&self.wire).ok()?.0
            };
            // Never pin an unusually large metadata buffer to an idle connection.
            if self.wire.capacity() > HEADER_LIMIT {
                self.wire = Vec::new();
            } else {
                self.wire.clear();
            }
            let header = self.pending.take()?;
            let action = self.event(header, extra)?;
            if action != 0 {
                return Some(action);
            }
            complete |= self.remaining == 0;
        }
        Some(if complete { 3 } else { 0 })
    }
}

#[repr(C)]
#[derive(Default)]
pub struct Reply {
    used: usize,
    pcm: *const u8,
    size: usize,
    language: *const u8,
    language_len: usize,
}

#[no_mangle]
pub extern "C" fn eva_wyoming_open_v1() -> *mut Decoder {
    Box::into_raw(Box::<Decoder>::default())
}

/// # Safety
/// Caller owns a live, exclusive decoder. Input contains len readable bytes.
/// Reply is a disjoint writable struct. Returned audio and language are borrowed
/// until clear/close. Codes: 0 incomplete, 1 describe, 2 audio, 3 consumed,
/// -1 terminal malformed input. No fallback or reuse after an error.
#[no_mangle]
pub unsafe extern "C" fn eva_wyoming_feed_v1(
    decoder: *mut Decoder,
    raw: *const u8,
    len: usize,
    reply: *mut Reply,
) -> i32 {
    if decoder.is_null() || raw.is_null() || reply.is_null() || !(1..=65536).contains(&len) {
        return -1;
    }
    let state = unsafe { &mut *decoder };
    let mut result = Reply::default();
    let code = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        if state.failed || !state.ready.is_empty() {
            return None;
        }
        state.feed(
            unsafe { std::slice::from_raw_parts(raw, len) },
            &mut result.used,
        )
    }))
    .ok()
    .flatten()
    .unwrap_or(-1);
    if code == -1 {
        state.failed = true;
    }
    if code == 2 {
        result.pcm = state.ready.as_ptr();
        result.size = state.ready.len();
        result.language = state.language.as_ptr();
        result.language_len = state.language.len();
    }
    unsafe {
        reply.write(result);
    }
    code
}

/// # Safety
/// Exclusive decoder returned by open. Invalidate all borrowed reply slices.
#[no_mangle]
pub unsafe extern "C" fn eva_wyoming_clear_v1(decoder: *mut Decoder) {
    if let Some(state) = unsafe { decoder.as_mut() } {
        state.ready = Vec::new();
        state.language = String::new();
    }
}

/// # Safety
/// Free a decoder from open exactly once after all borrowed slices expire.
#[no_mangle]
pub unsafe extern "C" fn eva_wyoming_close_v1(decoder: *mut Decoder) {
    if !decoder.is_null() {
        drop(unsafe { Box::from_raw(decoder) });
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn splits_keep_channel_and_resampling_phase() {
        let raw: Vec<u8> = (0..4097).map(|i| (i * 137) as u8).collect();
        for rate in [8000, 11025, 16000, 22050, 44100, 48000, 192000] {
            for width in [1, 2, 4] {
                for channels in [1, 2, 3, 8] {
                    let expected = normalize(&raw, rate, width, channels).unwrap();
                    for split in [1, 3, 19, 512, 1023] {
                        let mut turn = Turn {
                            format: Format {
                                rate: rate as usize,
                                width: width as usize,
                                channels: channels as usize,
                            },
                            ..Turn::default()
                        };
                        for part in raw.chunks(split) {
                            turn.extend(part).unwrap();
                        }
                        assert_eq!(turn.finish(), expected);
                    }
                }
            }
        }
        assert!(normalize(&raw, 1, 1, 1).is_none());
    }

    #[test]
    fn framing_ignores_extension_payload_and_preserves_pipeline_boundary() {
        let prefix = b"{\"type\":\"extension\",\"payload_length\":3}\n{}\\";
        let info = b"{\"type\":\"describe\"}\n";
        let input = [prefix.as_slice(), info, info].concat();
        for split in 1..=input.len() {
            let mut reader = Decoder::default();
            let mut at = 0;
            let mut count = 0;
            while at < input.len() {
                let mut used = 0;
                let code = reader
                    .feed(&input[at..(at + split).min(input.len())], &mut used)
                    .unwrap();
                assert!(used > 0);
                at += used;
                if code == 1 {
                    count += 1;
                    assert_eq!(at, prefix.len() + count * info.len());
                }
            }
            assert_eq!(count, 2);
        }
    }

    #[test]
    fn never_dispatch_partial_overlong_commands_or_bad_lengths() {
        for event in [
            r#"{"type":"audio-chunk","payload_length":1440001}"#,
            r#"{"type":"audio-start","data":{"rate":1}}"#,
            r#"{"type":"audio-chunk","payload_length":true}"#,
            r#"{"type":"audio-start","data":{"width":null}}"#,
            r#"{"type":"describe","data_length":262145}"#,
            r#"{"type":"audio-stop","payload_length":1}"#,
            r#"["describe"]"#,
        ] {
            let mut decoder = Decoder::default();
            assert!(decoder
                .feed(format!("{event}\n").as_bytes(), &mut 0)
                .is_none());
        }
    }
}

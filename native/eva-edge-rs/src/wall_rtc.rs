//! One isolated WebRTC peer per authenticated wall connection. The WebView
//! exchanges PCM only. No account keys, HTTP server or tools in this worker.
use base64::{engine::general_purpose::STANDARD, Engine};
use opus::{Application, Channels, Decoder, Encoder};
use serde_json::{json, Value};
use std::io::{self, BufRead};
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::mpsc;
use webrtc::api::interceptor_registry::register_default_interceptors;
use webrtc::api::media_engine::{MediaEngine, MIME_TYPE_OPUS};
use webrtc::api::APIBuilder;
use webrtc::interceptor::registry::Registry;
use webrtc::media::Sample;
use webrtc::peer_connection::sdp::session_description::RTCSessionDescription;
use webrtc::rtp_transceiver::rtp_codec::RTCRtpCodecCapability;
use webrtc::track::track_local::track_local_static_sample::TrackLocalStaticSample;

const FRAME: usize = 640;
const QUEUE: usize = 600;

pub fn run() -> Result<(), String> {
    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()
        .map_err(|e| e.to_string())?;
    rt.block_on(peer()).map_err(|e| e.to_string())
}

async fn peer() -> Result<(), Box<dyn std::error::Error>> {
    let mut media = MediaEngine::default();
    media.register_default_codecs()?;
    let registry = register_default_interceptors(Registry::new(), &mut media)?;
    let api = APIBuilder::new()
        .with_media_engine(media)
        .with_interceptor_registry(registry)
        .build();
    let pc = api.new_peer_connection(Default::default()).await?;
    let track = Arc::new(TrackLocalStaticSample::new(
        RTCRtpCodecCapability {
            mime_type: MIME_TYPE_OPUS.into(),
            clock_rate: 48000,
            channels: 2,
            sdp_fmtp_line: "minptime=10;useinbandfec=1".into(),
            ..Default::default()
        },
        "mic".into(),
        "wall".into(),
    ));
    let sender = pc.add_track(track.clone()).await?;
    tokio::spawn(async move {
        let mut buf = [0; 1600];
        while sender.read(&mut buf).await.is_ok() {}
    });
    let dc = pc.create_data_channel("oai-events", None).await?;
    let (ready, mut events) = mpsc::channel::<bool>(4);
    let opened = ready.clone();
    dc.on_open(Box::new(move || {
        Box::pin(async move {
            let _ = opened.send(true).await;
        })
    }));
    dc.on_close(Box::new(move || {
        let tx = ready.clone();
        Box::pin(async move {
            let _ = tx.send(false).await;
        })
    }));
    dc.on_message(Box::new(move |msg| {
        Box::pin(async move {
            let Ok(ev) = serde_json::from_slice::<Value>(&msg.data) else {
                return;
            };
            let ty = ev["type"].as_str().unwrap_or("");
            if matches!(
                ty,
                "session.started"
                    | "turn.created"
                    | "turn.done"
                    | "turn.interrupted"
                    | "error"
                    | "session.closed"
            ) {
                println!("{}", json!({"event":ty,"role":ev["turn"]["role"]}));
            }
        })
    }));
    pc.on_track(Box::new(move |remote, _, _| {
        Box::pin(async move {
            if !remote
                .codec()
                .capability
                .mime_type
                .eq_ignore_ascii_case(MIME_TYPE_OPUS)
            {
                return;
            }
            let Ok(mut decoder) = Decoder::new(24000, Channels::Mono) else {
                return;
            };
            let mut out = [0i16; 2880];
            let mut next = None;
            while let Ok((packet, _)) = remote.read_rtp().await {
                let seq = packet.header.sequence_number;
                if let Some(expected) = next {
                    let lost = seq.wrapping_sub(expected);
                    if lost > 32767 {
                        continue;
                    }
                    for _ in 0..lost.min(3) {
                        if let Ok(n) = decoder.decode(&[], &mut out[..480], false) {
                            emit_pcm(&out[..n]);
                        }
                    }
                }
                next = Some(seq.wrapping_add(1));
                if let Ok(n) = decoder.decode(&packet.payload, &mut out, false) {
                    emit_pcm(&out[..n]);
                }
            }
            println!(r#"{{"event":"session.closed"}}"#);
        })
    }));
    let offer = pc.create_offer(None).await?;
    let mut gathered = pc.gathering_complete_promise().await;
    pc.set_local_description(offer).await?;
    let _ = tokio::time::timeout(Duration::from_secs(2), gathered.recv()).await;
    println!(
        "{}",
        json!({"offer":pc.local_description().await.ok_or("no offer")?.sdp})
    );
    let (tx, mut rx) = mpsc::channel::<Vec<u8>>(QUEUE);
    std::thread::spawn(move || {
        for line in io::stdin().lock().lines() {
            let Ok(raw) = line else { break };
            if raw.len() > 192000 {
                break;
            }
            let Ok(bytes) = STANDARD.decode(raw) else {
                break;
            };
            if tx.try_send(bytes).is_err() {
                break;
            }
        }
    });
    let answer = tokio::time::timeout(Duration::from_secs(20), rx.recv())
        .await?
        .ok_or("no answer")?;
    pc.set_remote_description(RTCSessionDescription::answer(String::from_utf8(answer)?)?)
        .await?;
    if tokio::time::timeout(Duration::from_secs(12), events.recv()).await? != Some(true) {
        return Err("no data channel".into());
    }
    println!(r#"{{"event":"ready"}}"#);
    let mut encoder = Encoder::new(16000, Channels::Mono, Application::Voip)?;
    let mut pcm = [0i16; 320];
    let frame_time = Duration::from_millis(20);
    let mut probe = Probe::default();
    let mut due = tokio::time::Instant::now();
    loop {
        tokio::select! {
            _=events.recv()=>break,
            _=tokio::time::sleep_until(due)=>{}
        }
        let depth = rx.len();
        let data = if depth > 0 { rx.try_recv().ok() } else { None };
        let input = data.as_deref().unwrap_or(&[]);
        match wall_frame(
            dc.ready_state() == webrtc::data_channel::data_channel_state::RTCDataChannelState::Open,
            rx.is_closed(),
            depth,
            input.len(),
        ) {
            Frame::Stop => break,
            Frame::Silence => pcm.fill(0),
            Frame::Send => {
                for (dst, b) in pcm.iter_mut().zip(input.chunks_exact(2)) {
                    *dst = i16::from_le_bytes([b[0], b[1]]);
                }
            }
        }
        probe.push(&pcm);
        let bytes = encoder.encode_vec(&pcm, 1275)?;
        track
            .write_sample(&Sample {
                data: bytes.into(),
                duration: frame_time,
                ..Default::default()
            })
            .await?;
        // RTP always advances by 20ms. Drain verified pre-roll before resuming the live cadence.
        let step = if depth > 6 {
            Duration::from_millis(4)
        } else {
            frame_time
        };
        due = (due + step).max(tokio::time::Instant::now());
    }
    pc.close().await?;
    Ok(())
}

fn emit_pcm(samples: &[i16]) {
    let bytes: Vec<_> = samples.iter().flat_map(|x| x.to_le_bytes()).collect();
    println!("{}", json!({"pcm":STANDARD.encode(bytes)}));
}
// Same decision table as EvaPolicy.wallFrame. The only producer of
// Connected is the accepted, data-channel-open branch in peer().
#[derive(Debug, PartialEq, Eq)]
enum Frame {
    Stop,
    Silence,
    Send,
}
fn wall_frame(connected: bool, closed: bool, depth: usize, bytes: usize) -> Frame {
    if !connected || closed || depth >= QUEUE {
        Frame::Stop
    } else if depth == 0 {
        Frame::Silence
    } else if bytes == FRAME {
        Frame::Send
    } else {
        Frame::Stop
    }
}

// Reuse the outgoing microphone frames. Never sample the remote speaker.
// This window is for identity only. It never commits a conversational turn.
#[derive(Default)]
struct Probe {
    audio: Vec<u8>,
    voiced: usize,
    quiet: usize,
    sampled: bool,
}
impl Probe {
    fn push(&mut self, pcm: &[i16; 320]) {
        let power: i64 = pcm.iter().map(|&v| i64::from(v).pow(2)).sum();
        if power > 320 * 410 * 410 {
            if self.voiced == 0 {
                println!(r#"{{"event":"speaker.begin"}}"#);
            }
            self.voiced += 1;
            self.quiet = 0;
        } else {
            self.quiet += 1;
        }
        if self.voiced == 0 {
            return;
        }
        if self.sampled {
            if self.quiet >= 12 {
                *self = Self::default();
            }
            return;
        }
        self.audio.extend(pcm.iter().flat_map(|x| x.to_le_bytes()));
        if self.audio.len() >= FRAME * 65 || self.quiet >= 12 {
            if self.voiced >= 8 && self.audio.len() >= FRAME * 20 {
                println!("{}", json!({"probe":STANDARD.encode(&self.audio)}));
            }
            if self.quiet >= 12 {
                *self = Self::default();
            } else {
                self.sampled = true;
                self.audio.clear();
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    // The existing appliance distribution hashes Cargo.toml and the original
    // entrypoints. Fail CI on a stale media fingerprint before packaging.
    #[test]
    fn distribution_tracks_wall_source() {
        use sha2::{Digest, Sha256};
        let source = include_str!("wall_rtc.rs").replace('\r', "");
        let hash = format!("{:x}", Sha256::digest(source.as_bytes()));
        assert!(
            include_str!("../Cargo.toml").contains(&hash),
            "update wall-rtc-sha256 to {hash}"
        );
    }

    #[test]
    fn only_a_complete_frame_on_an_open_bounded_stream_can_leave() {
        for open in [true, false] {
            for closed in [true, false] {
                for depth in [0, 1, 6, QUEUE - 1, QUEUE, QUEUE + 1] {
                    for bytes in [0, 639, 640, 641] {
                        assert_eq!(
                            wall_frame(open, closed, depth, bytes) == Frame::Send,
                            open && !closed && depth > 0 && depth < QUEUE && bytes == 640
                        );
                    }
                }
            }
        }
    }
}

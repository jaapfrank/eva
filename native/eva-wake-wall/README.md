# Wall wake word

The UniFi WebView runs the Rust classifier in one dedicated worker. It shares the
wall microphone's 16 kHz clock. The worker downloads two same-origin assets at
startup, then scores speech windows in memory. It has no WebAssembly imports.
Only an accepted start sends a bounded clip to the paired speaker check.
A local wake on the Codex WebRTC route forwards the original question on
the existing muted sender as soon as the peer is ready. It bypasses speculative
transcription and speakable text. The microphone takes over when the buffer
drains. Only state flags and counters enter the closing diagnostic.
The speaker check does not authorize actions. A stopped worker leaves tap-to-talk
available and retries loading after 15 seconds. The usual live session and
transcription still need the existing service and connectivity.

## Fast and quiet starts

The first check still runs after 46 frames of 20 ms for continuous speech.
Rust shares one log-mel calculation across alignments. On a near miss it
moves the first frame by 40 or 80 ms and also checks the first 720 ms from the
rise. Scores from the two alignments must support a short match. An isolated
loud sound does not open a second microphone. If quieter speech immediately
precedes the normal 80 ms lead, a local retry can see at most another 200 ms
from the ring. Only the worker gets that extra copy. It clears the transferred
PCM and its WebAssembly input after each check.

## Handoff on a paired UniFi display

The adaptive room gate decides when to listen. After a match the local
opening uses a separate 0.0025 RMS release threshold, retaining another
160 ms for quiet consonants. It preserves speech recorded during replay.
The first buffer starts 120 ms after replacing the track. Later buffers
start immediately. Two consecutive near-constant windows of at least
500 ms at similar levels release the live microphone. The same handback
happens after a total 20 s of replay at the next buffer boundary. A
continuous sound at that boundary can lose the last buffered interval.
An oversized original opening is still rejected before sending anything.

The capture graph requests a silent output. The live receiver keeps the
speaker. A WebView that ignores this option still uses the default output.
A surface crash on an audio output thread motivated this change. A successful
browser test cannot establish that the device crash has been fixed.
With the wall selected as the default kiosk, an old top-level 3D kiosk URL
redirects to the wall on recovery. The 3D button uses the embedded stage.

An existing paired dashboard refresh includes a fixed readiness flag when the
worker is ready, the audio clock is running and a frame arrived within 2.5 s.
The service logs the reported sink mode once per boot for the UniFi user agent. This
diagnostic says nothing about speech content, successful detections, speaker
identity or permission to act.

## Build and test

From the repository root, with rustc 1.100.1 and the wasm32-unknown-unknown target

```bash
rustup target add wasm32-unknown-unknown
rustc --edition 2021 --target wasm32-unknown-unknown --crate-type cdylib -C opt-level=3 -C strip=symbols -C lto -C panic=abort -C codegen-units=1 native/eva-wake-wall/lib.rs -o src/eva/adapters/api/dashboard_static/eva-wake-local.wasm
rustc --edition 2021 --test native/eva-wake-wall/lib.rs -o /tmp/eva-wake-tests
/tmp/eva-wake-tests
node --test development/tests/api/test_wake_audio_clock.cjs
PYTHONPATH=src:development:. EVA_FIXTURE_WAKE_PCM=native/eva-wake-wall/synthetic-hey-eva.pcm \
    python development/tools/test_wall_voice_browser.py
```

The Chromium workflow supplies Playwright and a browser. The checked-in test
input is a synthetic Dutch question, “Hé Eva, hoe laat is het?”, spoken by Piper
Pim. It contains mono, signed little-endian 16 kHz PCM. It is a regression case
for audio handover and is excluded from accuracy evidence.

## Model provenance and limits

Training uses synthetic audio only. The Dutch Piper voices are
[Pim](https://huggingface.co/rhasspy/piper-voices/blob/main/nl/nl_NL/pim/medium/MODEL_CARD),
[Ronnie](https://huggingface.co/rhasspy/piper-voices/blob/main/nl/nl_NL/ronnie/medium/MODEL_CARD),
[RDH](https://huggingface.co/rhasspy/piper-voices/blob/main/nl/nl_BE/rdh/medium/MODEL_CARD)
and [Flemishguy](https://huggingface.co/rhasspy/piper-voices/blob/main/nl/nl_BE/flemishguy/medium/MODEL_CARD)
using CC0 datasets. Additional synthetic pronunciation variants use Piper
[LibriTTS-R medium](https://huggingface.co/rhasspy/piper-voices/blob/main/en/en_US/libritts_r/medium/MODEL_CARD),
derived from [LibriTTS-R, Koizumi et al.](https://www.openslr.org/141/)
([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)). The scripts apply
time and amplitude changes, noise, microphone coloration, reflections, feature
masking, training and batch-normalization folding. No synthesis engine, source
corpus or speaker embeddings are needed on the wall.

Use an empty scratch directory and the five medium .onnx and .onnx.json pairs
from [Piper voices](https://huggingface.co/rhasspy/piper-voices/tree/main)
with the filenames in training/synthesize.py. Run that script followed by
training/train.py from the scratch directory. The reference environment is
Python 3.12, piper-tts 1.9.1, onnxruntime 1.32.0, numpy 2.5.5, scipy 1.18.1
and torch 2.15.0+cpu, OPENBLAS_NUM_THREADS=1. These are development tools.
Synthesis is stochastic. Evaluate a new export before installing it.

The model has 25,713 little-endian float32 parameters. The input is 24 log-mel
bands over 64 frames, followed by four temporal convolutions, ReLU, max-pooling
and a binary readout. The earlier threshold is stricter for partial words. No
speaker identity or permission is inferred from this score.

| Installed asset | SHA-256 |
| --- | --- |
| eva-wake-local.wasm | d643954b514f033c0e4425da388b77feec16661e33e153e33a1257c023115696 |
| eva-wake-local.bin | bb69d3c319b9db6a80feee03918fbce0de0f5c25b3478fb00e9314ce9194bcb3 |

## Isolated comparison, 15 December 2026

A separate test used 300 new scripts, each read by two synthetic Dutch voices
(Alex and Nathalie). These voices were excluded from training and used earlier
for development checks. Half had simulated room acoustics, one fifth a brief
sound before speech. Both paths received 16 kHz PCM in a simulated audio graph.
The previous path used the installed Rust keyword detector and Dutch GPU checks.
Both local versions ran the WebAssembly worker through the wall audio code.
Only “Hé Eva” at the start of speech counts as an intended activation. This
first set was used for development comparisons and is no longer blind.

| Measured outcome | Previous server | Initial local | Current local |
| --- | ---: | ---: | ---: |
| Intended starts | 100/100 | 85/100 | 95/100 |
| Immediate follow-up starts | 90/90 | 76/90 | 85/90 |
| Starts outside target | 12/500 | 5/500 | 6/500 |
| Ordinary speech starts | 0/280 | 0/280 | 0/280 |
| Audio requests for wake recognition | 1,014 | 0 | 0 |

All 95 accepted buffers retained the first 400 ms from the aligned question
start, including all 85 continuous requests. The two voices scored 45/50
and 50/50. Five other names and one similar phrase triggered a start.
No quotes of the wake word in a sentence triggered a start (0/20).

A separate check used 200 new scripts with the same two held-out synthetic
voices. The detector was fixed before that check. The initial local version
accepted 65/80, including 57/72 continuous requests. The current version
accepted 67/80 (28/40 and 39/40), including 59/72 continuous requests.
All 67 retained the first 400 ms. Both versions started on 6/320 other
phrases, all other names, with 0/160 ordinary sentences and 0/20 quotations.
The target of 100/100 remains open. On the separate development set the
current model scored 88/96 with 5/192 unintended starts on Piper and
68/96 with 13/192 on eSpeak. No household audio was used for training or
evaluation.

The Chromium test uses Web Audio, one microphone and an isolated receiving
WebRTC peer. It checks the received waveform with 0 and 1,600 ms setup
delay, verifies that no transcript or text prompt was sent, then tests
the restored live microphone. These tests do not measure the physical
microphone, real voices, long-term false starts or actual answer latency.

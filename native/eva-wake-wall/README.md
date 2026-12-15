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
| eva-wake-local.wasm | 8849734c2f94fefadf2bc19f33b1e392f4c842cc635c50ad7a13c98f6b62fb78 |
| eva-wake-local.bin | bb69d3c319b9db6a80feee03918fbce0de0f5c25b3478fb00e9314ce9194bcb3 |

## Isolated comparison, 15 December 2026

A separate test used 300 new scripts, each read by two synthetic Dutch voices
(Alex and Nathalie). These voices were excluded from training and used earlier
for development checks. Half had simulated room acoustics, one fifth a brief
sound before speech. Both paths received 16 kHz PCM in a simulated audio graph.
The previous path used the installed Rust keyword detector and Dutch GPU checks.
The new path ran the WebAssembly worker through the wall audio code. The comparison
is restricted to “Hé Eva”. Other forms of address counted as outside the target.

| Measured outcome | Previous server | Local worker |
| --- | ---: | ---: |
| Intended starts | 100/100 | 85/100 |
| Immediate follow-up starts | 90/90 | 76/90 |
| Starts outside target | 12/500 | 5/500 |
| Ordinary speech starts | 0/280 | 0/280 |
| Audio requests for wake recognition | 1,014 | 0 |

At the handover boundary, all 85 accepted buffers contained the first 400 ms
from the aligned question start, including all 76 continuous requests. The two voices scored
35/50 and 50/50. The 15 missed openings remain a limitation. Five other names
triggered the local classifier. A separate Chromium test checks Web Audio,
worker loading, one microphone and an isolated receiving WebRTC peer. It checks
the actual received waveform at 0 and 1,600 ms setup delay, verifies that no
transcript or text prompt was sent, then tests the restored live microphone. Neither test measures the physical device, real voices, long-term false
starts, or actual answer latency.

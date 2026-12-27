# Android WebRTC echo cancellation

The dashboard asset `eva-webrtc-aec3.wasm` is the unmodified
`dist/webrtc-audio-processing.wasm` from [@ai-ecoverse/wasm-webrtc-audio-processing 2.1.0-2](https://registry.npmjs.org/@ai-ecoverse/wasm-webrtc-audio-processing/-/wasm-webrtc-audio-processing-2.1.0-2.tgz).
The npm tarball integrity is `sha512-c9BmTi6ibp8CRPEnPfDwVbh5zkpW2urSpxzeS8c5jhgJXrO8Tx3hQ9TaGwSbprAjdhJAmQTPXTZzlbo4OLRrWg==`. The asset SHA-256 is
`3f3e9317a226a11053db4ef8899e08b632e04bfb35cba6fe08f32e7a387f95e7`. Verify both before replacing it.
The adjacent license and notices ship with this binary.

Android sends native microphone samples through Web Audio. That track bypasses
browser microphone processing. The dedicated worker runs WebRTC AEC3 at
16 kHz against the mono output of the speaker limiter. Google receives one
audio track and owns interruption detection. There is no local speech detector.

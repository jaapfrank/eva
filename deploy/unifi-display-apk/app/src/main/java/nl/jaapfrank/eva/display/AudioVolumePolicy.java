package nl.jaapfrank.eva.display;

/**
 * Maps Android's media volume ({@code STREAM_MUSIC}, controlled by UniFi Display Settings)
 * onto {@code STREAM_VOICE_CALL} (used by WebRTC in {@code MODE_IN_COMMUNICATION}) so
 * live voice and normal audio stay locked to the same volume level.
 */
final class AudioVolumePolicy {
    private AudioVolumePolicy() {}

    static int targetVoiceCallVolume(int musicVol, int maxMusic, int minCall, int maxCall) {
        if (maxMusic <= 0 || maxCall <= 0) {
            return -1;
        }
        int clampedMin = Math.max(0, Math.min(minCall, maxCall));
        if (musicVol <= 0) {
            return clampedMin;
        }
        if (musicVol >= maxMusic) {
            return maxCall;
        }
        double ratio = (double) musicVol / (double) maxMusic;
        int scaled = (int) Math.ceil(ratio * maxCall);
        return Math.max(clampedMin, Math.min(maxCall, scaled));
    }
}

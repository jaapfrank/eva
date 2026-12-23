package nl.jaapfrank.eva.display;

import android.annotation.SuppressLint;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.MediaRecorder;
import android.media.audiofx.AcousticEchoCanceler;
import android.media.audiofx.AudioEffect;
import android.media.audiofx.NoiseSuppressor;
import android.os.Process;

import java.io.IOException;

/** The foreground Activity owns permission and lifetime. All device I/O runs on one worker. */
final class AndroidMic implements NativeCapture.Input {
    private static final int RATE = 16000;
    private static final int MONO = AudioFormat.CHANNEL_IN_MONO;
    private static final int PCM = AudioFormat.ENCODING_PCM_16BIT;
    private final AudioRecord record;
    private AudioEffect echo;
    private AudioEffect noise;

    private AndroidMic(AudioRecord record) {
        this.record = record;
    }

    @SuppressLint("MissingPermission")
    static AndroidMic open() throws IOException {
        try {
            Process.setThreadPriority(Process.THREAD_PRIORITY_AUDIO);
        } catch (SecurityException ignored) {
            // Some kiosk firmwares reserve audio priority for system services.
        }
        int min = AudioRecord.getMinBufferSize(RATE, MONO, PCM);
        if (min <= 0) throw new IOException("16 kHz microphone unavailable");
        // The hardware FIFO absorbs inference time. Non-blocking 20 ms reads
        // never wait for the full second of storage to fill.
        int bytes = Math.max(min, RATE * Short.BYTES);
        for (int source : new int[]{MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                MediaRecorder.AudioSource.VOICE_RECOGNITION, MediaRecorder.AudioSource.MIC}) {
            AndroidMic mic = null;
            boolean started = false;
            try {
                mic = new AndroidMic(new AudioRecord(source, RATE, MONO, PCM, bytes));
                if (mic.record.getState() != AudioRecord.STATE_INITIALIZED) continue;
                int session = mic.record.getAudioSessionId();
                mic.echo = effect(session, true);
                mic.noise = effect(session, false);
                mic.record.startRecording();
                started = mic.record.getRecordingState() == AudioRecord.RECORDSTATE_RECORDING;
                if (started) return mic;
            } catch (IllegalArgumentException | IllegalStateException unsupportedSource) {
                // Older Android devices may only support their default input.
            } finally {
                if (!started && mic != null) mic.close();
            }
        }
        throw new IOException("Microphone unavailable");
    }

    private static AudioEffect effect(int session, boolean echo) {
        AudioEffect effect = null;
        try {
            if (echo && AcousticEchoCanceler.isAvailable()) effect = AcousticEchoCanceler.create(session);
            if (!echo && NoiseSuppressor.isAvailable()) effect = NoiseSuppressor.create(session);
            if (effect != null) effect.setEnabled(true);
        } catch (RuntimeException ignored) {
            // Vendor audio processing is optional.
        }
        return effect;
    }

    @Override public int read(short[] frame, int offset) {
        return record.read(frame, offset, frame.length - offset, AudioRecord.READ_NON_BLOCKING);
    }

    @Override public void close() {
        try {
            if (record.getRecordingState() == AudioRecord.RECORDSTATE_RECORDING) record.stop();
        } finally {
            try {
                if (echo != null) echo.release();
            } finally {
                try {
                    if (noise != null) noise.release();
                } finally {
                    record.release();
                }
            }
        }
    }
}

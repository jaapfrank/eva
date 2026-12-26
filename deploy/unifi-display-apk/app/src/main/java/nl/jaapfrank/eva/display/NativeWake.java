package nl.jaapfrank.eva.display;

import android.content.Context;

import java.io.IOException;
import java.io.InputStream;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;

/**
 * Android implementation of native/eva-wake-wall/{features,lib}.rs.
 * One instance per capture thread. Inference uses only preallocated workspace,
 * the same little-endian model as the web fallback and no WebView or JNI.
 * A match is a wake signal only, never evidence of speaker identity.
 */
final class NativeWake {
    private static final int FRAMES = 64, BANDS = 24, FFT = 512, HOP = 320, WINDOW = 400;
    private static final int MAX_SAMPLES = (FRAMES - 1) * HOP + WINDOW;
    private static final int PARAMS = (24 * 5 + 1) * 32 + (32 * 5 + 1) * 48
            + 2 * (48 * 3 + 1) * 48 + 48 * 4 + 1;

    private final float[] weights = new float[PARAMS];
    private final float[] features = new float[BANDS * FRAMES];
    private final float[] a = new float[48 * 16], b = new float[32 * 32], sum = new float[FRAMES];
    private final int[] reversed = new int[WINDOW];
    private final double[] window = new double[WINDOW], cos = new double[FFT / 2], sin = new double[FFT / 2];
    private final double[] re = new double[FFT], im = new double[FFT], power = new double[FFT / 2];
    private final int[] first = new int[BANDS];
    private final double[][] filters = new double[BANDS][];

    NativeWake(Context context) throws IOException {
        this(context.getAssets().open("eva-wake-local.bin"));
    }

    NativeWake(InputStream model) throws IOException {
        byte[] raw = new byte[PARAMS * Float.BYTES];
        if (model == null) throw new IOException("Missing wake model");
        try (InputStream in = model) {
            for (int p = 0; p < raw.length;) {
                int n = in.read(raw, p, raw.length - p);
                if (n <= 0) throw new IOException("Incomplete wake model");
                p += n;
            }
            if (in.read() != -1) throw new IOException("Unexpected wake model length");
        }
        ByteBuffer.wrap(raw).order(ByteOrder.LITTLE_ENDIAN).asFloatBuffer().get(weights);
        for (int i = 0; i < WINDOW; i++) {
            reversed[i] = Integer.reverse(i) >>> (32 - Integer.numberOfTrailingZeros(FFT));
            window[i] = (1 - Math.cos(2 * Math.PI * i / (WINDOW - 1))) * (0.5 / 32768);
        }
        for (int i = 0; i < FFT / 2; i++) {
            cos[i] = Math.cos(-2 * Math.PI * i / FFT);
            sin[i] = Math.sin(-2 * Math.PI * i / FFT);
        }
        double[] edges = new double[BANDS + 2];
        double shiftedHz = 780;
        for (int i = 0; i < edges.length; i++) {
            edges[i] = (shiftedHz - 700) * FFT / 16000;
            shiftedHz *= 1.0992066309199215;
        }
        for (int i = 0; i < BANDS; i++) {
            double lo = edges[i], mid = edges[i + 1], hi = edges[i + 2];
            first[i] = (int) lo + 1;
            double[] f = filters[i] = new double[(int) hi + 1 - first[i]];
            for (int j = 0; j < f.length; j++) {
                int k = first[i] + j;
                f[j] = Math.min((k - lo) / (mid - lo), (hi - k) / (hi - mid));
            }
        }
    }

    float score(short[] pcm) {
        if (pcm.length < 3200 || pcm.length > MAX_SAMPLES) return 0;
        spectrum(pcm);
        float full = classify(0, FRAMES);
        if (full >= (pcm.length < 19000 ? 3.25f : 2.75f)) return 1;
        if (pcm.length < 9600 || full < -12) return 0;
        float shifted = classify(2, FRAMES);
        if (shifted >= 4) return 1;
        float rise = Math.max(classify(4, 40), classify(4, FRAMES));
        return 0.7f * rise + 0.3f * Math.max(full, shifted) >= 3 ? 1 : 0;
    }

    private void spectrum(short[] pcm) {
        final float floor = (float) Math.log(1e-10);
        float peak = floor;
        for (int t = 0; t < FRAMES; t++) {
            int p = t * HOP;
            if (p >= pcm.length) {
                for (int i = 0; i < BANDS; i++) features[i * FRAMES + t] = floor;
                continue;
            }
            java.util.Arrays.fill(re, 0);
            java.util.Arrays.fill(im, 0);
            for (int j = 0; j < WINDOW && p + j < pcm.length; j++) {
                re[reversed[j]] = pcm[p + j] * window[j];
            }
            for (int width = 2; width <= FFT; width *= 2) {
                int half = width / 2, step = FFT / width;
                for (int start = 0; start < FFT; start += width) {
                    for (int j = start, k = 0; j < start + half; j++, k += step) {
                        int r = j + half;
                        double x = re[r] * cos[k] - im[r] * sin[k];
                        double y = re[r] * sin[k] + im[r] * cos[k];
                        re[r] = re[j] - x;
                        im[r] = im[j] - y;
                        re[j] += x;
                        im[j] += y;
                    }
                }
            }
            for (int j = 0; j < power.length; j++) power[j] = re[j] * re[j] + im[j] * im[j];
            for (int i = 0; i < BANDS; i++) {
                double energy = 0;
                double[] f = filters[i];
                for (int j = 0; j < f.length; j++) energy += power[first[i] + j] * f[j];
                float value = (float) Math.log(Math.max(energy, 1e-10));
                features[i * FRAMES + t] = value;
                peak = Math.max(peak, value);
            }
        }
        for (int i = 0; i < features.length; i++) {
            features[i] = Math.max(-2, Math.min(1, (features[i] - peak) / 5 + 1));
        }
    }

    // Same padding, ReLU and max-pooling. Only layer one uses a shifted or
    // shortened view. Its missing frames are -2 while convolution padding is 0.
    private int block(int pos, float[] input, float[] out, int channels, int outputs,
                      int size, int frames, int start, int end) {
        int bias = pos + outputs * channels * size;
        for (int d = 0; d < outputs; d++) {
            java.util.Arrays.fill(sum, 0, frames, weights[bias + d]);
            for (int c = 0; c < channels; c++) {
                for (int tap = 0; tap < size; tap++) {
                    int offset = tap - size / 2, left = Math.max(0, -offset);
                    int right = frames - Math.max(offset, 0);
                    int base = c * frames + offset + start;
                    int stop = Math.min(right, end - start - offset);
                    float w = weights[pos++];
                    for (int t = left; t < stop; t++) sum[t] += w * input[base + t];
                    for (int t = stop; t < right; t++) sum[t] += w * -2;
                }
            }
            for (int t = 0; t < frames; t += 2) {
                out[(d * frames + t) / 2] = Math.max(0, Math.max(sum[t], sum[t + 1]));
            }
        }
        return bias + outputs;
    }

    private float classify(int start, int end) {
        int p = block(0, features, b, 24, 32, 5, 64, start, end);
        p = block(p, b, a, 32, 48, 5, 32, 0, 32);
        p = block(p, a, b, 48, 48, 3, 16, 0, 16);
        p = block(p, b, a, 48, 48, 3, 8, 0, 8);
        float result = 0;
        for (int i = 0; i < 192; i++) result += a[i] * weights[p + i];
        return result + weights[p + 192];
    }
}

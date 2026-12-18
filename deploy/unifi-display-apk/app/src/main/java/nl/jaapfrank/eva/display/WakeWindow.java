package nl.jaapfrank.eva.display;

import java.util.Arrays;

/**
 * Local-only adaptive gate. One frame is 20 ms of mono PCM at 16 kHz.
 * The detector gets the same two windows as the wall worker. Only a match
 * releases the original samples, never the extended quiet retry or filtered copy.
 */
final class WakeWindow {
    interface Detector {
        float score(short[] pcm);
    }

    static final int FRAME = 320;
    private static final int LEAD = 4;
    private static final int HISTORY = 14;
    private static final int EARLY = 46;
    private static final int FULL = 65;
    private static final int MODEL_LIMIT = 20560;
    private final Detector detector;
    private final short[] original = new short[(HISTORY + FULL) * FRAME];
    private final short[] filtered = new short[original.length];
    private int lead, duration, active, silent, retryStart;
    private boolean soft, varied, checked;
    private double floor = 0.008, peak, trough;
    private double x1, x2, y1, y2;

    WakeWindow(Detector detector) {
        this.detector = detector;
    }

    short[] accept(short[] frame) {
        // Keep 280 ms privately for a soft initial vowel. A steady noise or
        // unrecognised sentence cannot keep growing either buffer.
        if (duration == 0 && lead == HISTORY) {
            lead--;
            System.arraycopy(filtered, FRAME, filtered, 0, lead * FRAME);
            System.arraycopy(original, FRAME, original, 0, lead * FRAME);
        }
        int offset = (lead + duration) * FRAME;
        if (duration < FULL) System.arraycopy(frame, 0, original, offset, FRAME);
        double rms = filter(frame, offset);
        if (duration == 0) floor = floor * 0.985 + Math.min(rms, 0.06) * 0.015;
        double normal = Math.max(0.015, floor * 2.8);
        double start = Math.min(normal, Math.max(0.0045, floor * 3));
        if (duration == 0) {
            if (rms <= start) {
                lead++;
                return null;
            }
            soft = rms <= normal;
            varied = !soft;
            peak = rms;
            trough = Double.POSITIVE_INFINITY;
            retryStart = quietLead();
            active++;
        } else {
            double threshold = Math.max(soft ? 0.003 : 0.009, floor * 1.65);
            if (soft && !varied) {
                peak = Math.max(peak, rms);
                if (rms < peak * 0.65) trough = Math.min(trough, rms);
                varied = rms > normal || (rms > start && rms > trough * 1.4);
                if (!varied && active >= 24 && silent == 0 && rms > threshold) {
                    floor = Math.max(floor, rms);
                    reset();
                    return null;
                }
            }
            if (rms > threshold) {
                active++;
                silent = 0;
            } else silent++;
        }
        duration++;
        boolean end = silent >= (active < 8 ? 8 : 12) || duration >= 250;
        if (varied && active >= 8 && duration <= FULL
                && ((!checked && duration >= EARLY) || duration == FULL || end)) {
            checked = true;
            int first = Math.max(0, lead - LEAD);
            int last = (lead + duration) * FRAME;
            if (matches(first, last) || (retryStart < first && matches(retryStart, last))) {
                short[] opening = Arrays.copyOfRange(original, first * FRAME, last);
                reset();
                return opening;
            }
        }
        if (end) reset();
        return null;
    }

    private boolean matches(int first, int end) {
        int begin = first * FRAME;
        short[] clip = Arrays.copyOfRange(filtered, begin, Math.min(end, begin + MODEL_LIMIT));
        try {
            return detector.score(clip) >= 0.5f;
        } finally {
            Arrays.fill(clip, (short) 0);
        }
    }

    private int quietLead() {
        int first = lead;
        int voiced = 0, gap = 0;
        double threshold = Math.max(0.0015, floor * 1.5) * 32768;
        for (int i = lead - 1; i >= Math.max(0, lead - 12); i--) {
            long sum = 0;
            for (int j = i * FRAME; j < (i + 1) * FRAME; j++) sum += filtered[j] * filtered[j];
            if (sum > threshold * threshold * FRAME) {
                first = i;
                voiced++;
                gap = 0;
            } else if (++gap > 3) break;
        }
        return voiced >= 3 && first < lead - LEAD ? Math.max(0, first - 2) : lead;
    }

    private double filter(short[] frame, int offset) {
        // 110 Hz high-pass, Q = 1 dB, as on the Web Audio path.
        double energy = 0;
        for (short x : frame) {
            double y = 0.98066206 * (x - 2 * x1 + x2) + 1.96040889 * y1 - 0.96223935 * y2;
            x2 = x1;
            x1 = x;
            y2 = y1;
            y1 = y;
            energy += y * y;
            if (duration < FULL) filtered[offset++] = (short) Math.max(-32768, Math.min(32767, y));
        }
        return Math.sqrt(energy / FRAME) / 32768;
    }

    void reset() {
        Arrays.fill(filtered, (short) 0);
        Arrays.fill(original, (short) 0);
        lead = duration = active = silent = 0;
        checked = false;
    }
}

package nl.jaapfrank.eva.display;

import android.content.Context;

import java.io.IOException;
import java.util.Arrays;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;

/** One foreground recorder shared by local wake and live capture. */
final class NativeCapture {
    interface Listener {
        // Called on the recording thread. Queue deliveries to the current
        // trusted page and recheck its lifetime on the UI thread.
        void ready();
        void wake();
        void audio(short[] pcm);
        void failed();
    }

    interface Input extends AutoCloseable {
        int read(short[] frame, int offset);
        @Override void close();
    }
    interface Opener {
        Input open() throws IOException;
    }
    interface Loader {
        WakeWindow.Detector load() throws IOException;
    }

    // Serialise ownership even if Android recreates the Activity before
    // the previous recorder thread has released the device.
    private static final ExecutorService MIC = Executors.newSingleThreadExecutor(
            task -> new Thread(task, "EvaAudioRecord"));
    private static final long STALL = TimeUnit.MILLISECONDS.toNanos(2500);
    private final Opener opener;
    private final Loader loader;
    private final Listener listener;
    private volatile Session current;

    NativeCapture(Context context, Listener listener) {
        this(AndroidMic::open, () -> new NativeWake(context.getApplicationContext())::score, listener);
    }

    NativeCapture(Opener opener, Loader loader, Listener listener) {
        this.opener = opener;
        this.loader = loader;
        this.listener = listener;
    }

    public void arm() { request(false); }
    public void talk() { request(true); }
    public synchronized void stop() { current = null; }

    private synchronized void request(boolean talking) {
        if (current == null) {
            current = new Session(talking);
            MIC.execute(current);
        } else if (current.mode.talking != talking) {
            current.mode = new Mode(talking, talking ? current.mode : null);
        }
    }

    private static final class Mode {
        final boolean talking;
        final Mode tapFrom;
        Mode(boolean talking) { this(talking, null); }
        Mode(boolean talking, Mode tapFrom) {
            this.talking = talking;
            this.tapFrom = tapFrom;
        }
    }

    private final class Session implements Runnable {
        private volatile Mode mode;
        private final short[] frame = new short[WakeWindow.FRAME];
        private final short[] packet = new short[3 * WakeWindow.FRAME];
        private WakeWindow gate;
        private int used;
        private final short[] history = new short[10 * WakeWindow.FRAME];
        private int historySize;

        Session(boolean talking) { mode = new Mode(talking); }

        @Override public void run() {
            if (current != this) return;
            try (Input input = opener.open()) {
                capture(input);
            } catch (IOException | RuntimeException | LinkageError failure) {
                synchronized (NativeCapture.this) {
                    if (current == this) {
                        current = null;
                        listener.failed();
                    }
                }
            } finally {
                if (gate != null) gate.reset();
                Arrays.fill(frame, (short) 0);
                Arrays.fill(history, (short) 0);
                Arrays.fill(packet, (short) 0);
            }
        }

        private void capture(Input input) throws IOException {
            Mode previous = null;
            int offset = 0;
            boolean ready = false;
            long lastFrame = System.nanoTime();
            while (current == this) {
                Mode requested = mode;
                if (requested != previous) {
                    used = 0;
                    ready = false;
                    Arrays.fill(packet, (short) 0);
                    if (gate != null) gate.reset();
                    if (!requested.talking) {
                        if (gate == null) gate = new WakeWindow(loader.load());
                        if (previous != null) {
                            // Drop any live packet still waiting on the input device.
                            offset = 0;
                            while (current == this && requested == mode && input.read(frame, 0) > 0) {
                                if (System.nanoTime() - lastFrame > STALL) throw new IOException("Microphone stalled");
                            }
                        }
                    } else if (historySize > 0 && requested.tapFrom == previous) {
                        // Only the most recent 200 ms of this exact idle interval
                        // may precede an explicit tap. A wake has its own opening.
                        synchronized (NativeCapture.this) {
                            if (current == this && mode == requested)
                                listener.audio(Arrays.copyOf(history, historySize));
                        }
                    }
                    historySize = 0;
                    Arrays.fill(history, (short) 0);
                    previous = requested;
                }
                if (current != this) return;
                int count = input.read(frame, offset);
                if (count < 0 || System.nanoTime() - lastFrame > STALL) throw new IOException("Microphone stalled");
                if (count == 0) {
                    // Android NON_BLOCKING allows prompt cancellation on pause,
                    // including on devices that stop producing microphone data.
                    try {
                        Thread.sleep(Math.min(12, (frame.length - offset) / 16 + 1));
                    } catch (InterruptedException interrupted) {
                        Thread.currentThread().interrupt();
                        throw new IOException(interrupted);
                    }
                    continue;
                }
                offset += count;
                if (offset < frame.length) continue;
                lastFrame = System.nanoTime();
                offset = 0;
                if (!requested.talking && !ready) {
                    synchronized (NativeCapture.this) {
                        if (current != this || mode != requested) continue;
                        listener.ready();
                        ready = true;
                    }
                }
                if (requested.talking) append(requested);
                else detect(requested);
            }
        }

        private void detect(Mode requested) {
            if (historySize == history.length) {
                historySize -= frame.length;
                System.arraycopy(history, frame.length, history, 0, historySize);
            }
            System.arraycopy(frame, 0, history, historySize, frame.length);
            historySize += frame.length;
            short[] opening = gate.accept(frame);
            if (opening == null) return;
            synchronized (NativeCapture.this) {
                if (current != this || mode != requested) return;
                Mode live = new Mode(true);
                mode = live;
                listener.wake();
                if (current == this && mode == live) listener.audio(opening);
            }
        }

        private void append(Mode requested) {
            System.arraycopy(frame, 0, packet, used, frame.length);
            used += frame.length;
            if (used == packet.length) {
                used = 0;
                synchronized (NativeCapture.this) {
                    if (current == this && mode == requested) listener.audio(packet.clone());
                }
            }
        }
    }
}

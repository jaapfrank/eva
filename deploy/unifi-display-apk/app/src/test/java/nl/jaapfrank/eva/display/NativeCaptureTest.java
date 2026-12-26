package nl.jaapfrank.eva.display;

import static org.junit.Assert.*;

import java.io.InputStream;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.ShortBuffer;
import java.util.Arrays;
import java.util.concurrent.BlockingQueue;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import org.junit.After;
import org.junit.Test;

public class NativeCaptureTest implements NativeCapture.Listener {
    private static final int FRAME = WakeWindow.FRAME;
    private final BlockingQueue<String> events = new LinkedBlockingQueue<>();
    private final BlockingQueue<short[]> packets = new LinkedBlockingQueue<>();
    private final Device device = new Device();
    private NativeCapture mic;

    @Override public void ready() { events.add("ready"); }
    @Override public void wake() { events.add("wake"); }
    @Override public void failed() { events.add("failed"); }
    @Override public void audio(short[] pcm) { events.add("audio"); packets.add(pcm); }
    @After public void cleanup() { if (mic != null) mic.stop(); }

    // Reads are deliberately shorter than a frame. A barrier returns only
    // when the capture worker asks for more input after processing the data.
    private static final class Device implements NativeCapture.Input {
        final CountDownLatch closed = new CountDownLatch(1);
        final BlockingQueue<Runnable> reads = new LinkedBlockingQueue<>();
        short[] samples = new short[0];
        int position;

        @Override public int read(short[] frame, int offset) {
            if (position == samples.length) {
                Runnable action = reads.poll();
                if (action == null) return 0;
                action.run();
                if (position == samples.length) return 0;
            }
            int n = Math.min(93, Math.min(frame.length - offset, samples.length - position));
            System.arraycopy(samples, position, frame, offset, n);
            position += n;
            return n;
        }

        void send(short[] data) throws Exception {
            CountDownLatch consumed = new CountDownLatch(1);
            reads.add(() -> { samples = data; position = 0; });
            reads.add(consumed::countDown);
            assertTrue(consumed.await(4, TimeUnit.SECONDS));
        }

        @Override public void close() { closed.countDown(); }
    }

    private static short[] frames(int count, int value) {
        short[] pcm = new short[count * FRAME];
        Arrays.fill(pcm, (short) value);
        return pcm;
    }

    @Test public void actualModelHandsOffQuestionWithoutGapOrSecondMic() throws Exception {
        AtomicInteger opens = new AtomicInteger();
        mic = new NativeCapture(() -> { opens.incrementAndGet(); return device; },
                () -> new NativeWake(getClass().getResourceAsStream("/eva-wake-local.bin"))::score, this);
        mic.arm();
        mic.arm();
        device.send(frames(100, 0));
        assertEquals("ready", events.poll());
        assertTrue(events.isEmpty());
        short[] speech = new short[130 * FRAME];
        try (InputStream input = getClass().getResourceAsStream("/synthetic-hey-eva.pcm")) {
            ShortBuffer samples = ByteBuffer.wrap(input.readAllBytes()).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer();
            samples.get(speech, 0, samples.remaining());
        }
        device.send(speech);
        assertEquals("wake", events.poll());
        assertEquals("audio", events.poll());
        short[] opening = packets.remove();
        assertTrue(opening.length <= 69 * FRAME);
        assertEquals(0, opening.length % FRAME);
        // Locate the exact unfiltered lead-in and compare every subsequent sample.
        int offset = -1;
        for (int i = 0; i <= speech.length - opening.length; i += FRAME) {
            if (Arrays.equals(opening, 0, opening.length, speech, i, i + opening.length)) offset = i;
        }
        assertTrue(offset >= 0 && offset <= 20 * FRAME);
        int next = offset + opening.length;
        while (!packets.isEmpty()) {
            assertEquals("audio", events.poll());
            short[] packet = packets.remove();
            assertEquals(3 * FRAME, packet.length);
            assertArrayEquals(Arrays.copyOfRange(speech, next, next + packet.length), packet);
            next += packet.length;
        }
        assertTrue(speech.length - next < 3 * FRAME);
        assertTrue(events.isEmpty());
        assertEquals(1, opens.get());
    }

    @Test public void tapOnlyReceivesItsOwnLastTwoHundredMilliseconds() throws Exception {
        mic = new NativeCapture(() -> device, () -> pcm -> 0, this);
        mic.arm();
        device.send(frames(12, 123));
        device.send(frames(10, 42));
        assertEquals("ready", events.poll());
        assertTrue(events.isEmpty());
        mic.talk();
        mic.talk();
        assertArrayEquals(frames(10, 42), packets.poll(2, TimeUnit.SECONDS));
        device.send(frames(4, 321));
        assertArrayEquals(frames(3, 321), packets.remove());
        mic.arm();
        device.send(new short[0]);
        device.send(frames(2, 33));
        mic.talk();
        assertArrayEquals(frames(2, 33), packets.poll(2, TimeUnit.SECONDS));
        device.send(frames(3, 111));
        assertArrayEquals(frames(3, 111), packets.remove());
        assertTrue(packets.isEmpty());
    }

    @Test public void directTapWorksWithoutModelAndStopReleasesAnEmptyDevice() throws Exception {
        mic = new NativeCapture(() -> device, () -> { throw new AssertionError(); }, this);
        mic.talk();
        device.send(frames(3, 678));
        assertArrayEquals(frames(3, 678), packets.remove());
        mic.stop();
        mic.stop();
        assertTrue(device.closed.await(1, TimeUnit.SECONDS));
        assertEquals("audio", events.poll());
        assertTrue(events.isEmpty());
    }

    @Test public void stopWhileOpeningPreventsAnyDeliveryAndReleasesBeforeRestart() throws Exception {
        CountDownLatch started = new CountDownLatch(1), resume = new CountDownLatch(1);
        AtomicInteger opens = new AtomicInteger();
        Device replacement = new Device();
        mic = new NativeCapture(() -> {
            if (opens.incrementAndGet() == 1) {
                started.countDown();
                try { resume.await(2, TimeUnit.SECONDS); }
                catch (InterruptedException interrupted) { throw new AssertionError(interrupted); }
                return device;
            }
            assertEquals(0, device.closed.getCount());
            return replacement;
        }, () -> pcm -> 1, this);
        mic.arm();
        assertTrue(started.await(2, TimeUnit.SECONDS));
        mic.stop();
        mic.talk();
        resume.countDown();
        replacement.send(frames(3, 123));
        assertEquals("audio", events.poll());
        assertTrue(events.isEmpty());
        assertEquals(2, opens.get());
    }

    @Test public void missingFramesFailClosedInsteadOfReportingReady() throws Exception {
        mic = new NativeCapture(() -> device, () -> pcm -> 1, this);
        mic.arm();
        assertEquals("failed", events.poll(5, TimeUnit.SECONDS));
        assertEquals(0, device.closed.getCount());
        assertTrue(packets.isEmpty());
    }
}

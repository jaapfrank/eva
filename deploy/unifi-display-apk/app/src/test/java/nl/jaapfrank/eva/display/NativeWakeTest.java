package nl.jaapfrank.eva.display;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertThrows;

import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.ShortBuffer;
import java.util.Arrays;

import org.junit.Test;

public class NativeWakeTest {
    private static NativeWake detector() throws IOException {
        return new NativeWake(NativeWakeTest.class.getResourceAsStream("/eva-wake-local.bin"));
    }

    @Test
    public void syntheticWindowsAgreeWithRustIncludingFollowingQuestion() throws IOException {
        NativeWake wake = detector();
        short[] pcm;
        try (InputStream input = getClass().getResourceAsStream("/synthetic-hey-eva.pcm")) {
            ShortBuffer samples = ByteBuffer.wrap(input.readAllBytes()).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer();
            pcm = new short[samples.remaining()];
            samples.get(pcm);
        }
        // Rust detect() with 100 ms steps in both offset (0..1000 ms)
        // and length (200..1200 ms). Later windows contain only the question.
        String[] expected = {
            "00000001111", "00000011111", "00001111111", "00011111111", "00011111111",
            "00000000000", "00000000000", "00000000000", "00000000000", "00000000000", "00000000000"
        };
        for (int i = 0; i < expected.length; i++) {
            int start = i * 1600;
            StringBuilder result = new StringBuilder();
            for (int len = 3200; len <= 19200; len += 1600) {
                result.append((int) wake.score(Arrays.copyOfRange(pcm, start, start + len)));
            }
            assertEquals("offset " + start, expected[i], result.toString());
        }
        assertEquals(0f, wake.score(new short[20560]), 0f);
        assertEquals(0f, wake.score(new short[20561]), 0f);
        assertEquals(0f, wake.score(new short[3199]), 0f);
    }

    @Test
    public void rejectMissingTruncatedAndUnexpectedModel() {
        assertThrows(IOException.class, () -> new NativeWake((InputStream) null));
        assertThrows(IOException.class, () -> new NativeWake(new ByteArrayInputStream(new byte[102851])));
        assertThrows(IOException.class, () -> new NativeWake(new ByteArrayInputStream(new byte[102853])));
    }
}

package nl.jaapfrank.eva.display;

import static org.junit.Assert.*;
import org.junit.Test;

public class DisplayVoiceTest {
    @Test public void restrictMicToPairedOrigin() {
        String saved = "https://eva.local:8766/pair?kiosk=1";
        assertTrue(DisplayOrigin.matches(saved, "https://eva.local:8766/wand"));
        assertTrue(DisplayOrigin.matches("https://eva.local", "https://eva.local:443"));
        assertFalse(DisplayOrigin.matches(saved, "http://eva.local:8766"));
        assertFalse(DisplayOrigin.matches(saved, "https://eva.local"));
        assertFalse(DisplayOrigin.matches(saved, "https://eva.local.evil:8766"));
        assertFalse(DisplayOrigin.matches(saved, "https://user@eva.local:8766"));
        assertFalse(DisplayOrigin.matches(saved, null));
    }
    @Test public void neverDropUncertainOrIncompleteSpeech() {
        assertEquals(1, WakeVerdict.classify("hee", "eva", .42, .99, 1.1, false));
        assertEquals(0, WakeVerdict.classify("ik", "eva", .99, .99, 1.1, true));
        assertEquals(0, WakeVerdict.classify("hee", "eva", .42, .45, 1.1, true));
        assertEquals(0, WakeVerdict.classify("even", "wachten", .98, .99, 1.3, false));
        assertEquals(2, WakeVerdict.classify("even", "wachten", .98, .99, 1.3, true));
    }
}

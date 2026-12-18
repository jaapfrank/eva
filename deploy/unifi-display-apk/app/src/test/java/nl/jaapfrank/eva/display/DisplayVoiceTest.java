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
}

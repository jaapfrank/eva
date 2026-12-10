package nl.jaapfrank.eva.display;

import org.junit.Test;
import static org.junit.Assert.assertEquals;

public class AudioVolumePolicyTest {
    @Test public void fullMediaVolumeMapsToFullVoiceCallVolume() {
        assertEquals(5, AudioVolumePolicy.targetVoiceCallVolume(15, 15, 1, 5));
        assertEquals(7, AudioVolumePolicy.targetVoiceCallVolume(15, 15, 1, 7));
        assertEquals(5, AudioVolumePolicy.targetVoiceCallVolume(20, 15, 1, 5));
    }

    @Test public void mutedMediaVolumeMapsToVoiceCallMinimum() {
        assertEquals(1, AudioVolumePolicy.targetVoiceCallVolume(0, 15, 1, 5));
        assertEquals(0, AudioVolumePolicy.targetVoiceCallVolume(0, 15, 0, 5));
        assertEquals(1, AudioVolumePolicy.targetVoiceCallVolume(-1, 15, 1, 5));
    }

    @Test public void intermediateLevelsScaleUpCleanlyWithoutDroppingQuiet() {
        assertEquals(4, AudioVolumePolicy.targetVoiceCallVolume(12, 15, 1, 5)); // 80% -> 4/5
        assertEquals(3, AudioVolumePolicy.targetVoiceCallVolume(8, 15, 1, 5));  // 53% -> 3/5
        assertEquals(1, AudioVolumePolicy.targetVoiceCallVolume(1, 15, 1, 5));  // 7%  -> 1/5
    }

    @Test public void invalidStreamBoundsReturnSkipSentinel() {
        assertEquals(-1, AudioVolumePolicy.targetVoiceCallVolume(10, 0, 1, 5));
        assertEquals(-1, AudioVolumePolicy.targetVoiceCallVolume(10, 15, 1, 0));
    }
}

package nl.jaapfrank.eva.display;

/** Limits native renderer replacement even if a crashing page briefly finishes loading. */
final class RendererRecoveryBudget {
    private static final long QUIET_WINDOW_MS = 120_000L;
    private static final long[] DELAYS_MS = {1_000L, 4_000L};

    private int used;
    private long lastFailure = -1L;

    long nextDelayMs(long now) {
        if (lastFailure >= 0L && now - lastFailure >= QUIET_WINDOW_MS) {
            used = 0;
        }
        lastFailure = now;
        return used == DELAYS_MS.length ? -1L : DELAYS_MS[used++];
    }
}

package nl.jaapfrank.eva.display;

/** A hint only. The server verifies any activation and controls all permissions. */
final class WakeVerdict {
    private WakeVerdict() {}
    static int classify(String first, String second, double firstConfidence,
                        double confidence, double end, boolean completePair) {
        if (end > 2.0 || end < 0.25) return 0;
        if ("eva".equals(second) && confidence >= .78
                && ("hee".equals(first) || "he".equals(first) || "hey".equals(first)
                    || "hoi".equals(first) || "hallo".equals(first))) return 1;
        // Only discard a complete, unambiguous negative. Never drop uncertain sentences.
        if (completePair && firstConfidence >= .95 && confidence >= .95
                && "even".equals(first) && "wachten".equals(second)) return 2;
        return 0;
    }
}

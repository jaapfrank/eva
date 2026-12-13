package nl.jaapfrank.eva.display;

import android.content.Context;

/** Lean installation without a bundled speech model. */
final class DutchWake implements AutoCloseable {
    DutchWake(Context context) {}
    int submit(String clip) { return 0; }
    int poll(int id) { return 0; }
    @Override public void close() {}
}

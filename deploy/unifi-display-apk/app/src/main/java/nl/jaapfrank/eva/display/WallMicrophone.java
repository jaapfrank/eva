package nl.jaapfrank.eva.display;

import android.net.Uri;
import android.os.Handler;
import android.os.Looper;
import android.util.Base64;
import android.webkit.WebMessage;
import android.webkit.WebMessagePort;
import android.webkit.WebView;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.function.BooleanSupplier;

/** Origin-bound capability. No mic commands or samples on the all-frame JavascriptInterface. */
final class WallMicrophone {
    private final Handler ui = new Handler(Looper.getMainLooper());
    private final BooleanSupplier allowed;
    private WebMessagePort port;
    private NativeCapture mic;
    private volatile long generation;
    private int outstanding;
    private boolean talking;

    WallMicrophone(BooleanSupplier allowed) { this.allowed = allowed; }

    void connect(WebView view) {
        if (port != null || view == null || !allowed.getAsBoolean()) return;
        Uri url = Uri.parse(view.getUrl());
        WebMessagePort[] pair = view.createWebMessageChannel();
        port = pair[0];
        port.setWebMessageCallback(new WebMessagePort.WebMessageCallback() {
            @Override public void onMessage(WebMessagePort sender, WebMessage message) {
                if (sender != port) return;
                if (!allowed.getAsBoolean()) { close(); return; }
                String cmd = message.getData();
                if ("ack".equals(cmd)) { if (outstanding > 0) outstanding--; return; }
                if ("stop".equals(cmd)) { release(); return; }
                if (!"arm".equals(cmd) && !"talk".equals(cmd)) return;
                if (talking && "arm".equals(cmd)) release();
                if (mic == null) mic = new NativeCapture(view.getContext(), listener(++generation));
                talking = "talk".equals(cmd);
                if (talking) mic.talk();
                else mic.arm();
            }
        });
        view.postWebMessage(new WebMessage("eva-wall-mic-v1", new WebMessagePort[]{pair[1]}),
                Uri.parse("https://" + url.getEncodedAuthority()));
    }

    private NativeCapture.Listener listener(long epoch) {
        AtomicInteger pending = new AtomicInteger();
        return new NativeCapture.Listener() {
            @Override public void wake() { queue("wake"); }
            @Override public void ready() { queue("ready"); }
            @Override public void failed() { queue("failed"); }
            @Override public void audio(short[] pcm) {
                if (generation != epoch) return;
                if (pending.incrementAndGet() > 40) {
                    if (pending.get() == 41) queue("failed");
                    return;
                }
                ByteBuffer buffer = ByteBuffer.allocate(pcm.length * 2).order(ByteOrder.LITTLE_ENDIAN);
                buffer.asShortBuffer().put(pcm);
                queue(":" + Base64.encodeToString(buffer.array(), Base64.NO_WRAP));
            }
            private void queue(String data) {
                ui.post(() -> {
                    if (generation != epoch || port == null) return;
                    if (!allowed.getAsBoolean()) { close(); return; }
                    if (data.startsWith(":")) {
                        pending.decrementAndGet();
                        if (!talking) return;
                        if (++outstanding > 48) { fail(); return; }
                    }
                    if ("wake".equals(data)) talking = true;
                    if ("failed".equals(data)) { fail(); return; }
                    port.postMessage(new WebMessage(data));
                });
            }
        };
    }

    private void fail() {
        release();
        port.postMessage(new WebMessage("failed"));
    }

    private void release() {
        generation++;
        talking = false;
        outstanding = 0;
        if (mic != null) { mic.stop(); mic = null; }
    }

    void close() {
        release();
        if (port != null) { port.close(); port = null; }
    }
}

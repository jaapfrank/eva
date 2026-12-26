package nl.jaapfrank.eva.display;

import android.app.Instrumentation;
import android.content.Context;
import android.content.Intent;
import android.os.SystemClock;
import android.webkit.WebView;
import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;
import org.junit.Test;
import org.junit.runner.RunWith;

import java.lang.reflect.Field;
import java.util.concurrent.atomic.AtomicReference;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.fail;

@RunWith(AndroidJUnit4.class)
public class LocalWallTest {
    private static final String ORIGIN = "https://10.0.2.2:8766";
    private final Instrumentation instrumentation = InstrumentationRegistry.getInstrumentation();

    @Test
    public void pairedShellUsesLocalAssetsAndStaleShellFallsBackOnce() throws Exception {
        Context context = instrumentation.getTargetContext();
        MainActivity activity = (MainActivity) instrumentation.startActivitySync(
                new Intent(context, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
        try {
            Field field = MainActivity.class.getDeclaredField("webView");
            field.setAccessible(true);
            WebView view = (WebView) field.get(activity);
            waitForTitle(view, "Eva fixture paired");
            for (String script : new String[]{"eva-wall-view.js", "eva-wall-overlay.js"}) {
                instrumentation.runOnMainSync(() -> view.loadUrl(ORIGIN + "/wand?fixture=bundle"));
                waitForTitle(view, "Local wall");
                // Exercise each inline handler inside the WebView, where
                // document.URL can shadow the global URL constructor.
                instrumentation.runOnMainSync(() -> view.evaluateJavascript(
                        "document.querySelector('script[src$=\"" + script + "\"]').dispatchEvent(new Event('error'))", null));
                waitForTitle(view, "Script fallback");
            }
            instrumentation.runOnMainSync(() -> view.loadUrl(ORIGIN + "/wand?fixture=stale"));
            waitForTitle(view, "Web fallback");
            assertEquals(ORIGIN + "/?kiosk=1", context.getSharedPreferences("eva_unifi_display_prefs", Context.MODE_PRIVATE)
                    .getString("stage_https_url", ""));
        } finally {
            instrumentation.runOnMainSync(activity::finish);
        }
    }

    @Test
    public void failedNavigationKeepsRetryUntilThePairedPageReturns() throws Exception {
        Context context = instrumentation.getTargetContext();
        MainActivity activity = (MainActivity) instrumentation.startActivitySync(
                new Intent(context, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
        try {
            Field field = MainActivity.class.getDeclaredField("webView");
            field.setAccessible(true);
            WebView view = (WebView) field.get(activity);
            waitForTitle(view, "Eva fixture paired");
            for (String url : new String[]{"https://10.0.2.2:8767/wand", ORIGIN + "/wand?fixture=unavailable",
                    ORIGIN + "/wand?fixture=missing-script"}) {
                instrumentation.runOnMainSync(() -> view.evaluateJavascript("document.title='Leaving'", null));
                waitForTitle(view, "Leaving");
                instrumentation.runOnMainSync(() -> view.loadUrl(url));
                waitForTitle(view, "Eva fixture paired");
                assertEquals(ORIGIN + "/?kiosk=1", context.getSharedPreferences(
                        "eva_unifi_display_prefs", Context.MODE_PRIVATE).getString("stage_https_url", ""));
            }
        } finally {
            instrumentation.runOnMainSync(activity::finish);
        }
    }

    private void waitForTitle(WebView view, String title) {
        long until = SystemClock.elapsedRealtime() + 20000;
        AtomicReference<String> current = new AtomicReference<>();
        while (SystemClock.elapsedRealtime() < until) {
            instrumentation.runOnMainSync(() -> current.set(view.getTitle()));
            if (title.equals(current.get())) return;
            SystemClock.sleep(100);
        }
        fail("Expected " + title + " but got " + current.get());
    }
}

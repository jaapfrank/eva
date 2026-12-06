package nl.jaapfrank.eva.display;

import android.Manifest;
import android.app.Instrumentation;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.os.Debug;
import android.os.SystemClock;
import android.webkit.CookieManager;
import android.webkit.WebView;
import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;
import org.junit.Test;
import org.junit.runner.RunWith;

import java.lang.reflect.Field;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;

import static org.junit.Assert.*;

@RunWith(AndroidJUnit4.class)
public class WebViewRecoveryTest {
    private static final String ORIGIN = "https://10.0.2.2:8766";
    private static final String DESTINATION = ORIGIN + "/?kiosk=1";
    private final Instrumentation instrumentation = InstrumentationRegistry.getInstrumentation();

    @Test
    public void upgradedAppRecoversInPlaceAndStopsBurst() throws Exception {
        Context context = instrumentation.getTargetContext();
        assertEquals(DESTINATION, context.getSharedPreferences("eva_unifi_display_prefs", Context.MODE_PRIVATE)
                .getString("stage_https_url", ""));
        assertEquals(PackageManager.PERMISSION_GRANTED, context.checkSelfPermission(Manifest.permission.RECORD_AUDIO));

        MainActivity activity = (MainActivity) instrumentation.startActivitySync(
                new Intent(context, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
        WebView first = waitForPairedView(activity, null);
        long initialAppPss = Debug.getPss();

        crashFixtureRenderer(first);
        WebView second = waitForPairedView(activity, first);
        crashFixtureRenderer(second);
        WebView third = waitForPairedView(activity, second);
        crashFixtureRenderer(third);

        long deadline = SystemClock.elapsedRealtime() + 10_000L;
        while (activeView(activity) == third && SystemClock.elapsedRealtime() < deadline) {
            assertFalse(activity.isDestroyed());
            SystemClock.sleep(100L);
        }
        assertNull("the third affected WebView must be removed", activeView(activity));
        deadline = SystemClock.elapsedRealtime() + 6_000L;
        while (SystemClock.elapsedRealtime() < deadline) {
            assertFalse(activity.isDestroyed());
            assertNull("automatic retries must stop after the burst", activeView(activity));
            SystemClock.sleep(200L);
        }
        AtomicReference<String> cookie = new AtomicReference<>();
        instrumentation.runOnMainSync(() -> cookie.set(CookieManager.getInstance().getCookie(ORIGIN)));
        assertNotNull(cookie.get());
        assertTrue(cookie.get().contains("eva_fixture=paired"));
        assertTrue(Debug.getPss() > 0L);
        android.util.Log.i("EvaFixture", "appPssKib before=" + initialAppPss + " after=" + Debug.getPss());
    }

    private void crashFixtureRenderer(WebView view) {
        // Android's documented test URI, never used by the production implementation.
        instrumentation.runOnMainSync(() -> view.loadUrl("chrome://crash"));
    }

    private WebView waitForPairedView(MainActivity activity, WebView previous) throws Exception {
        long deadline = SystemClock.elapsedRealtime() + 30_000L;
        while (SystemClock.elapsedRealtime() < deadline) {
            assertFalse(activity.isDestroyed());
            WebView view = activeView(activity);
            if (view != null && view != previous) {
                CountDownLatch jsDone = new CountDownLatch(1);
                AtomicReference<String> value = new AtomicReference<>();
                instrumentation.runOnMainSync(() -> view.evaluateJavascript("document.title", result -> {
                    value.set(result);
                    jsDone.countDown();
                }));
                if (jsDone.await(1, TimeUnit.SECONDS) && "\"Eva fixture paired\"".equals(value.get())) {
                    return view;
                }
            }
            SystemClock.sleep(250L);
        }
        throw new AssertionError("no loaded, still-paired WebView on the existing Activity");
    }

    private WebView activeView(MainActivity activity) throws Exception {
        Field field = MainActivity.class.getDeclaredField("webView");
        field.setAccessible(true);
        AtomicReference<WebView> view = new AtomicReference<>();
        instrumentation.runOnMainSync(() -> {
            try {
                view.set((WebView) field.get(activity));
            } catch (IllegalAccessException exception) {
                throw new AssertionError(exception);
            }
        });
        return view.get();
    }
}

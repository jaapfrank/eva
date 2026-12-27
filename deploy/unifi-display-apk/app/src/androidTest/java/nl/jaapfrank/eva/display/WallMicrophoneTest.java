package nl.jaapfrank.eva.display;

import android.app.Instrumentation;
import android.content.Context;
import android.content.Intent;
import android.graphics.Bitmap;
import android.os.SystemClock;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;
import org.junit.Test;
import org.junit.runner.RunWith;

import java.io.ByteArrayInputStream;
import java.lang.reflect.Field;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.atomic.AtomicReference;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.fail;

/** Emulator-only. The Android 9 fixture uses -noaudio and a local HTTPS origin. */
@RunWith(AndroidJUnit4.class)
public class WallMicrophoneTest {
    private static final String ORIGIN = "https://10.0.2.2:8766";
    // Each run exceeds the port's unacknowledged packet limit. A missing ACK
    // or an idle capture that streams samples instead of waiting fails here.
    private static final String PAGE = "<title>waiting</title><script>"
            + "window.onmessage=function(e){if(e.data!=='eva-wall-mic-v1')return;"
            + "if(window.top!==window||location.pathname!=='/wand'||!window.EvaDisplayNative.hasWallMicrophone()"
            + "||e.source||!e.ports||e.ports.length!==1){document.title='failed-origin';return;}"
            + "document.title='connected';var p=e.ports[0],turn=0,count=0,live=false;"
            + "p.onmessage=function(ev){var s=ev.data;"
            + "if(s==='ready'){document.title='armed';setTimeout(function(){live=true;p.postMessage('talk')},260);return;}"
            + "if(s.charAt(0)!==':'){document.title='failed-'+s;return;}"
            + "if(!live){document.title='failed-idle';p.close();return;}"
            + "var size=atob(s.slice(1)).length;"
            + "if(!size||size%640){document.title='failed-size';p.close();return;}"
            + "p.postMessage('ack');"
            + "if(++count===55){p.postMessage('stop');count=0;turn++;document.title='stopped-'+turn;"
            + "setTimeout(function(){live=false;if(turn<2)p.postMessage('arm');else document.title='delivered';},220);}"
            + "};p.postMessage('arm');};</script>";

    @Test
    public void nativeRecorderReopensAfterStopAndStreamsOnlyOnDemand() throws Exception {
        Instrumentation instrumentation = InstrumentationRegistry.getInstrumentation();
        Context context = instrumentation.getTargetContext();
        assertEquals(ORIGIN + "/?kiosk=1", context.getSharedPreferences("eva_unifi_display_prefs", Context.MODE_PRIVATE)
                .getString("stage_https_url", ""));
        MainActivity activity = (MainActivity) instrumentation.startActivitySync(
                new Intent(context, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
        try {
            Field field = MainActivity.class.getDeclaredField("webView");
            field.setAccessible(true);
            WebView view = (WebView) field.get(activity);
            // Keep the app's own lifecycle checks. Serve only synthetic HTML to this WebView.
            instrumentation.runOnMainSync(() -> {
                WebViewClient app = view.getWebViewClient();
                view.setWebViewClient(new WebViewClient() {
                    @Override public WebResourceResponse shouldInterceptRequest(
                            WebView web, WebResourceRequest request) {
                        return new WebResourceResponse("text/html", "UTF-8",
                                new ByteArrayInputStream(PAGE.getBytes(StandardCharsets.UTF_8)));
                    }
                    @Override public void onPageStarted(WebView web, String url, Bitmap icon) {
                        app.onPageStarted(web, url, icon);
                    }
                    @Override public void onPageFinished(WebView web, String url) {
                        app.onPageFinished(web, url);
                    }
                });
                view.loadUrl(ORIGIN + "/wand");
            });
            AtomicReference<String> state = new AtomicReference<>();
            long deadline = SystemClock.elapsedRealtime() + 25000;
            do {
                instrumentation.runOnMainSync(() -> state.set(view.getTitle()));
                if ("delivered".equals(state.get())) return;
                if (String.valueOf(state.get()).startsWith("failed")) break;
                SystemClock.sleep(80);
            } while (SystemClock.elapsedRealtime() < deadline);
            fail("Native microphone fixture stalled at " + state.get());
        } finally {
            instrumentation.runOnMainSync(activity::finish);
        }
    }
}

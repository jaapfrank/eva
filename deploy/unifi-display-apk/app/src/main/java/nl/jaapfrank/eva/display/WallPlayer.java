package nl.jaapfrank.eva.display;

import android.app.Activity;
import android.graphics.Color;
import android.net.Uri;
import android.webkit.*;
import android.widget.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.util.Locale;
import java.util.function.Consumer;

/** A separate view. Never install Eva's JS bridge, permissions or LAN trust here. */
final class WallPlayer {
    private final FrameLayout root;
    private LinearLayout panel;
    private WebView player;
    private String current;
    private Consumer<String> notify;
    private String last;
    private long observed;

    WallPlayer(FrameLayout root) { this.root = root; }

    boolean active() { return player != null; }
    boolean matches(String key) { return key != null && key.equals(current); }

    static boolean allowed(String host) {
        if (host == null) return false;
        host = host.toLowerCase(Locale.ROOT);
        for (String domain : new String[]{"youtube.com", "youtube-nocookie.com", "googlevideo.com",
                "ytimg.com", "ggpht.com", "gstatic.com", "doubleclick.net", "google.com",
                "googlesyndication.com", "googleapis.com", "googleadservices.com"}) {
            if (host.equals(domain) || host.endsWith("." + domain)) return true;
        }
        return false;
    }

    void open(Activity activity, String key, String clip, boolean muted, Consumer<String> events) {
        if (active() || !key.matches("ovl_[a-z0-9]{6,24}") || !clip.matches("[A-Za-z0-9_-]{11}")) return;
        String html;
        try (InputStream input = activity.getAssets().open("video.html");
             ByteArrayOutputStream data = new ByteArrayOutputStream()) {
            byte[] buf = new byte[4096];
            for (int n; (n = input.read(buf)) != -1;) data.write(buf, 0, n);
            html = new String(data.toByteArray(), StandardCharsets.UTF_8)
                    .replace("https://nl.jaapfrank.eva.display.voice", "https://" + activity.getPackageName())
                    .replace("__MUTED__", Boolean.toString(muted)).replace("__CLIP__", clip);
        } catch (IOException e) { events.accept("error-0"); return; }

        current = key;
        notify = events;
        last = "";
        panel = new LinearLayout(activity);
        panel.setOrientation(LinearLayout.VERTICAL);
        panel.setBackgroundColor(Color.BLACK);
        panel.setClickable(true);
        Button close = new Button(activity);
        close.setText("Sluiten");
        close.setOnClickListener(v -> close());
        panel.addView(close, new LinearLayout.LayoutParams(-1, -2));
        WebView view = player = new WebView(activity);
        view.setBackgroundColor(Color.BLACK);
        panel.addView(view, new LinearLayout.LayoutParams(-1, 0, 1));
        root.addView(panel, new FrameLayout.LayoutParams(-1, -1));
        WebSettings settings = view.getSettings();
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        settings.setMediaPlaybackRequiresUserGesture(false);
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        CookieManager.getInstance().setAcceptThirdPartyCookies(view, false);
        view.setWebChromeClient(new WebChromeClient() {
            @Override public void onPermissionRequest(PermissionRequest request) { request.deny(); }
        });
        view.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView w, WebResourceRequest request) {
                return request.isForMainFrame() || !safe(request.getUrl());
            }
            private boolean safe(Uri uri) {
                return "https".equals(uri.getScheme()) && allowed(uri.getHost());
            }
            @Override public WebResourceResponse shouldInterceptRequest(WebView w, WebResourceRequest request) {
                if (safe(request.getUrl()) && !request.isForMainFrame()) return null;
                return new WebResourceResponse("text/plain", "UTF-8", new ByteArrayInputStream(new byte[0]));
            }
            @Override public boolean onRenderProcessGone(WebView w, RenderProcessGoneDetail detail) {
                if (player == w) { events.accept("error-0"); close(); }
                return true;
            }
        });
        view.loadDataWithBaseURL("https://" + activity.getPackageName() + "/", html,
                "text/html", "UTF-8", null);
        poll(view);
    }

    private void poll(WebView view) {
        if (view != player) return;
        view.evaluateJavascript("window.evaPlayback && evaPlayback()", raw -> {
            if (view != player) return;
            if (raw != null && raw.matches("\"(playing|paused|ended|blocked|loading|error-[0-9]{1,4})\"")
                    && (!raw.equals(last) || android.os.SystemClock.elapsedRealtime() - observed > 25000)) {
                observed = android.os.SystemClock.elapsedRealtime();
                last = raw;
                String event = raw.substring(1, raw.length() - 1);
                notify.accept(event);
                if ("ended".equals(event)) { close(); return; }
            }
            view.postDelayed(() -> poll(view), 400);
        });
    }

    void close() {
        if (!active()) return;
        WebView view = player;
        player = null;
        current = null;
        panel.removeView(view);
        root.removeView(panel);
        panel = null;
        view.destroy();
        Consumer<String> ended = notify;
        notify = null;
        ended.accept("closed");
    }
}

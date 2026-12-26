package nl.jaapfrank.eva.display;

import android.Manifest;
import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.AlertDialog;
import android.content.Context;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.database.ContentObserver;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.media.AudioManager;
import android.net.http.SslError;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.provider.Settings;
import android.text.InputType;
import android.util.TypedValue;
import android.util.Log;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowManager;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.PermissionRequest;
import android.webkit.RenderProcessGoneDetail;
import android.webkit.SslErrorHandler;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.util.List;

/**
 * Full-screen UniFi Connect Display host for Eva (`UC-Display21` / `UC-Display-SE-21`, Android 9 arm64-v8a).
 *
 * Key capabilities (v2):
 * 1. Automatic household LAN discovery (mDNS + `eva.local` + parallel Ethernet/Wi-Fi `/24` probe
 *    verified via `/internal/v1/appliance/ping`) — zero hardcoded IPs, works in any household.
 * 2. Built-in microphone & stereo speaker unlock for "Hey Eva" & Live Voice WebRTC via automatic
 *    `PermissionRequest.grant()` + `AudioManager.MODE_IN_COMMUNICATION` hardware echo cancellation.
 * 3. Private LAN/Tailscale/`.local` self-signed TLS trust on Eva's HTTPS port (`:8766`) while
 *    keeping strict TLS verification for all public internet hosts.
 * 4. Automatic reconnect & IP-change rediscovery when Eva restarts or changes DHCP address.
 * 5. `window.EvaDisplayNative` JS bridge + 5-tap top-left hotspot so setup is always reachable.
 */
public final class MainActivity extends Activity {

    private static final String APP_VERSION = "2.6.1";
    private static final String PREFS_NAME = "eva_unifi_display_prefs";
    private static final String KEY_STAGE_URL = "stage_https_url";
    private static final int REQ_RECORD_AUDIO = 1001;

    private final Handler mainHandler = new Handler(Looper.getMainLooper());

    private volatile WebView webView;
    private FrameLayout stageRoot;
    private WallPlayer media;
    private volatile boolean destroying;
    private volatile boolean foreground;
    private volatile boolean trustedPage;
    private boolean microphoneGranted;
    private boolean reloadAfterPause;
    private final WallMicrophone wallMic = new WallMicrophone(this::canUseWallMic);

    private boolean canUseWallMic() {
        return !destroying && foreground && !media.active() && trustedPage && webView != null && hasMicrophonePermission()
                && setupOverlay != null && setupOverlay.getVisibility() != View.VISIBLE
                && DisplayOrigin.matches(getSavedStageUrl(), webView.getUrl())
                && "/wand".equals(android.net.Uri.parse(webView.getUrl()).getPath());
    }
    private final RendererRecoveryBudget rendererRecovery = new RendererRecoveryBudget();
    private EvaLanDiscovery discovery;

    // Native Discovery / Setup overlay
    private FrameLayout setupOverlay;
    private TextView setupStatusText;
    private LinearLayout discoveredListContainer;
    private Button closeSetupButton;
    private Button reloadSetupButton;

    // Non-intrusive reconnect banner when Eva restarts or changes IP
    private LinearLayout reconnectOverlay;
    private TextView reconnectStatusText;

    private int cornerTapCount = 0;
    private long lastCornerTapMs = 0L;
    private int consecutiveLoadErrors = 0;
    private boolean autoRediscoveryRunning = false;
    private ContentObserver volumeSyncObserver;

    private final Runnable reconnectRetryRunnable = new Runnable() {
        @Override
        public void run() {
            String target = getSavedStageUrl();
            if (!target.isEmpty() && webView != null) {
                webView.loadUrl(target);
            }
        }
    };

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        getWindow().addFlags(
                WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON
                        | WindowManager.LayoutParams.FLAG_DISMISS_KEYGUARD
                        | WindowManager.LayoutParams.FLAG_SHOW_WHEN_LOCKED
                        | WindowManager.LayoutParams.FLAG_TURN_SCREEN_ON
        );
        enterImmersiveFullscreen();
        enableHardwareEchoCancellation();
        registerVolumeSyncObserver();
        ensureMicrophoneRuntimePermission();

        discovery = new EvaLanDiscovery(this);

        FrameLayout root = new FrameLayout(this);
        stageRoot = root;
        media = new WallPlayer(root);
        root.setBackgroundColor(Color.parseColor("#050914"));
        createStageWebView();

        reconnectOverlay = buildReconnectOverlay();
        reconnectOverlay.setVisibility(View.GONE);
        root.addView(reconnectOverlay, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.WRAP_CONTENT,
                Gravity.BOTTOM
        ));

        setupOverlay = buildSetupOverlay();
        setupOverlay.setVisibility(View.GONE);
        root.addView(setupOverlay, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
        ));

        // Invisible 120x120px 5-tap corner trigger (top-left) to open setup anytime on the wall
        View cornerHotspot = new View(this);
        cornerHotspot.setBackgroundColor(Color.TRANSPARENT);
        cornerHotspot.setOnTouchListener((v, event) -> {
            if (event.getAction() == MotionEvent.ACTION_DOWN) {
                long now = System.currentTimeMillis();
                if (now - lastCornerTapMs > 2200L) {
                    cornerTapCount = 0;
                }
                lastCornerTapMs = now;
                cornerTapCount++;
                if (cornerTapCount >= 5) {
                    cornerTapCount = 0;
                    openDiscoverySetupOverlay(false);
                }
            }
            return false;
        });
        root.addView(cornerHotspot, new FrameLayout.LayoutParams(120, 120, Gravity.TOP | Gravity.START));

        setContentView(root);

        String savedUrl = getSavedStageUrl();
        if (savedUrl.isEmpty()) {
            openDiscoverySetupOverlay(true);
        } else {
            webView.loadUrl(savedUrl);
        }
    }

    private void createStageWebView() {
        WebView view = new WebView(this);
        view.setBackgroundColor(Color.parseColor("#050914"));
        configureWebView(view);
        webView = view;
        stageRoot.addView(view, 0, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
        ));
    }

    private void disposeStageWebView(WebView view) {
        if (view == null) return;
        if (view == webView) {
            wallMic.close();
            trustedPage = false;
            microphoneGranted = false;
            webView = null;
        }
        if (view.getParent() instanceof ViewGroup) {
            ((ViewGroup) view.getParent()).removeView(view);
        }
        // Never navigate, stop loading, or evaluate JS on a terminated renderer.
        view.destroy();
    }

    private void rendererGone(WebView view, boolean crashed) {
        // A callback queued for an already-replaced view must not touch the new one.
        if (view != webView) return;
        trustedPage = false;
        media.close();
        disposeStageWebView(view);
        if (destroying) return;
        Log.w("EvaDisplay", crashed ? "renderer_crash" : "renderer_system_exit");
        mainHandler.removeCallbacks(reconnectRetryRunnable);
        if (autoRediscoveryRunning) discovery.cancel();
        autoRediscoveryRunning = false;
        consecutiveLoadErrors = 0;
        String saved = getSavedStageUrl();
        if (saved.isEmpty() || setupOverlay.getVisibility() == View.VISIBLE) return;
        reconnectOverlay.setVisibility(View.VISIBLE);
        long delay = rendererRecovery.nextDelayMs(SystemClock.elapsedRealtime());
        if (delay < 0L) {
            reconnectStatusText.setText("Het Eva-scherm is herhaaldelijk uitgevallen. Kies Eva-server om opnieuw te verbinden.");
            return;
        }
        reconnectStatusText.setText("Het Eva-scherm is uitgevallen. Opnieuw verbinden…");
        mainHandler.postDelayed(recoverRendererRunnable, delay);
    }

    private final Runnable recoverRendererRunnable = () -> {
        if (!destroying && webView == null && setupOverlay.getVisibility() != View.VISIBLE) {
            String saved = getSavedStageUrl();
            if (!saved.isEmpty()) loadStage(saved);
        }
    };

    private void loadStage(String url) {
        if (destroying) return;
        mainHandler.removeCallbacks(recoverRendererRunnable);
        if (webView == null) createStageWebView();
        webView.loadUrl(url);
    }

    @Override
    protected void onResume() {
        super.onResume();
        foreground = true;
        enableHardwareEchoCancellation();
        if (reloadAfterPause) {
            reloadAfterPause = false;
            String saved = getSavedStageUrl();
            if (!saved.isEmpty() && webView != null) webView.loadUrl(saved);
        } else if (webView != null && DisplayOrigin.matches(getSavedStageUrl(), webView.getUrl())) {
            wallMic.connect(webView);
            webView.evaluateJavascript("window.resumeEvaWallAudio && window.resumeEvaWallAudio()", null);
        }
    }

    @Override
    public void onBackPressed() {
        if (media.active()) media.close();
        else super.onBackPressed();
    }

    @Override
    protected void onPause() {
        boolean nativeWall = canUseWallMic();
        foreground = false;
        media.close();
        wallMic.close();
        if (webView != null && (nativeWall || microphoneGranted)) {
            if (trustedPage && DisplayOrigin.matches(getSavedStageUrl(), webView.getUrl())
                    && "/wand".equals(android.net.Uri.parse(webView.getUrl()).getPath())) {
                webView.evaluateJavascript("window.pauseEvaWallAudio && window.pauseEvaWallAudio()", null);
            } else {
                // Older pages and unfinished navigation do not have a reliable pause hook.
                reloadAfterPause = true;
                webView.loadUrl("about:blank");
            }
        }
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        destroying = true;
        media.close();
        unregisterVolumeSyncObserver();
        mainHandler.removeCallbacksAndMessages(null);
        if (discovery != null) discovery.cancel();
        disposeStageWebView(webView);
        super.onDestroy();
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode == REQ_RECORD_AUDIO
                && grantResults != null
                && grantResults.length > 0
                && grantResults[0] == PackageManager.PERMISSION_GRANTED) {
            enableHardwareEchoCancellation();
            if (webView != null && !getSavedStageUrl().isEmpty() && setupOverlay.getVisibility() != View.VISIBLE) {
                webView.reload();
            }
        }
    }

    private void enableHardwareEchoCancellation() {
        try {
            AudioManager am = (AudioManager) getSystemService(Context.AUDIO_SERVICE);
            if (am != null) {
                if (am.getMode() != AudioManager.MODE_IN_COMMUNICATION) am.setMode(AudioManager.MODE_IN_COMMUNICATION);
                if (!am.isSpeakerphoneOn()) am.setSpeakerphoneOn(true);
                syncVoiceCallVolume(am);
            }
        } catch (Exception ignored) {
        }
    }

    private void syncVoiceCallVolume(AudioManager am) {
        try {
            int maxMusic = am.getStreamMaxVolume(AudioManager.STREAM_MUSIC);
            int musicVol = am.getStreamVolume(AudioManager.STREAM_MUSIC);
            int maxCall = am.getStreamMaxVolume(AudioManager.STREAM_VOICE_CALL);
            int minCall = Build.VERSION.SDK_INT >= Build.VERSION_CODES.P
                    ? am.getStreamMinVolume(AudioManager.STREAM_VOICE_CALL)
                    : 0;
            int targetCall = AudioVolumePolicy.targetVoiceCallVolume(musicVol, maxMusic, minCall, maxCall);
            if (targetCall >= 0 && am.getStreamVolume(AudioManager.STREAM_VOICE_CALL) != targetCall) {
                am.setStreamVolume(AudioManager.STREAM_VOICE_CALL, targetCall, 0);
            }
        } catch (Exception ignored) {
        }
    }

    private void registerVolumeSyncObserver() {
        if (volumeSyncObserver != null) return;
        try {
            volumeSyncObserver = new ContentObserver(mainHandler) {
                @Override
                public void onChange(boolean selfChange) {
                    if (destroying) return;
                    AudioManager am = (AudioManager) getSystemService(Context.AUDIO_SERVICE);
                    if (am != null) {
                        syncVoiceCallVolume(am);
                    }
                }
            };
            getContentResolver().registerContentObserver(
                    Settings.System.CONTENT_URI,
                    true,
                    volumeSyncObserver
            );
        } catch (Exception ignored) {
            volumeSyncObserver = null;
        }
    }

    private void unregisterVolumeSyncObserver() {
        if (volumeSyncObserver == null) return;
        try {
            getContentResolver().unregisterContentObserver(volumeSyncObserver);
        } catch (Exception ignored) {
        }
        volumeSyncObserver = null;
    }

    private void ensureMicrophoneRuntimePermission() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, REQ_RECORD_AUDIO);
            }
        }
    }

    private boolean hasMicrophonePermission() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.M) {
            return true;
        }
        return checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED;
    }

    @SuppressLint("SetJavaScriptEnabled")
    private void configureWebView(WebView wv) {
        CookieManager cm = CookieManager.getInstance();
        cm.setAcceptCookie(true);
        cm.setAcceptThirdPartyCookies(wv, true);

        WebSettings s = wv.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setAllowContentAccess(true);
        s.setLoadWithOverviewMode(true);
        s.setUseWideViewPort(true);
        s.setCacheMode(WebSettings.LOAD_DEFAULT);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE);
        WallAssets wall = WallAssets.load(getAssets());
        s.setUserAgentString(s.getUserAgentString() + " EvaUnifiDisplay/" + APP_VERSION + wall.agentSuffix());

        wv.addJavascriptInterface(new EvaNativeBridge(), "EvaDisplayNative");

        wv.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onPermissionRequest(final PermissionRequest request) {
                runOnUiThread(() -> {
                    try {
                        if (destroying || !foreground || webView != wv || !hasMicrophonePermission()
                                || !DisplayOrigin.matches(getSavedStageUrl(), request.getOrigin().toString())
                                || !DisplayOrigin.matches(getSavedStageUrl(), wv.getUrl())
                                || !java.util.Arrays.asList(request.getResources()).contains(PermissionRequest.RESOURCE_AUDIO_CAPTURE)) {
                            request.deny();
                            return;
                        }
                        enableHardwareEchoCancellation();
                        microphoneGranted = true;
                        request.grant(new String[] { PermissionRequest.RESOURCE_AUDIO_CAPTURE });
                    } catch (Exception ignored) {
                    }
                });
            }
        });

        wv.setWebViewClient(new WebViewClient() {
            // Android can report onPageFinished for its own network error page.
            // Keep the retry armed until a new navigation actually succeeds.
            private boolean failedLoad;

            private void loadFailed(WebView view, WebResourceRequest request) {
                if (destroying || view != webView || failedLoad || request == null) return;
                if (!request.isForMainFrame() && !(
                        "/internal/v1/appliance/static/eva-voice.js".equals(request.getUrl().getPath())
                        && DisplayOrigin.matches(getSavedStageUrl(), request.getUrl().toString()))) return;
                failedLoad = true;
                trustedPage = false;
                wallMic.close();
                handleMainFrameLoadError();
            }

            @Override
            public android.webkit.WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                if (destroying || view != webView || !request.getUrl().toString().contains("/wall-assets/")) return null;
                return wall.intercept(getAssets(), getSavedStageUrl(), request);
            }

            @Override
            public void onReceivedSslError(WebView view, SslErrorHandler handler, SslError error) {
                // Accept Eva's local CA ONLY on private RFC1918 / Tailscale / `.local` hosts
                String url = error != null ? error.getUrl() : "";
                String host = LanHostGuard.extractHostFromUrl(url);
                if (LanHostGuard.isTrustedPrivateHost(host)) {
                    handler.proceed();
                } else {
                    handler.cancel();
                }
            }

            @Override
            public void onPageStarted(WebView view, String url, android.graphics.Bitmap icon) {
                if (view == webView) {
                    failedLoad = false;
                    wallMic.close();
                    trustedPage = false;
                    media.close();
                }
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                super.onPageFinished(view, url);
                if (destroying || view != webView || failedLoad) return;
                trustedPage = DisplayOrigin.matches(getSavedStageUrl(), url);
                wallMic.connect(view);
                CookieManager.getInstance().flush();
                if (url != null && (url.startsWith("https://") || url.startsWith("http://"))) {
                    consecutiveLoadErrors = 0;
                    autoRediscoveryRunning = false;
                    mainHandler.removeCallbacks(reconnectRetryRunnable);
                    reconnectOverlay.setVisibility(View.GONE);
                    // Once paired on /pair?kiosk=1#EVA-DISP-..., persist clean /?kiosk=1 URL without one-time hash
                    if (trustedPage && url.contains("?kiosk=1") && !url.contains("/pair") && !url.contains("#")
                            && !"1".equals(android.net.Uri.parse(url).getQueryParameter("web"))) {
                        saveStageUrl(url);
                    }
                }
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                loadFailed(view, request);
            }

            @Override
            public void onReceivedHttpError(WebView view, WebResourceRequest request,
                                            android.webkit.WebResourceResponse response) {
                int status = response.getStatusCode();
                if (status >= 500 || (status == 404 && !request.isForMainFrame())) loadFailed(view, request);
            }

            @Override
            public boolean onRenderProcessGone(WebView view, RenderProcessGoneDetail detail) {
                rendererGone(view, detail.didCrash());
                return true;
            }
        });
    }

    private void handleMainFrameLoadError() {
        if (setupOverlay.getVisibility() == View.VISIBLE) {
            return;
        }
        consecutiveLoadErrors++;
        reconnectOverlay.setVisibility(View.VISIBLE);
        mainHandler.removeCallbacks(reconnectRetryRunnable);

        if (consecutiveLoadErrors < 3) {
            long delayMs = consecutiveLoadErrors == 1 ? 5000L : 8000L;
            reconnectStatusText.setText("Verbinding met Eva even kwijt — opnieuw proberen (" + consecutiveLoadErrors + "/2)…");
            mainHandler.postDelayed(reconnectRetryRunnable, delayMs);
            return;
        }

        if (!autoRediscoveryRunning) {
            autoRediscoveryRunning = true;
            reconnectStatusText.setText("Eva lijkt verplaatst of herstart — automatisch zoeken op het thuisnetwerk…");
            String previousHost = LanHostGuard.extractHostFromUrl(getSavedStageUrl());
            discovery.startScan(previousHost, new EvaLanDiscovery.Listener() {
                @Override
                public void onServerFound(DiscoveredEvaServer server) {
                    if (!autoRediscoveryRunning) {
                        return;
                    }
                    autoRediscoveryRunning = false;
                    discovery.cancel();
                    String updatedUrl = LanHostGuard.replaceHostPreservingPath(
                            getSavedStageUrl(),
                            server.getHost(),
                            server.getHttpsPort()
                    );
                    saveStageUrl(updatedUrl);
                    reconnectStatusText.setText("Eva gevonden op " + server.getHost() + " — verbinden…");
                    webView.loadUrl(updatedUrl);
                }

                @Override
                public void onScanFinished(List<DiscoveredEvaServer> servers) {
                    if (!autoRediscoveryRunning) {
                        return;
                    }
                    autoRediscoveryRunning = false;
                    reconnectStatusText.setText("Eva nog niet bereikbaar. Automatische herpoging over 15 seconden…");
                    mainHandler.postDelayed(reconnectRetryRunnable, 15000L);
                }
            });
        }
    }

    private FrameLayout buildSetupOverlay() {
        FrameLayout overlay = new FrameLayout(this);
        overlay.setBackgroundColor(Color.parseColor("#F2050914"));
        overlay.setClickable(true);

        ScrollView scroll = new ScrollView(this);
        FrameLayout.LayoutParams scrollLp = new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
        );
        overlay.addView(scroll, scrollLp);

        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setPadding(dp(36), dp(32), dp(36), dp(32));
        card.setBackground(roundedRect("#0F172A", "#1E293B", dp(20)));
        FrameLayout.LayoutParams cardLp = new FrameLayout.LayoutParams(
                dp(680),
                FrameLayout.LayoutParams.WRAP_CONTENT,
                Gravity.CENTER_HORIZONTAL
        );
        cardLp.topMargin = dp(36);
        cardLp.bottomMargin = dp(36);
        scroll.addView(card, cardLp);

        TextView title = new TextView(this);
        title.setText("Eva Hoofdscherm · Koppelen");
        title.setTextColor(Color.parseColor("#F8FAFC"));
        title.setTextSize(TypedValue.COMPLEX_UNIT_SP, 26);
        title.setTypeface(Typeface.DEFAULT_BOLD);
        card.addView(title);

        TextView subtitle = new TextView(this);
        subtitle.setText("Kies jouw Eva-server hieronder of vul handmatig een IP-adres / koppel-URL in. (Tik later 5× linksboven om dit venster opnieuw te openen.)");
        subtitle.setTextColor(Color.parseColor("#94A3B8"));
        subtitle.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        subtitle.setPadding(0, dp(8), 0, dp(20));
        card.addView(subtitle);

        setupStatusText = new TextView(this);
        setupStatusText.setText("Zoeken naar Eva op het thuisnetwerk…");
        setupStatusText.setTextColor(Color.parseColor("#38BDF8"));
        setupStatusText.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        setupStatusText.setPadding(0, 0, 0, dp(14));
        card.addView(setupStatusText);

        discoveredListContainer = new LinearLayout(this);
        discoveredListContainer.setOrientation(LinearLayout.VERTICAL);
        card.addView(discoveredListContainer, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
        ));

        LinearLayout actionsRow = new LinearLayout(this);
        actionsRow.setOrientation(LinearLayout.HORIZONTAL);
        actionsRow.setPadding(0, dp(18), 0, 0);
        card.addView(actionsRow);

        Button rescanBtn = createActionButton("Opnieuw zoeken", "#1D4ED8", "#EFF6FF");
        rescanBtn.setOnClickListener(v -> runInteractiveDiscovery());
        actionsRow.addView(rescanBtn, actionBtnParams());

        Button manualBtn = createActionButton("Handmatig adres / URL", "#1E293B", "#E2E8F0");
        manualBtn.setOnClickListener(v -> showManualUrlDialog());
        actionsRow.addView(manualBtn, actionBtnParams());

        reloadSetupButton = createActionButton("Herlaad nu", "#1E293B", "#E2E8F0");
        reloadSetupButton.setOnClickListener(v -> {
            hideSetupOverlay();
            String saved = getSavedStageUrl();
            if (!saved.isEmpty()) loadStage(saved);
        });
        actionsRow.addView(reloadSetupButton, actionBtnParams());

        closeSetupButton = createActionButton("Terug naar Eva", "#0F766E", "#F0FDFA");
        closeSetupButton.setOnClickListener(v -> {
            hideSetupOverlay();
            String saved = getSavedStageUrl();
            if (webView == null && !saved.isEmpty()) loadStage(saved);
        });
        actionsRow.addView(closeSetupButton, actionBtnParams());

        TextView footer = new TextView(this);
        footer.setText("Eva UniFi Display APK v" + APP_VERSION + " · Microfoon & hardware AEC actief · 0 GMS");
        footer.setTextColor(Color.parseColor("#64748B"));
        footer.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        footer.setPadding(0, dp(18), 0, 0);
        card.addView(footer);

        return overlay;
    }

    private LinearLayout buildReconnectOverlay() {
        LinearLayout bar = new LinearLayout(this);
        bar.setOrientation(LinearLayout.HORIZONTAL);
        bar.setGravity(Gravity.CENTER_VERTICAL);
        bar.setPadding(dp(20), dp(14), dp(20), dp(14));
        bar.setBackgroundColor(Color.parseColor("#E60F172A"));

        reconnectStatusText = new TextView(this);
        reconnectStatusText.setTextColor(Color.parseColor("#E2E8F0"));
        reconnectStatusText.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        LinearLayout.LayoutParams textLp = new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f);
        bar.addView(reconnectStatusText, textLp);

        Button settingsBtn = createActionButton("Kies Eva-server", "#1D4ED8", "#EFF6FF");
        settingsBtn.setOnClickListener(v -> openDiscoverySetupOverlay(false));
        bar.addView(settingsBtn);

        return bar;
    }

    private void openDiscoverySetupOverlay(boolean firstRun) {
        mainHandler.removeCallbacks(reconnectRetryRunnable);
        mainHandler.removeCallbacks(recoverRendererRunnable);
        autoRediscoveryRunning = false;
        reconnectOverlay.setVisibility(View.GONE);

        boolean hasSaved = !getSavedStageUrl().isEmpty() && !firstRun;
        closeSetupButton.setVisibility(hasSaved ? View.VISIBLE : View.GONE);
        reloadSetupButton.setVisibility(hasSaved ? View.VISIBLE : View.GONE);

        if (canUseWallMic()) webView.evaluateJavascript("window.pauseEvaWallAudio?.()", null);
        wallMic.close();
        setupOverlay.setVisibility(View.VISIBLE);
        runInteractiveDiscovery();
    }

    private void hideSetupOverlay() {
        if (discovery != null) {
            discovery.cancel();
        }
        setupOverlay.setVisibility(View.GONE);
        if (canUseWallMic()) {
            wallMic.connect(webView);
            webView.evaluateJavascript("window.resumeEvaWallAudio?.()", null);
        }
        enterImmersiveFullscreen();
    }

    private void runInteractiveDiscovery() {
        discoveredListContainer.removeAllViews();
        setupStatusText.setText("Zoeken naar Eva op je thuisnetwerk (mDNS + LAN)…");
        setupStatusText.setTextColor(Color.parseColor("#38BDF8"));

        String hintHost = LanHostGuard.extractHostFromUrl(getSavedStageUrl());
        discovery.startScan(hintHost, new EvaLanDiscovery.Listener() {
            @Override
            public void onServerFound(DiscoveredEvaServer server) {
                if (destroying || setupOverlay.getVisibility() != View.VISIBLE) {
                    return;
                }
                addDiscoveredServerCard(server);
                setupStatusText.setText("Eva gevonden! Tik op jouw Eva-server om direct te verbinden:");
                setupStatusText.setTextColor(Color.parseColor("#4ADE80"));
            }

            @Override
            public void onScanFinished(List<DiscoveredEvaServer> servers) {
                if (destroying || setupOverlay.getVisibility() != View.VISIBLE) {
                    return;
                }
                if (servers == null || servers.isEmpty()) {
                    setupStatusText.setText("Geen Eva automatisch gevonden in dit subnet. Controleer of Eva draait of kies 'Handmatig adres / URL'.");
                    setupStatusText.setTextColor(Color.parseColor("#FBBF24"));
                } else {
                    setupStatusText.setText(servers.size() == 1
                            ? "1 Eva-server gevonden — tik erop om te koppelen:"
                            : servers.size() + " Eva-servers gevonden — tik erop om te koppelen:");
                    setupStatusText.setTextColor(Color.parseColor("#4ADE80"));
                }
            }
        });
    }

    private void addDiscoveredServerCard(DiscoveredEvaServer server) {
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.VERTICAL);
        row.setPadding(dp(20), dp(16), dp(20), dp(16));
        row.setBackground(roundedRect("#1E293B", "#38BDF8", dp(14)));
        row.setClickable(true);

        TextView name = new TextView(this);
        name.setText(server.getInstallationName());
        name.setTextColor(Color.parseColor("#F8FAFC"));
        name.setTextSize(TypedValue.COMPLEX_UNIT_SP, 19);
        name.setTypeface(Typeface.DEFAULT_BOLD);
        row.addView(name);

        TextView meta = new TextView(this);
        meta.setText(server.getSubtitle() + "  ·  Tik om te verbinden");
        meta.setTextColor(Color.parseColor("#94A3B8"));
        meta.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        meta.setPadding(0, dp(4), 0, 0);
        row.addView(meta);

        row.setOnClickListener(v -> {
            String targetUrl = server.getPairUrl();
            saveStageUrl(targetUrl);
            hideSetupOverlay();
            loadStage(targetUrl);
        });

        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
        );
        lp.bottomMargin = dp(12);
        discoveredListContainer.addView(row, lp);
    }

    private void showManualUrlDialog() {
        final EditText input = new EditText(this);
        input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        String current = getSavedStageUrl();
        input.setHint("Bijv. 192.168.1.50 of eva.local of https://<ip>:8766/pair?kiosk=1#EVA-DISP-...");
        if (!current.isEmpty()) {
            input.setText(current);
            input.setSelection(input.getText().length());
        }

        new AlertDialog.Builder(this)
                .setTitle("Handmatig Eva-adres of koppel-URL")
                .setMessage("Vul het IP-adres van Eva (bijv. 192.168.1.50), eva.local of de volledige Hoofdscherm koppel-URL in:")
                .setView(input)
                .setCancelable(true)
                .setPositiveButton("Verbind met Eva", (dialog, which) -> {
                    String normalized = LanHostGuard.normalizeEvaUrl(input.getText().toString());
                    if (!normalized.isEmpty()) {
                        saveStageUrl(normalized);
                        hideSetupOverlay();
                        loadStage(normalized);
                    }
                    enterImmersiveFullscreen();
                })
                .setNegativeButton("Annuleren", (dialog, which) -> enterImmersiveFullscreen())
                .show();
    }

    private Button createActionButton(String label, String bgHex, String fgHex) {
        Button btn = new Button(this);
        btn.setText(label);
        btn.setAllCaps(false);
        btn.setTextColor(Color.parseColor(fgHex));
        btn.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        btn.setPadding(dp(18), dp(12), dp(18), dp(12));
        btn.setBackground(roundedRect(bgHex, bgHex, dp(10)));
        return btn;
    }

    private LinearLayout.LayoutParams actionBtnParams() {
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
        );
        lp.rightMargin = dp(10);
        return lp;
    }

    private GradientDrawable roundedRect(String fillHex, String strokeHex, int radiusPx) {
        GradientDrawable d = new GradientDrawable();
        d.setColor(Color.parseColor(fillHex));
        d.setStroke(dp(1), Color.parseColor(strokeHex));
        d.setCornerRadius(radiusPx);
        return d;
    }

    private int dp(int value) {
        return Math.round(TypedValue.applyDimension(
                TypedValue.COMPLEX_UNIT_DIP,
                value,
                getResources().getDisplayMetrics()
        ));
    }

    private String getSavedStageUrl() {
        SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        return prefs.getString(KEY_STAGE_URL, "").trim();
    }

    private void saveStageUrl(String url) {
        SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        prefs.edit().putString(KEY_STAGE_URL, url.trim()).apply();
    }

    private void enterImmersiveFullscreen() {
        View decor = getWindow().getDecorView();
        decor.setSystemUiVisibility(
                View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                        | View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                        | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                        | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                        | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                        | View.SYSTEM_UI_FLAG_FULLSCREEN
        );
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) {
            enterImmersiveFullscreen();
            enableHardwareEchoCancellation();
        }
    }

    /**
     * Native JavaScript bridge exposed as `window.EvaDisplayNative` for Eva's web UI
     * and the upcoming Skylight/Burrow Wall Dashboard.
     */
    private final class EvaNativeBridge {
        @JavascriptInterface
        public void openMedia(String key, String clip, boolean muted) {
            runOnUiThread(() -> {
                if (destroying || !foreground || !trustedPage || webView == null || media.active()
                        || key == null || !key.matches("ovl_[a-z0-9]{6,24}")
                        || clip == null || !clip.matches("[A-Za-z0-9_-]{11}")
                        || setupOverlay.getVisibility() == View.VISIBLE
                        || !DisplayOrigin.matches(getSavedStageUrl(), webView.getUrl())
                        || !"/wand".equals(android.net.Uri.parse(webView.getUrl()).getPath())) return;
                WebView owner = webView;
                // Disconnect only the physical capture. The current tool call still needs its receipt.
                wallMic.close();
                media.open(MainActivity.this, key, clip, muted, state -> {
                    if (destroying || !trustedPage || webView != owner) return;
                    owner.evaluateJavascript("window.__evaWallOverlay && window.__evaWallOverlay.mediaState('"
                            + key + "','" + state + "')", null);
                    if (!media.active() && canUseWallMic()) {
                        wallMic.connect(owner);
                        owner.evaluateJavascript("window.resumeEvaWallAudio && window.resumeEvaWallAudio()", null);
                    }
                });
            });
        }

        @JavascriptInterface
        public void closeMedia(String key) {
            runOnUiThread(() -> { if (media.matches(key)) media.close(); });
        }

        @JavascriptInterface
        public String getAppVersion() {
            return APP_VERSION;
        }

        @JavascriptInterface
        public boolean hasWallMicrophone() { return true; }

        @JavascriptInterface
        public boolean hasMicPermission() {
            return hasMicrophonePermission();
        }

        @JavascriptInterface
        public String getCurrentHost() {
            return LanHostGuard.extractHostFromUrl(getSavedStageUrl());
        }

        @JavascriptInterface
        public void openSetup() {
            runOnUiThread(() -> openDiscoverySetupOverlay(false));
        }

        @JavascriptInterface
        public void reloadStage() {
            runOnUiThread(() -> {
                if (webView != null) {
                    webView.reload();
                }
            });
        }
    }
}

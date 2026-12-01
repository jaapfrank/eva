package nl.jaapfrank.eva.display;

import android.content.Context;
import android.net.nsd.NsdManager;
import android.net.nsd.NsdServiceInfo;
import android.os.Handler;
import android.os.Looper;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.NetworkInterface;
import java.net.Socket;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.security.cert.X509Certificate;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Enumeration;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Queue;
import java.util.Set;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;

import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLSocketFactory;
import javax.net.ssl.TrustManager;
import javax.net.ssl.X509TrustManager;

/**
 * Multi-strategy household LAN discovery for Eva appliances:
 * 1. Direct mDNS hostname probe (`eva.local:8766` and `:8765` fallback)
 * 2. Android NsdManager mDNS browsing (`_eva._tcp.`, `_https._tcp.`, `_http._tcp.`)
 * 3. Fast parallel /24 subnet scan across ALL active Ethernet (PoE++) and Wi-Fi IPv4 interfaces
 *
 * Strictly trusts self-signed TLS ONLY for private RFC1918 / `.local` / Tailscale hosts
 * and verifies Eva's `EvaAppliancePing/v1` beacon (`/internal/v1/appliance/ping`).
 */
public final class EvaLanDiscovery {

    public interface Listener {
        void onServerFound(DiscoveredEvaServer server);
        void onScanFinished(List<DiscoveredEvaServer> servers);
    }

    private static final String[] MDNS_SERVICE_TYPES = new String[]{
            "_eva._tcp.",
            "_https._tcp.",
            "_http._tcp."
    };
    private static final int TCP_CONNECT_TIMEOUT_MS = 320;
    private static final int HTTP_CONNECT_TIMEOUT_MS = 900;
    private static final int HTTP_READ_TIMEOUT_MS = 1200;
    private static final int MDNS_BROWSE_WINDOW_MS = 3200;
    private static final int SCAN_THREADS = 32;

    private final Context appContext;
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private final AtomicBoolean cancelled = new AtomicBoolean(false);
    private final Map<String, DiscoveredEvaServer> foundByKey = new LinkedHashMap<>();
    private final List<NsdManager.DiscoveryListener> activeNsdListeners = new ArrayList<>();
    private final Queue<NsdServiceInfo> resolveQueue = new ArrayDeque<>();
    private boolean resolvingNsd = false;

    private ExecutorService coordinatorExecutor;
    private ExecutorService probeExecutor;
    private NsdManager nsdManager;
    private volatile SSLSocketFactory privateLanSslFactory;

    public EvaLanDiscovery(Context context) {
        this.appContext = context.getApplicationContext();
    }

    public void startScan(String preferredHostHint, Listener listener) {
        cancel();
        cancelled.set(false);
        synchronized (foundByKey) {
            foundByKey.clear();
        }

        coordinatorExecutor = Executors.newSingleThreadExecutor();
        probeExecutor = Executors.newFixedThreadPool(SCAN_THREADS);

        coordinatorExecutor.execute(() -> {
            try {
                // 1. Start NsdManager mDNS discovery in background (serialized resolves for Android 9)
                startMdnsDiscovery(listener);

                // 2. Fast-path priority hosts (previous host hint + eva.local)
                Set<String> priorityHosts = new LinkedHashSet<>();
                if (preferredHostHint != null && !preferredHostHint.trim().isEmpty()) {
                    String cleanHint = preferredHostHint.trim();
                    if (LanHostGuard.isTrustedPrivateHost(cleanHint)) {
                        priorityHosts.add(cleanHint);
                    }
                }
                priorityHosts.add("eva.local");

                for (String host : priorityHosts) {
                    if (cancelled.get()) {
                        return;
                    }
                    probeCandidateHost(host, LanHostGuard.DEFAULT_EVA_HTTPS_PORT, "priority", listener);
                }

                // 3. Parallel /24 scan across all active Ethernet (PoE++) and Wi-Fi IPv4 interfaces
                List<String> localIps = getActivePrivateIpv4Addresses();
                Set<String> subnetCandidates = new LinkedHashSet<>();
                for (String localIp : localIps) {
                    subnetCandidates.addAll(LanHostGuard.buildLocalSubnetCandidates(localIp));
                }
                subnetCandidates.removeAll(priorityHosts);

                if (!subnetCandidates.isEmpty() && !cancelled.get()) {
                    CountDownLatch latch = new CountDownLatch(subnetCandidates.size());
                    for (String candidateIp : subnetCandidates) {
                        if (cancelled.get()) {
                            latch.countDown();
                            continue;
                        }
                        try {
                            probeExecutor.execute(() -> {
                                try {
                                    if (!cancelled.get()) {
                                        fastPortAndPingProbe(candidateIp, listener);
                                    }
                                } finally {
                                    latch.countDown();
                                }
                            });
                        } catch (Exception ignored) {
                            latch.countDown();
                        }
                    }
                    latch.await(10, TimeUnit.SECONDS);
                }

                // Give mDNS a short grace window if nothing was found yet
                boolean empty;
                synchronized (foundByKey) {
                    empty = foundByKey.isEmpty();
                }
                if (empty && !cancelled.get()) {
                    try {
                        Thread.sleep(Math.min(MDNS_BROWSE_WINDOW_MS, 1500));
                    } catch (InterruptedException ignored) {
                        Thread.currentThread().interrupt();
                    }
                }
            } catch (InterruptedException ignored) {
                Thread.currentThread().interrupt();
            } finally {
                stopMdnsDiscovery();
                if (!cancelled.get() && listener != null) {
                    List<DiscoveredEvaServer> snapshot;
                    synchronized (foundByKey) {
                        snapshot = new ArrayList<>(foundByKey.values());
                    }
                    mainHandler.post(() -> listener.onScanFinished(snapshot));
                }
            }
        });
    }

    public void cancel() {
        cancelled.set(true);
        stopMdnsDiscovery();
        if (probeExecutor != null) {
            probeExecutor.shutdownNow();
            probeExecutor = null;
        }
        if (coordinatorExecutor != null) {
            coordinatorExecutor.shutdownNow();
            coordinatorExecutor = null;
        }
    }

    private void startMdnsDiscovery(Listener listener) {
        try {
            nsdManager = (NsdManager) appContext.getSystemService(Context.NSD_SERVICE);
            if (nsdManager == null) {
                return;
            }
            for (String serviceType : MDNS_SERVICE_TYPES) {
                NsdManager.DiscoveryListener dl = new NsdManager.DiscoveryListener() {
                    @Override
                    public void onDiscoveryStarted(String regType) {
                    }

                    @Override
                    public void onServiceFound(NsdServiceInfo service) {
                        if (cancelled.get() || service == null) {
                            return;
                        }
                        String name = service.getServiceName() == null
                                ? ""
                                : service.getServiceName().toLowerCase(Locale.US);
                        String type = service.getServiceType() == null
                                ? ""
                                : service.getServiceType().toLowerCase(Locale.US);
                        if (type.contains("_eva.") || name.contains("eva")) {
                            enqueueNsdResolve(service, listener);
                        }
                    }

                    @Override
                    public void onServiceLost(NsdServiceInfo service) {
                    }

                    @Override
                    public void onDiscoveryStopped(String serviceType) {
                    }

                    @Override
                    public void onStartDiscoveryFailed(String serviceType, int errorCode) {
                    }

                    @Override
                    public void onStopDiscoveryFailed(String serviceType, int errorCode) {
                    }
                };
                synchronized (activeNsdListeners) {
                    activeNsdListeners.add(dl);
                }
                nsdManager.discoverServices(serviceType, NsdManager.PROTOCOL_DNS_SD, dl);
            }
        } catch (Exception ignored) {
        }
    }

    private void enqueueNsdResolve(NsdServiceInfo service, Listener listener) {
        synchronized (resolveQueue) {
            resolveQueue.add(service);
            if (!resolvingNsd) {
                resolvingNsd = true;
                resolveNextNsdLocked(listener);
            }
        }
    }

    private void resolveNextNsdLocked(Listener listener) {
        if (cancelled.get() || nsdManager == null) {
            resolveQueue.clear();
            resolvingNsd = false;
            return;
        }
        NsdServiceInfo next = resolveQueue.poll();
        if (next == null) {
            resolvingNsd = false;
            return;
        }
        try {
            nsdManager.resolveService(next, new NsdManager.ResolveListener() {
                @Override
                public void onResolveFailed(NsdServiceInfo serviceInfo, int errorCode) {
                    synchronized (resolveQueue) {
                        resolveNextNsdLocked(listener);
                    }
                }

                @Override
                public void onServiceResolved(NsdServiceInfo serviceInfo) {
                    InetAddress addr = serviceInfo != null ? serviceInfo.getHost() : null;
                    int port = serviceInfo != null ? serviceInfo.getPort() : LanHostGuard.DEFAULT_EVA_HTTPS_PORT;
                    if (addr != null && addr.getHostAddress() != null && !cancelled.get()) {
                        String ip = addr.getHostAddress();
                        int targetPort = (port == LanHostGuard.DEFAULT_EVA_HTTP_PORT || port <= 0)
                                ? LanHostGuard.DEFAULT_EVA_HTTPS_PORT
                                : port;
                        ExecutorService exec = probeExecutor;
                        if (exec != null && !exec.isShutdown()) {
                            exec.execute(() -> probeCandidateHost(ip, targetPort, "mdns", listener));
                        }
                    }
                    synchronized (resolveQueue) {
                        resolveNextNsdLocked(listener);
                    }
                }
            });
        } catch (Exception ignored) {
            resolvingNsd = false;
        }
    }

    private void stopMdnsDiscovery() {
        NsdManager mgr = nsdManager;
        if (mgr == null) {
            return;
        }
        List<NsdManager.DiscoveryListener> copy;
        synchronized (activeNsdListeners) {
            copy = new ArrayList<>(activeNsdListeners);
            activeNsdListeners.clear();
        }
        for (NsdManager.DiscoveryListener dl : copy) {
            try {
                mgr.stopServiceDiscovery(dl);
            } catch (Exception ignored) {
            }
        }
        synchronized (resolveQueue) {
            resolveQueue.clear();
            resolvingNsd = false;
        }
    }

    private void fastPortAndPingProbe(String host, Listener listener) {
        if (isTcpPortOpen(host, LanHostGuard.DEFAULT_EVA_HTTPS_PORT, TCP_CONNECT_TIMEOUT_MS)) {
            probeCandidateHost(host, LanHostGuard.DEFAULT_EVA_HTTPS_PORT, "lan-scan", listener);
        }
    }

    private void probeCandidateHost(String host, int httpsPort, String source, Listener listener) {
        if (cancelled.get() || !LanHostGuard.isTrustedPrivateHost(host)) {
            return;
        }
        DiscoveredEvaServer found = fetchPing(host, httpsPort, true, source);
        if (found == null && httpsPort == LanHostGuard.DEFAULT_EVA_HTTPS_PORT) {
            // Fallback to HTTP :8765 ping in case HTTPS cert is still warming up; still advertises :8766
            found = fetchPing(host, LanHostGuard.DEFAULT_EVA_HTTP_PORT, false, source);
        }
        if (found != null) {
            registerFoundServer(found, listener);
        }
    }

    private void registerFoundServer(DiscoveredEvaServer server, Listener listener) {
        boolean isNew;
        synchronized (foundByKey) {
            String key = server.getKey();
            isNew = !foundByKey.containsKey(key);
            foundByKey.put(key, server);
        }
        if (isNew && !cancelled.get() && listener != null) {
            mainHandler.post(() -> listener.onServerFound(server));
        }
    }

    private boolean isTcpPortOpen(String host, int port, int timeoutMs) {
        try (Socket socket = new Socket()) {
            socket.connect(new InetSocketAddress(host, port), timeoutMs);
            return true;
        } catch (Exception ignored) {
            return false;
        }
    }

    private DiscoveredEvaServer fetchPing(String host, int port, boolean useHttps, String source) {
        HttpURLConnection conn = null;
        try {
            String scheme = useHttps ? "https" : "http";
            URL url = new URL(scheme + "://" + host + ":" + port + LanHostGuard.PING_PATH);
            conn = (HttpURLConnection) url.openConnection();
            conn.setRequestMethod("GET");
            conn.setConnectTimeout(HTTP_CONNECT_TIMEOUT_MS);
            conn.setReadTimeout(HTTP_READ_TIMEOUT_MS);
            conn.setUseCaches(false);
            conn.setInstanceFollowRedirects(false);
            conn.setRequestProperty("Accept", "application/json");
            conn.setRequestProperty("User-Agent", "EvaUnifiDisplay/2.0");

            if (useHttps && conn instanceof HttpsURLConnection) {
                HttpsURLConnection httpsConn = (HttpsURLConnection) conn;
                SSLSocketFactory factory = getOrCreatePrivateLanSslFactory();
                if (factory != null) {
                    httpsConn.setSSLSocketFactory(factory);
                }
                httpsConn.setHostnameVerifier((hostname, session) -> LanHostGuard.isTrustedPrivateHost(hostname));
            }

            int code = conn.getResponseCode();
            if (code < 200 || code >= 300) {
                return null;
            }
            String body = readStreamBounded(conn.getInputStream(), 16384);
            return LanHostGuard.parsePingResponse(body, host, port, source);
        } catch (Exception ignored) {
            return null;
        } finally {
            if (conn != null) {
                conn.disconnect();
            }
        }
    }

    private SSLSocketFactory getOrCreatePrivateLanSslFactory() {
        if (privateLanSslFactory != null) {
            return privateLanSslFactory;
        }
        synchronized (this) {
            if (privateLanSslFactory != null) {
                return privateLanSslFactory;
            }
            try {
                TrustManager[] trustLocalLan = new TrustManager[]{
                        new X509TrustManager() {
                            @Override
                            public void checkClientTrusted(X509Certificate[] chain, String authType) {
                            }

                            @Override
                            public void checkServerTrusted(X509Certificate[] chain, String authType) {
                            }

                            @Override
                            public X509Certificate[] getAcceptedIssuers() {
                                return new X509Certificate[0];
                            }
                        }
                };
                SSLContext ctx = SSLContext.getInstance("TLS");
                ctx.init(null, trustLocalLan, new SecureRandom());
                privateLanSslFactory = ctx.getSocketFactory();
            } catch (Exception ignored) {
            }
            return privateLanSslFactory;
        }
    }

    private static String readStreamBounded(InputStream in, int maxBytes) throws Exception {
        if (in == null) {
            return "";
        }
        try (InputStream stream = in; ByteArrayOutputStream out = new ByteArrayOutputStream()) {
            byte[] buf = new byte[1024];
            int total = 0;
            int read;
            while ((read = stream.read(buf)) != -1) {
                int allowed = Math.min(read, maxBytes - total);
                if (allowed <= 0) {
                    break;
                }
                out.write(buf, 0, allowed);
                total += allowed;
            }
            return new String(out.toByteArray(), StandardCharsets.UTF_8);
        }
    }

    private static List<String> getActivePrivateIpv4Addresses() {
        List<String> result = new ArrayList<>();
        try {
            Enumeration<NetworkInterface> ifaces = NetworkInterface.getNetworkInterfaces();
            if (ifaces == null) {
                return result;
            }
            for (NetworkInterface nif : Collections.list(ifaces)) {
                if (!nif.isUp() || nif.isLoopback() || nif.isVirtual()) {
                    continue;
                }
                for (InetAddress addr : Collections.list(nif.getInetAddresses())) {
                    if (addr instanceof Inet4Address && !addr.isLoopbackAddress()) {
                        String ip = addr.getHostAddress();
                        if (ip != null && LanHostGuard.isTrustedPrivateHost(ip)) {
                            result.add(ip);
                        }
                    }
                }
            }
        } catch (Exception ignored) {
        }
        return result;
    }
}

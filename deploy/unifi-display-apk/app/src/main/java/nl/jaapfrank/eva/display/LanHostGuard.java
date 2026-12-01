package nl.jaapfrank.eva.display;

import java.net.URI;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Locale;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Pure-Java LAN trust, URL normalization, subnet helper, and Eva ping parser.
 * Kept free of Android framework dependencies so JVM unit tests verify all rules directly.
 */
public final class LanHostGuard {

    public static final int DEFAULT_EVA_HTTPS_PORT = 8766;
    public static final int DEFAULT_EVA_HTTP_PORT = 8765;
    public static final String PING_PATH = "/internal/v1/appliance/ping";

    private static final Pattern PRIVATE_LAN_HOST = Pattern.compile(
            "^(localhost"
                    + "|127\\.\\d{1,3}\\.\\d{1,3}\\.\\d{1,3}"
                    + "|10\\.\\d{1,3}\\.\\d{1,3}\\.\\d{1,3}"
                    + "|192\\.168\\.\\d{1,3}\\.\\d{1,3}"
                    + "|172\\.(1[6-9]|2\\d|3[0-1])\\.\\d{1,3}\\.\\d{1,3}"
                    + "|100\\.(6[4-9]|[7-9]\\d|1[01]\\d|12[0-7])\\.\\d{1,3}\\.\\d{1,3}"
                    + "|[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\\.local)$"
    );

    private static final Pattern IPV4_PATTERN = Pattern.compile(
            "^(\\d{1,3})\\.(\\d{1,3})\\.(\\d{1,3})\\.(\\d{1,3})$"
    );

    private static final Pattern JSON_BOOL_EVA_APPLIANCE = Pattern.compile(
            "\"eva_appliance\"\\s*:\\s*true\\b"
    );

    private static final Pattern JSON_BOOL_CORE_READY = Pattern.compile(
            "\"core_ready\"\\s*:\\s*true\\b"
    );

    private LanHostGuard() {
    }

    /**
     * Returns true ONLY for private household LAN hosts (RFC1918), loopback,
     * Tailscale CGNAT (100.64.0.0/10), or single-label mDNS `.local` hostnames.
     */
    public static boolean isTrustedPrivateHost(String host) {
        if (host == null) {
            return false;
        }
        String clean = host.trim().toLowerCase(Locale.US);
        if (clean.isEmpty() || !PRIVATE_LAN_HOST.matcher(clean).matches()) {
            return false;
        }
        Matcher ipv4 = IPV4_PATTERN.matcher(clean);
        if (ipv4.matches()) {
            for (int i = 1; i <= 4; i++) {
                int octet = Integer.parseInt(ipv4.group(i));
                if (octet < 0 || octet > 255) {
                    return false;
                }
            }
        }
        return true;
    }

    /**
     * Extracts the host component from a URL string without relying on android.net.Uri.
     */
    public static String extractHostFromUrl(String url) {
        if (url == null || url.trim().isEmpty()) {
            return "";
        }
        try {
            URI uri = new URI(url.trim());
            return uri.getHost() != null ? uri.getHost().trim() : "";
        } catch (Exception ignored) {
            return "";
        }
    }

    /**
     * Normalizes user-entered hostnames, IPs, or pairing URLs into a clean Eva HTTPS kiosk/pair URL.
     * Examples:
     * - "192.168.1.50" -> "https://192.168.1.50:8766/pair?kiosk=1"
     * - "eva.local" -> "https://eva.local:8766/pair?kiosk=1"
     * - "http://192.168.1.50:8765/pair" -> "https://192.168.1.50:8766/pair?kiosk=1"
     * - "https://192.168.1.50:8766/pair?kiosk=1#EVA-DISP-ABC" -> preserved verbatim
     */
    public static String normalizeEvaUrl(String rawInput) {
        if (rawInput == null) {
            return "";
        }
        String trimmed = rawInput.trim();
        if (trimmed.isEmpty()) {
            return "";
        }

        String candidate = trimmed;
        if (!candidate.startsWith("http://") && !candidate.startsWith("https://")) {
            candidate = "https://" + candidate;
        }

        try {
            URI parsed = new URI(candidate);
            String host = parsed.getHost();
            if (host == null || host.trim().isEmpty()) {
                return "";
            }

            String scheme = parsed.getScheme() != null ? parsed.getScheme().toLowerCase(Locale.US) : "https";
            int port = parsed.getPort();
            // Upgrade local HTTP :8765 to HTTPS :8766 so Android WebView exposes navigator.mediaDevices
            if ("http".equals(scheme) && (port == DEFAULT_EVA_HTTP_PORT || port == -1) && isTrustedPrivateHost(host)) {
                scheme = "https";
                port = DEFAULT_EVA_HTTPS_PORT;
            } else if ("https".equals(scheme) && port == -1 && isTrustedPrivateHost(host)) {
                port = DEFAULT_EVA_HTTPS_PORT;
            }

            String path = parsed.getRawPath();
            String query = parsed.getRawQuery();
            String fragment = parsed.getRawFragment();

            if (path == null || path.isEmpty()) {
                path = "/pair";
                if (query == null || query.isEmpty()) {
                    query = "kiosk=1";
                }
            } else if ("/".equals(path) && (query == null || query.isEmpty())) {
                query = "kiosk=1";
            } else if ("/pair".equals(path) && (query == null || query.isEmpty())) {
                query = "kiosk=1";
            }

            StringBuilder out = new StringBuilder();
            out.append(scheme).append("://").append(host);
            if (port > 0) {
                out.append(':').append(port);
            }
            out.append(path);
            if (query != null && !query.isEmpty()) {
                out.append('?').append(query);
            }
            if (fragment != null && !fragment.isEmpty()) {
                out.append('#').append(fragment);
            }
            return out.toString();
        } catch (Exception ignored) {
            return trimmed;
        }
    }

    /**
     * Replaces host and port of an existing Eva URL (e.g. after DHCP IP change)
     * while preserving its path (such as /?kiosk=1 or /pair?kiosk=1).
     */
    public static String replaceHostPreservingPath(String existingUrl, String newHost, int newPort) {
        if (newHost == null || newHost.trim().isEmpty()) {
            return existingUrl == null ? "" : existingUrl;
        }
        int safePort = newPort > 0 ? newPort : DEFAULT_EVA_HTTPS_PORT;
        if (existingUrl == null || existingUrl.trim().isEmpty()) {
            return "https://" + newHost.trim() + ":" + safePort + "/pair?kiosk=1";
        }
        try {
            URI parsed = new URI(existingUrl.trim());
            String path = parsed.getRawPath();
            String query = parsed.getRawQuery();
            String fragment = parsed.getRawFragment();
            if (path == null || path.isEmpty()) {
                path = "/pair";
            }
            if (query == null || query.isEmpty()) {
                query = "kiosk=1";
            }
            StringBuilder out = new StringBuilder();
            out.append("https://").append(newHost.trim()).append(':').append(safePort).append(path);
            out.append('?').append(query);
            if (fragment != null && !fragment.isEmpty()) {
                out.append('#').append(fragment);
            }
            return out.toString();
        } catch (Exception ignored) {
            return "https://" + newHost.trim() + ":" + safePort + "/pair?kiosk=1";
        }
    }

    /**
     * Generates sibling IPv4 hosts in the same /24 subnet for a private IPv4 address.
     */
    public static List<String> buildLocalSubnetCandidates(String localIpv4) {
        if (localIpv4 == null) {
            return Collections.emptyList();
        }
        String clean = localIpv4.trim();
        if (!isTrustedPrivateHost(clean) || clean.startsWith("127.") || clean.startsWith("100.")) {
            return Collections.emptyList();
        }
        Matcher m = IPV4_PATTERN.matcher(clean);
        if (!m.matches()) {
            return Collections.emptyList();
        }
        String prefix = m.group(1) + "." + m.group(2) + "." + m.group(3) + ".";
        int selfLastOctet = Integer.parseInt(m.group(4));
        List<String> hosts = new ArrayList<>(253);
        for (int last = 1; last <= 254; last++) {
            if (last == selfLastOctet) {
                continue;
            }
            hosts.add(prefix + last);
        }
        return hosts;
    }

    /**
     * Parses Eva's public LAN beacon (`/internal/v1/appliance/ping` -> EvaAppliancePing/v1).
     * Returns null when the response does not positively identify an Eva appliance.
     */
    public static DiscoveredEvaServer parsePingResponse(
            String jsonBody,
            String probedHost,
            int probedPort,
            String source
    ) {
        if (jsonBody == null || probedHost == null || probedHost.trim().isEmpty()) {
            return null;
        }
        if (!JSON_BOOL_EVA_APPLIANCE.matcher(jsonBody).find()) {
            return null;
        }
        String installationName = extractJsonString(jsonBody, "installation_name");
        String hostname = extractJsonString(jsonBody, "hostname");
        boolean coreReady = JSON_BOOL_CORE_READY.matcher(jsonBody).find();
        int httpsPort = probedPort == DEFAULT_EVA_HTTP_PORT ? DEFAULT_EVA_HTTPS_PORT : probedPort;
        return new DiscoveredEvaServer(
                probedHost.trim(),
                httpsPort,
                installationName,
                hostname,
                coreReady,
                source
        );
    }

    static String extractJsonString(String json, String key) {
        Pattern p = Pattern.compile("\"" + Pattern.quote(key) + "\"\\s*:\\s*\"((?:\\\\.|[^\"\\\\])*)\"");
        Matcher m = p.matcher(json);
        if (!m.find()) {
            return "";
        }
        return m.group(1)
                .replace("\\\"", "\"")
                .replace("\\\\", "\\")
                .replace("\\/", "/");
    }
}

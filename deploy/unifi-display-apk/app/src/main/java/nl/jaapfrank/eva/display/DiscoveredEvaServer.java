package nl.jaapfrank.eva.display;

import java.util.Locale;
import java.util.Objects;

/**
 * Immutable metadata for an Eva appliance discovered on the local household network.
 */
public final class DiscoveredEvaServer {

    private final String host;
    private final int httpsPort;
    private final String installationName;
    private final String hostname;
    private final boolean coreReady;
    private final String source;

    public DiscoveredEvaServer(
            String host,
            int httpsPort,
            String installationName,
            String hostname,
            boolean coreReady,
            String source
    ) {
        this.host = host == null ? "" : host.trim();
        this.httpsPort = httpsPort > 0 ? httpsPort : LanHostGuard.DEFAULT_EVA_HTTPS_PORT;
        this.installationName = (installationName == null || installationName.trim().isEmpty())
                ? "Eva thuis"
                : installationName.trim();
        this.hostname = hostname == null ? "" : hostname.trim();
        this.coreReady = coreReady;
        this.source = (source == null || source.trim().isEmpty()) ? "lan" : source.trim();
    }

    public String getHost() {
        return host;
    }

    public int getHttpsPort() {
        return httpsPort;
    }

    public String getInstallationName() {
        return installationName;
    }

    public String getHostname() {
        return hostname;
    }

    public boolean isCoreReady() {
        return coreReady;
    }

    public String getSource() {
        return source;
    }

    public String getKey() {
        return host.toLowerCase(Locale.US) + ":" + httpsPort;
    }

    public String getPairUrl() {
        return "https://" + host + ":" + httpsPort + "/pair?kiosk=1";
    }

    public String getKioskUrl() {
        return "https://" + host + ":" + httpsPort + "/?kiosk=1";
    }

    public String getSubtitle() {
        String status = coreReady ? "Klaar" : "Bezig met starten";
        if (!hostname.isEmpty() && !hostname.equalsIgnoreCase(host)) {
            return host + ":" + httpsPort + " · " + hostname + " · " + status;
        }
        return host + ":" + httpsPort + " · " + status;
    }

    @Override
    public boolean equals(Object o) {
        if (this == o) {
            return true;
        }
        if (!(o instanceof DiscoveredEvaServer)) {
            return false;
        }
        DiscoveredEvaServer that = (DiscoveredEvaServer) o;
        return httpsPort == that.httpsPort && host.equalsIgnoreCase(that.host);
    }

    @Override
    public int hashCode() {
        return Objects.hash(host.toLowerCase(Locale.US), httpsPort);
    }
}

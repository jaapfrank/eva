package nl.jaapfrank.eva.display;

import java.net.URI;

final class DisplayOrigin {
    private DisplayOrigin() {}
    static boolean matches(String saved, String candidate) {
        try {
            URI home = URI.create(saved), actual = URI.create(candidate);
            return "https".equalsIgnoreCase(home.getScheme()) && "https".equalsIgnoreCase(actual.getScheme())
                    && home.getHost() != null && home.getHost().equalsIgnoreCase(actual.getHost())
                    && home.getUserInfo() == null && actual.getUserInfo() == null
                    && port(home) == port(actual);
        } catch (IllegalArgumentException | NullPointerException malformed) {
            return false;
        }
    }
    private static int port(URI uri) { return uri.getPort() < 0 ? 443 : uri.getPort(); }
}

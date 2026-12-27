package nl.jaapfrank.eva.display;

import android.content.res.AssetManager;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;

import java.io.IOException;
import java.io.InputStream;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.Map;

/** Static subresources only. Navigation, pairing and all data requests stay online. */
final class WallAssets {
    private static final String ROOT = "/internal/v1/appliance/wall-assets/";
    private final String revision;
    private final String prefix;

    WallAssets(String digest) {
        revision = digest != null && digest.matches("[0-9a-f]{64}") ? digest : "";
        prefix = ROOT + revision + "/";
    }

    static WallAssets load(AssetManager assets) {
        try (InputStream input = assets.open("wall/revision.txt")) {
            byte[] data = new byte[64];
            new java.io.DataInputStream(input).readFully(data);
            if (input.read() == -1) return new WallAssets(new String(data, StandardCharsets.US_ASCII));
        } catch (IOException ignored) {
            // Omit the token so that the server sends the full page.
        }
        return new WallAssets(null);
    }

    String agentSuffix() {
        return revision.isEmpty() ? "" : " EvaWall/" + revision;
    }

    String asset(String saved, String url, String method, boolean navigation) {
        if (revision.isEmpty() || navigation || !"GET".equals(method) || !DisplayOrigin.matches(saved, url)) {
            return null;
        }
        URI uri = URI.create(url);
        String path = uri.getRawPath();
        if (uri.getRawQuery() != null || uri.getRawFragment() != null || !path.startsWith(prefix)) return null;
        String name = path.substring(prefix.length());
        switch (name) {
            case "wall.js":
            case "eva-wall-view.js":
            case "eva-wall-overlay.js":
                return "wall/" + name;
            default:
                return null;
        }
    }

    WebResourceResponse intercept(AssetManager assets, String saved, WebResourceRequest request) {
        String name = asset(saved, request.getUrl().toString(), request.getMethod(), request.isForMainFrame());
        if (name == null) return null;
        Map<String, String> headers = new HashMap<>();
        headers.put("Content-Type", "application/javascript; charset=utf-8");
        headers.put("Cache-Control", "no-store");
        headers.put("Cross-Origin-Resource-Policy", "same-origin");
        headers.put("X-Content-Type-Options", "nosniff");
        try {
            return new WebResourceResponse("application/javascript", "utf-8", 200, "OK", headers, assets.open(name));
        } catch (IOException missing) {
            return null;
        }
    }
}

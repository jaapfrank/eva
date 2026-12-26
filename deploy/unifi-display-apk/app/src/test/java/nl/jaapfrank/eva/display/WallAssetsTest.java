package nl.jaapfrank.eva.display;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNull;

import org.junit.Test;

public class WallAssetsTest {
    private static final String HASH = "0123456789abcdef".repeat(4);
    private static final String ORIGIN = "https://eva.local:8766";
    private static final String SAVED = ORIGIN + "/wand?kiosk=1";
    private static final String PATH = "/internal/v1/appliance/wall-assets/" + HASH + "/";
    private final WallAssets assets = new WallAssets(HASH);

    @Test public void advertisesOnlyValidDigestAndServesOnlyExactBundle() {
        assertEquals(" EvaWall/" + HASH, assets.agentSuffix());
        for (String file : new String[]{"wall.js", "eva-wall-view.js", "eva-wall-overlay.js"}) {
            assertEquals("wall/" + file, assets.asset(SAVED, ORIGIN + PATH + file, "GET", false));
        }
        for (String invalid : new String[]{null, "", "../", HASH + "0", "z".repeat(64)}) {
            WallAssets empty = new WallAssets(invalid);
            assertEquals("", empty.agentSuffix());
            assertNull(empty.asset(SAVED, ORIGIN + PATH + "wall.js", "GET", false));
        }
    }

    @Test public void neverOverridesNavigationPairingPersonalDataVoiceOrOtherRevisions() {
        String url = ORIGIN + PATH + "wall.js";
        assertNull(assets.asset(SAVED, url, "GET", true));
        assertNull(assets.asset(SAVED, url, "POST", false));
        assertNull(assets.asset(SAVED, url.replace(HASH, "0".repeat(64)), "GET", false));
        for (String path : new String[]{"/wand", "/pair", "/internal/v1/appliance/wall-dashboard/school.js",
                "/internal/v1/appliance/static/eva-voice.js", PATH + "eva-voice.js", PATH + "wall.js?web=1",
                PATH + "wall.js#fragment", PATH + "../wall.js", PATH + "%77all.js", PATH + "revision.txt"}) {
            assertNull(path, assets.asset(SAVED, ORIGIN + path, "GET", false));
        }
    }

    @Test public void requiresExactSavedHttpsOrigin() {
        for (String other : new String[]{"http://eva.local:8766", "https://eva.local", "https://eva.local.evil:8766",
                "https://unknown@eva.local:8766", "file://eva.local:8766", "", "//eva.local:8766"}) {
            assertNull(other, assets.asset(SAVED, other + PATH + "wall.js", "GET", false));
            assertNull(other, assets.asset(other, ORIGIN + PATH + "wall.js", "GET", false));
        }
    }
}

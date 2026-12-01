package nl.jaapfrank.eva.display;

import org.junit.Test;

import java.util.List;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

public final class LanHostGuardTest {

    @Test
    public void acceptsPrivateLanTailscaleAndLocalMdnsHosts() {
        assertTrue(LanHostGuard.isTrustedPrivateHost("localhost"));
        assertTrue(LanHostGuard.isTrustedPrivateHost("127.0.0.1"));
        assertTrue(LanHostGuard.isTrustedPrivateHost("10.0.0.15"));
        assertTrue(LanHostGuard.isTrustedPrivateHost("192.168.1.42"));
        assertTrue(LanHostGuard.isTrustedPrivateHost("172.16.0.10"));
        assertTrue(LanHostGuard.isTrustedPrivateHost("172.31.255.1"));
        assertTrue(LanHostGuard.isTrustedPrivateHost("100.64.0.12"));
        assertTrue(LanHostGuard.isTrustedPrivateHost("100.127.255.254"));
        assertTrue(LanHostGuard.isTrustedPrivateHost("eva.local"));
        assertTrue(LanHostGuard.isTrustedPrivateHost("eva-thuis.local"));
    }

    @Test
    public void rejectsPublicHostsAndInvalidIpv4Octets() {
        assertFalse(LanHostGuard.isTrustedPrivateHost(""));
        assertFalse(LanHostGuard.isTrustedPrivateHost(null));
        assertFalse(LanHostGuard.isTrustedPrivateHost("github.com"));
        assertFalse(LanHostGuard.isTrustedPrivateHost("8.8.8.8"));
        assertFalse(LanHostGuard.isTrustedPrivateHost("172.32.0.1"));
        assertFalse(LanHostGuard.isTrustedPrivateHost("100.128.0.1"));
        assertFalse(LanHostGuard.isTrustedPrivateHost("192.168.1.999"));
        assertFalse(LanHostGuard.isTrustedPrivateHost("evil.example.local"));
    }

    @Test
    public void normalizesBareIpHostnameAndPairingUrls() {
        assertEquals(
                "https://192.168.1.50:8766/pair?kiosk=1",
                LanHostGuard.normalizeEvaUrl("192.168.1.50")
        );
        assertEquals(
                "https://eva.local:8766/pair?kiosk=1",
                LanHostGuard.normalizeEvaUrl("eva.local")
        );
        assertEquals(
                "https://192.168.1.50:8766/pair?kiosk=1",
                LanHostGuard.normalizeEvaUrl("http://192.168.1.50:8765/pair")
        );
        assertEquals(
                "https://192.168.1.50:8766/?kiosk=1",
                LanHostGuard.normalizeEvaUrl("https://192.168.1.50:8766/")
        );
        assertEquals(
                "https://192.168.1.50:8766/pair?kiosk=1#EVA-DISP-ABC123",
                LanHostGuard.normalizeEvaUrl("https://192.168.1.50:8766/pair?kiosk=1#EVA-DISP-ABC123")
        );
    }

    @Test
    public void replacesHostWhilePreservingKioskPathOnIpChange() {
        assertEquals(
                "https://192.168.1.88:8766/?kiosk=1",
                LanHostGuard.replaceHostPreservingPath("https://192.168.1.40:8766/?kiosk=1", "192.168.1.88", 8766)
        );
        assertEquals(
                "https://192.168.1.88:8766/pair?kiosk=1",
                LanHostGuard.replaceHostPreservingPath("", "192.168.1.88", 8766)
        );
    }

    @Test
    public void buildsLocalSubnetCandidatesExcludingSelf() {
        List<String> hosts = LanHostGuard.buildLocalSubnetCandidates("192.168.2.44");
        assertEquals(253, hosts.size());
        assertTrue(hosts.contains("192.168.2.1"));
        assertTrue(hosts.contains("192.168.2.254"));
        assertFalse(hosts.contains("192.168.2.44"));

        assertTrue(LanHostGuard.buildLocalSubnetCandidates("8.8.8.8").isEmpty());
        assertTrue(LanHostGuard.buildLocalSubnetCandidates("127.0.0.1").isEmpty());
    }

    @Test
    public void parsesEvaAppliancePingAndRejectsUnrelatedJson() {
        String validPing = "{\"contract\":\"EvaAppliancePing/v1\",\"eva_appliance\":true,"
                + "\"hostname\":\"eva-box\",\"installation_name\":\"Eva thuis\",\"core_ready\":true}";
        DiscoveredEvaServer server = LanHostGuard.parsePingResponse(validPing, "192.168.1.55", 8766, "lan-scan");
        assertNotNull(server);
        assertEquals("192.168.1.55", server.getHost());
        assertEquals(8766, server.getHttpsPort());
        assertEquals("Eva thuis", server.getInstallationName());
        assertEquals("eva-box", server.getHostname());
        assertTrue(server.isCoreReady());
        assertEquals("https://192.168.1.55:8766/pair?kiosk=1", server.getPairUrl());

        // HTTP 8765 ping still upgrades advertised HTTPS port to 8766
        DiscoveredEvaServer upgraded = LanHostGuard.parsePingResponse(validPing, "192.168.1.55", 8765, "priority");
        assertNotNull(upgraded);
        assertEquals(8766, upgraded.getHttpsPort());

        assertNull(LanHostGuard.parsePingResponse("{\"status\":\"ok\"}", "192.168.1.55", 8766, "lan-scan"));
        assertNull(LanHostGuard.parsePingResponse("not json", "192.168.1.55", 8766, "lan-scan"));
    }
}

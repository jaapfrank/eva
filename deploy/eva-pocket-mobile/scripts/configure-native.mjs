#!/usr/bin/env node
/**
 * Post-add native configuration for Eva Pocket Capacitor builds (Android & iOS).
 * Patches microphone/notification permissions and private-LAN audio/TLS support
 * cleanly without committing generated Gradle/Xcode boilerplate to git.
 */

import fs from 'node:fs';
import path from 'node:path';

const target = (process.argv[2] || '').trim().toLowerCase();
const rootDir = process.cwd();

function patchAndroid() {
  const manifestPath = path.join(rootDir, 'android', 'app', 'src', 'main', 'AndroidManifest.xml');
  if (!fs.existsSync(manifestPath)) {
    throw new Error(`AndroidManifest.xml not found at ${manifestPath}`);
  }
  let xml = fs.readFileSync(manifestPath, 'utf8');
  const requiredPermissions = [
    'android.permission.INTERNET',
    'android.permission.RECORD_AUDIO',
    'android.permission.MODIFY_AUDIO_SETTINGS',
    'android.permission.POST_NOTIFICATIONS'
  ];
  for (const perm of requiredPermissions) {
    if (!xml.includes(perm)) {
      xml = xml.replace(
        '<application',
        `    <uses-permission android:name="${perm}" />\n\n    <application`
      );
    }
  }
  fs.writeFileSync(manifestPath, xml, 'utf8');
  console.log('Patched AndroidManifest.xml with audio & notification permissions.');

  const mainActPath = path.join(
    rootDir,
    'android',
    'app',
    'src',
    'main',
    'java',
    'nl',
    'jaapfrank',
    'eva',
    'pocket',
    'MainActivity.java'
  );
  if (fs.existsSync(mainActPath)) {
    const customMain = `package nl.jaapfrank.eva.pocket;

import android.Manifest;
import android.content.pm.PackageManager;
import android.net.http.SslError;
import android.os.Build;
import android.os.Bundle;
import android.webkit.PermissionRequest;
import android.webkit.SslErrorHandler;
import android.webkit.WebView;
import com.getcapacitor.BridgeActivity;
import com.getcapacitor.BridgeWebChromeClient;
import com.getcapacitor.BridgeWebViewClient;
import java.net.URI;

public class MainActivity extends BridgeActivity {
    private static final int REQ_AUDIO_AND_NOTIF = 4201;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        requestEvaPermissions();
        configureEvaWebView();
    }

    private void requestEvaPermissions() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.M) {
            return;
        }
        boolean needMic = checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED;
        boolean needNotif = Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED;
        if (needMic && needNotif) {
            requestPermissions(
                    new String[]{Manifest.permission.RECORD_AUDIO, Manifest.permission.POST_NOTIFICATIONS},
                    REQ_AUDIO_AND_NOTIF
            );
        } else if (needMic) {
            requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, REQ_AUDIO_AND_NOTIF);
        } else if (needNotif) {
            requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, REQ_AUDIO_AND_NOTIF);
        }
    }

    private static boolean isTrustedPrivateHost(String url) {
        if (url == null || url.isEmpty()) return false;
        try {
            String host = URI.create(url).getHost();
            if (host == null) return false;
            String h = host.toLowerCase();
            if (h.equals("localhost") || h.endsWith(".local")) return true;
            if (h.startsWith("10.") || h.startsWith("192.168.")) return true;
            if (h.startsWith("172.")) {
                String[] parts = h.split("\\\\.");
                if (parts.length == 4) {
                    int second = Integer.parseInt(parts[1]);
                    return second >= 16 && second <= 31;
                }
            }
            if (h.startsWith("100.")) {
                String[] parts = h.split("\\\\.");
                if (parts.length == 4) {
                    int second = Integer.parseInt(parts[1]);
                    return second >= 64 && second <= 127;
                }
            }
        } catch (Exception ignored) {
        }
        return false;
    }

    private void configureEvaWebView() {
        if (this.bridge == null || this.bridge.getWebView() == null) {
            return;
        }
        WebView wv = this.bridge.getWebView();
        wv.getSettings().setMediaPlaybackRequiresUserGesture(false);
        wv.setWebChromeClient(new BridgeWebChromeClient(this.bridge) {
            @Override
            public void onPermissionRequest(final PermissionRequest request) {
                runOnUiThread(() -> {
                    try {
                        request.grant(request.getResources());
                    } catch (Exception ignored) {
                    }
                });
            }
        });
        wv.setWebViewClient(new BridgeWebViewClient(this.bridge) {
            @Override
            public void onReceivedSslError(WebView view, SslErrorHandler handler, SslError error) {
                String failingUrl = error != null ? error.getUrl() : "";
                if (isTrustedPrivateHost(failingUrl)) {
                    handler.proceed();
                } else {
                    handler.cancel();
                }
            }
        });
    }
}
`;
    fs.writeFileSync(mainActPath, customMain, 'utf8');
    console.log('Patched Android MainActivity.java for mic grant & private-LAN TLS.');
  }
}

function patchIos() {
  const plistPath = path.join(rootDir, 'ios', 'App', 'App', 'Info.plist');
  if (!fs.existsSync(plistPath)) {
    throw new Error(`Info.plist not found at ${plistPath}`);
  }
  let plist = fs.readFileSync(plistPath, 'utf8');
  const entries = [
    ['NSMicrophoneUsageDescription', '<string>Eva Pocket gebruikt de microfoon voor spraakgesprekken met Eva.</string>'],
    ['NSSpeechRecognitionUsageDescription', '<string>Eva Pocket gebruikt spraakherkenning voor directe spraakopdrachten.</string>'],
    ['NSCameraUsageDescription', '<string>Eva Pocket gebruikt de camera alleen wanneer je Eva iets wilt laten zien.</string>'],
    ['UIBackgroundModes', '<array>\n\t\t<string>audio</string>\n\t</array>']
  ];
  for (const [key, valXml] of entries) {
    if (!plist.includes(`<key>${key}</key>`)) {
      plist = plist.replace(
        '</dict>\n</plist>',
        `\t<key>${key}</key>\n\t${valXml}\n</dict>\n</plist>`
      );
    }
  }
  fs.writeFileSync(plistPath, plist, 'utf8');
  console.log('Patched iOS Info.plist with microphone, speech, camera & background audio entries.');
}

if (target === 'android') {
  patchAndroid();
} else if (target === 'ios') {
  patchIos();
} else {
  console.error('Usage: node scripts/configure-native.mjs <android|ios>');
  process.exit(1);
}

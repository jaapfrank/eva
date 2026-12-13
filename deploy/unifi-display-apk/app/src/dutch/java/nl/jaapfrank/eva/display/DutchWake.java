package nl.jaapfrank.eva.display;

import android.content.Context;
import android.content.res.AssetManager;
import android.util.Base64;
import android.util.Log;

import org.json.JSONArray;
import org.json.JSONObject;
import org.vosk.LibVosk;
import org.vosk.LogLevel;
import org.vosk.Model;
import org.vosk.Recognizer;

import java.io.File;
import java.io.IOException;
import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** One offline model per activity, never a second microphone. No audio or text is persisted. */
final class DutchWake implements AutoCloseable {
    private static final String DIR = "vosk-model-small-nl-0.22";
    private static final String GRAMMAR = "[\"he eva\",\"hey eva\",\"hee eva\",\"hoi eva\","
            + "\"hallo eva\",\"hey emma\",\"ik heet eva\",\"even wachten\",\"even\","
            + "\"geven\",\"leven\",\"zeven\",\"[unk]\"]";
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private Model model;
    private volatile boolean ready;
    private boolean closed;
    private int sequence, result;

    DutchWake(Context context) {
        Context app = context.getApplicationContext();
        worker.execute(() -> {
            try {
                File root = new File(app.getNoBackupFilesDir(), DIR);
                File complete = new File(root, ".complete");
                if (!complete.isFile()) {
                    copyAssets(app.getAssets(), DIR, root);
                    if (!complete.createNewFile() && !complete.isFile()) throw new IOException();
                }
                LibVosk.setLogLevel(LogLevel.WARNINGS);
                model = new Model(root.getAbsolutePath());
                ready = true;
                Log.i("EvaDisplay", "dutch_wake_ready");
            } catch (Exception | LinkageError e) {
                Log.w("EvaDisplay", "dutch_wake_server_fallback");
            }
        });
    }

    private static void copyAssets(AssetManager assets, String path, File dest) throws IOException {
        String[] files = assets.list(path);
        if (files == null) throw new IOException();
        if (files.length == 0) {
            try (InputStream input = assets.open(path)) {
                Files.copy(input, dest.toPath(), StandardCopyOption.REPLACE_EXISTING);
            }
            return;
        }
        if (!dest.mkdirs() && !dest.isDirectory()) throw new IOException();
        for (String file : files) copyAssets(assets, path + "/" + file, new File(dest, file));
    }

    synchronized int submit(String clip) {
        if (closed || !ready || result == -1 || clip == null || clip.length() < 6400 || clip.length() > 220000) return 0;
        int id = ++sequence;
        result = -1;
        worker.execute(() -> {
            int vote = 0;
            try {
                byte[] audio = Base64.decode(clip, Base64.NO_WRAP);
                if (audio.length % 2 == 0 && audio.length >= 4800) vote = classify(audio);
            } catch (Exception | LinkageError e) {
                Log.w("EvaDisplay", "dutch_wake_unavailable");
            } finally {
                synchronized (this) { result = vote; }
            }
        });
        return id;
    }

    private int classify(byte[] audio) throws Exception {
        try (Recognizer recognizer = new Recognizer(model, 16000, GRAMMAR)) {
            recognizer.setWords(true);
            // Bound CPU and memory even when a long question accompanies the wake phrase.
            recognizer.acceptWaveForm(audio, Math.min(72000, audio.length));
            JSONArray words = new JSONObject(recognizer.getFinalResult()).optJSONArray("result");
            if (words == null || words.length() < 2) return 0;
            JSONObject a = words.getJSONObject(0), b = words.getJSONObject(1);
            return WakeVerdict.classify(a.optString("word"), b.optString("word"),
                    a.optDouble("conf", 0), b.optDouble("conf", 0), b.optDouble("end", 10),
                    audio.length <= 72000 && words.length() == 2);
        }
    }

    synchronized int poll(int id) { return !closed && id == sequence ? result : 0; }

    @Override public synchronized void close() {
        if (closed) return;
        closed = true;
        worker.execute(() -> { if (model != null) model.close(); });
        worker.shutdown();
    }
}

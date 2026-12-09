package com.cloudstorage.qa;

import android.app.Instrumentation;
import android.os.Bundle;
import android.util.AtomicFile;
import java.io.File;
import java.io.FileOutputStream;
import java.lang.reflect.Method;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;
import org.json.JSONObject;

/** Exercises Android's real AtomicFile implementation, especially its API 24
 * backup recovery. All bytes live in a dedicated QA cache file, not the queue. */
public class NativeAtomicQueueTest extends Instrumentation {
    public void onCreate(Bundle arguments) { super.onCreate(arguments); start(); }
    public void onStart() {
        super.onStart();
        Bundle result = new Bundle();
        File file = new File(getTargetContext().getCacheDir(), "qa-atomic-queue.json");
        try {
            waitForIdleSync();
            Class<?> queue = Class.forName("com.cloudstorage.mobile.documents.CloudWriteQueue");
            Method save = queue.getDeclaredMethod("save", File.class, JSONObject.class);
            Method read = queue.getDeclaredMethod("read", File.class);
            save.setAccessible(true);
            read.setAccessible(true);
            save.invoke(null, file, new JSONObject().put("state", "old"));
            CountDownLatch started = new CountDownLatch(1), readerDone = new CountDownLatch(1);
            AtomicReference<Throwable> failure = new AtomicReference<>();
            AtomicReference<String> observed = new AtomicReference<>();
            Thread writer = new Thread(() -> {
                try {
                    synchronized (queue) {
                        AtomicFile atomic = new AtomicFile(file);
                        FileOutputStream output = atomic.startWrite();
                        try {
                            started.countDown();
                            readerDone.await(300, TimeUnit.MILLISECONDS);
                            output.write("{\"state\":\"new\"}".getBytes("UTF-8"));
                            atomic.finishWrite(output);
                        } catch (Throwable error) { atomic.failWrite(output); throw error; }
                    }
                } catch (Throwable error) { failure.set(error); }
            });
            Thread reader = new Thread(() -> {
                try {
                    if (!started.await(5, TimeUnit.SECONDS)) throw new AssertionError("Writer did not start");
                    observed.set(((JSONObject) read.invoke(null, file)).getString("state"));
                } catch (Throwable error) { failure.set(error); }
                finally { readerDone.countDown(); }
            });
            writer.start(); reader.start();
            writer.join(5000); reader.join(5000);
            if (writer.isAlive() || reader.isAlive()) throw new AssertionError("Atomic access deadlocked");
            if (failure.get() != null) throw new AssertionError("Atomic operation failed", failure.get());
            String saved = ((JSONObject) read.invoke(null, file)).getString("state");
            if (!"new".equals(saved) || !"new".equals(observed.get()))
                throw new AssertionError("Concurrent reader rolled back pending write: saved=" + saved + " read=" + observed.get());
            result.putString("stream", "PASS: queue reader waits for atomic commit; new state survives concurrent access\n");
            finish(-1, result);
        } catch (Throwable error) {
            result.putString("stream", "FAIL: " + error.toString() + "\n");
            finish(0, result);
        } finally { new AtomicFile(file).delete(); }
    }
}

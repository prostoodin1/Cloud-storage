package com.cloudstorage.qa;

import android.app.Instrumentation;
import android.os.Bundle;
import java.io.*;

/** Verifies bytes downloaded by the real client UI, not a local provider cache. */
public class NativeDownloadTest extends Instrumentation {
    public void onCreate(Bundle arguments) { super.onCreate(arguments); start(); }
    public void onStart() {
        super.onStart();
        Bundle result = new Bundle();
        try {
            waitForIdleSync();
            File target = new File(getTargetContext().getFilesDir(), "Cloud Storage/Offline/range-check.bin");
            long expected = 4L * 1024 * 1024 + 123;
            if (target.length() != expected) throw new AssertionError("Expected completed QA download, bytes=" + target.length());
            try (InputStream input = new FileInputStream(target)) {
                byte[] buffer = new byte[65536]; long offset = 0; int count;
                while ((count = input.read(buffer)) != -1) {
                    for (int i = 0; i < count; i++)
                        if ((buffer[i] & 255) != ((offset + i) * 37 + 11) % 256)
                            throw new AssertionError("Downloaded byte differs at " + (offset + i));
                    offset += count;
                }
                if (offset != expected) throw new AssertionError("Downloaded length changed");
            }
            result.putString("stream", "PASS: real client offline download contains exact 4 MiB+123 server bytes\n");
            finish(-1, result);
        } catch (Throwable error) {
            result.putString("stream", "FAIL: " + error.toString() + "\n");
            finish(0, result);
        }
    }
}

package com.cloudstorage.qa;

import android.app.Instrumentation;
import android.content.ContentResolver;
import android.database.Cursor;
import android.net.Uri;
import android.os.Bundle;
import android.os.ParcelFileDescriptor;
import android.provider.DocumentsContract;
import java.io.FileInputStream;
import java.nio.charset.StandardCharsets;

public class NativeDocumentsTest extends Instrumentation {
    private static void require(boolean value, String message) {
        if (!value) throw new AssertionError(message);
    }
    public void onCreate(Bundle arguments) { super.onCreate(arguments); start(); }
    public void onStart() {
        super.onStart();
        Bundle result = new Bundle();
        try {
            waitForIdleSync();
            ContentResolver resolver = getTargetContext().getContentResolver();
            String authority = "com.cloudstorage.mobile.documents";
            try (Cursor root = resolver.query(DocumentsContract.buildRootsUri(authority), new String[]{"title"}, null, null, null)) {
                require(root.moveToFirst(), "Root missing with custom projection");
                require(root.getString(0).contains("тест телефона"), "Unexpected root");
            }
            String space;
            try (Cursor spaces = resolver.query(DocumentsContract.buildChildDocumentsUri(authority, "cloud"), new String[]{"document_id"}, null, null, null)) {
                require(spaces.moveToFirst(), "No spaces");
                space = spaces.getString(0);
            }
            String id = null;
            try (Cursor files = resolver.query(DocumentsContract.buildChildDocumentsUri(authority, space), new String[]{"document_id", "_display_name"}, null, null, null)) {
                while (files.moveToNext()) if ("phone-check.txt".equals(files.getString(1))) id = files.getString(0);
            }
            require(id != null, "Control file missing");
            Uri document = DocumentsContract.buildDocumentUri(authority, id);
            byte[] expected = "Cloud Storage native Android documents test\n".getBytes(StandardCharsets.UTF_8);
            try (android.content.ContentProviderClient client = resolver.acquireContentProviderClient(authority)) {
                android.content.ContentProvider provider = client.getLocalContentProvider();
                java.lang.reflect.Method cached = provider.getClass().getDeclaredMethod("openCachedDocument", String.class, android.os.CancellationSignal.class);
                cached.setAccessible(true);
                try (ParcelFileDescriptor descriptor = (ParcelFileDescriptor) cached.invoke(provider, id, null);
                     FileInputStream stream = new FileInputStream(descriptor.getFileDescriptor())) {
                    byte[] actual = new byte[expected.length];
                    require(stream.read(actual) == actual.length && java.util.Arrays.equals(expected, actual), "Cached fallback bytes differ");
                }
            }
            try (ParcelFileDescriptor descriptor = resolver.openFileDescriptor(document, "r");
                 FileInputStream stream = new FileInputStream(descriptor.getFileDescriptor())) {
                byte[] actual = new byte[expected.length];
                int received = 0;
                while (received < actual.length) {
                    int count = stream.read(actual, received, actual.length - received);
                    require(count > 0, "Early EOF");
                    received += count;
                }
                require(java.util.Arrays.equals(expected, actual), "Content differs");
                stream.getChannel().position(14);
                byte[] part = new byte[6];
                require(stream.read(part) == 6, "Seek read failed");
                require(java.util.Arrays.equals(part, java.util.Arrays.copyOfRange(expected, 14, 20)), "Seek data differs");
            }
            Uri large = DocumentsContract.buildDocumentUri(authority, space + "range-check.bin");
            try (ParcelFileDescriptor descriptor = resolver.openFileDescriptor(large, "r");
                 FileInputStream stream = new FileInputStream(descriptor.getFileDescriptor())) {
                long offset = 2 * 1024 * 1024 + 13;
                stream.getChannel().position(offset);
                byte[] part = new byte[257];
                require(stream.read(part) == part.length, "Large seek read failed");
                for (int i = 0; i < part.length; i++)
                    require((part[i] & 255) == ((offset + i) * 37 + 11) % 256, "Large seek data differs");
            }
            result.putString("stream", "PASS: root projection, space/file listings, exact bytes, random access and seek past 2 MiB\n");
            finish(-1, result);
        } catch (Throwable error) {
            result.putString("stream", "FAIL: " + error.toString() + "\n");
            finish(0, result);
        }
    }
}

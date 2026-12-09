package com.cloudstorage.qa;

import android.app.Instrumentation;
import android.content.*;
import android.database.Cursor;
import android.net.Uri;
import android.os.*;
import android.provider.DocumentsContract;
import java.io.*;
import java.lang.reflect.Method;
import java.net.HttpURLConnection;
import java.util.Arrays;
import org.json.JSONObject;

public class NativeWriteTest extends Instrumentation {
    private String phase;
    private static void require(boolean value, String message) { if (!value) throw new AssertionError(message); }
    public void onCreate(Bundle arguments) { super.onCreate(arguments); phase = arguments.getString("phase", "write"); start(); }
    private Object queue(String method, Class<?>[] types, Object... args) throws Exception {
        Method callable = Class.forName("com.cloudstorage.mobile.documents.CloudWriteQueue").getDeclaredMethod(method, types);
        callable.setAccessible(true);
        return callable.invoke(null, args);
    }
    private File find(String id) throws Exception {
        return (File) queue("find", new Class<?>[]{Context.class, String.class}, getTargetContext(), id);
    }
    private JSONObject metadata(File file) throws Exception {
        return (JSONObject) queue("metadata", new Class<?>[]{File.class}, file);
    }
    private void note(String text) { Bundle status = new Bundle(); status.putString("stream", text + "\n"); sendStatus(1, status); }
    private byte[] remote(String id) throws Exception {
        Class<?> http = Class.forName("com.cloudstorage.mobile.documents.CloudHttp");
        Method route = http.getDeclaredMethod("fileRoute", String.class); route.setAccessible(true);
        Method connect = http.getDeclaredMethod("connect", Context.class, String.class, String.class); connect.setAccessible(true);
        HttpURLConnection connection = (HttpURLConnection) connect.invoke(null, getTargetContext(), route.invoke(null, id), null);
        try (InputStream input = connection.getInputStream(); ByteArrayOutputStream bytes = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[65536]; int count;
            while ((count = input.read(buffer)) != -1) bytes.write(buffer, 0, count);
            return bytes.toByteArray();
        } finally { connection.disconnect(); }
    }
    private void uploaded(String id, byte[] expected) throws Exception {
        for (int i = 0; i < 180; i++) {
            if (find(id) == null) {
                require(Arrays.equals(expected, remote(id)), "Server bytes differ after upload");
                return;
            }
            if (i > 0 && i % 30 == 0) note("Waiting for native upload " + (i / 2) + "s");
            Thread.sleep(500);
        }
        File file = find(id);
        throw new AssertionError("Upload not finished: " + (file == null ? "unknown" : metadata(file).optString("error")));
    }
    private void write(ContentResolver resolver, Uri uri, byte[] bytes) throws Exception {
        try (ParcelFileDescriptor.AutoCloseOutputStream output = new ParcelFileDescriptor.AutoCloseOutputStream(resolver.openFileDescriptor(uri, "wt"))) {
            output.write(bytes);
            output.flush();
            output.getFD().sync();
        }
    }
    public void onStart() {
        super.onStart();
        Bundle result = new Bundle();
        try {
            waitForIdleSync();
            ContentResolver resolver = getTargetContext().getContentResolver();
            String authority = "com.cloudstorage.mobile.documents";
            try (Cursor root = resolver.query(DocumentsContract.buildRootsUri(authority), new String[]{"title"}, null, null, null)) {
                require(root.moveToFirst() && "Cloud Storage — тест телефона".equals(root.getString(0)),
                    "Refusing to modify a cloud outside the dedicated phone QA fixture");
            }
            if ("diagnose".equals(phase)) {
                java.util.List<File> files = (java.util.List<File>) queue("records", new Class<?>[]{Context.class}, getTargetContext());
                for (File file : files) {
                    JSONObject record = metadata(file);
                    note("Queue record: state=" + record.optString("state") + " bytes=" + record.optLong("size")
                        + " currentIdentity=" + (find(record.getString("id")) != null));
                }
                note("Queue status: " + queue("status", new Class<?>[]{Context.class, boolean.class}, getTargetContext(), false));
                result.putString("stream", "PASS: queue diagnostics collected without changing records\n");
                finish(-1, result);
                return;
            }
            String space;
            try (Cursor cursor = resolver.query(DocumentsContract.buildChildDocumentsUri(authority, "cloud"), new String[]{"document_id", "flags"}, null, null, null)) {
                require(cursor.moveToFirst(), "No space"); space = cursor.getString(0);
                require((cursor.getInt(1) & DocumentsContract.Document.FLAG_DIR_SUPPORTS_CREATE) != 0, "Create not advertised");
            }
            if ("verify-recovered".equals(phase)) {
                byte[] expected = new byte[2 * 1024 * 1024 + 17];
                for (int i = 0; i < expected.length; i++) expected[i] = (byte) (i * 7 + 3);
                System.arraycopy(new byte[]{91, 92, 93, 94}, 0, expected, 13, 4);
                int verified = 0;
                try (Cursor folders = resolver.query(DocumentsContract.buildChildDocumentsUri(authority, space),
                        new String[]{"document_id", "_display_name"}, null, null, null)) {
                    while (folders.moveToNext()) {
                        if (!folders.getString(1).startsWith("native-write-")) continue;
                        try (Cursor children = resolver.query(DocumentsContract.buildChildDocumentsUri(authority, folders.getString(0)),
                                new String[]{"document_id", "_display_name", "_size"}, null, null, null)) {
                            while (children.moveToNext()) {
                                if (!"seek-save.bin".equals(children.getString(1)) || children.getLong(2) != expected.length) continue;
                                String id = children.getString(0);
                                require(find(id) == null, "Retained source still queued");
                                require(Arrays.equals(expected, remote(id)), "Recovered server bytes differ");
                                verified++;
                            }
                        }
                    }
                }
                require(verified == 1, "Expected one recovered pre-upgrade file, found " + verified);
                note("PASS: pre-upgrade retained recording is on the server with exact bytes and no pending source");
            } else if ("recover-writing".equals(phase)) {
                java.util.List<File> files = (java.util.List<File>) queue("records", new Class<?>[]{Context.class}, getTargetContext());
                String id = null;
                for (File file : files) {
                    JSONObject record = metadata(file);
                    if ("writing".equals(record.optString("state")) && record.getString("id").endsWith("/seek-save.bin")
                        && record.optLong("size") == 2 * 1024 * 1024 + 17 && find(record.getString("id")) != null) {
                        require(id == null, "Expected one known interrupted QA recording");
                        id = record.getString("id");
                    }
                }
                require(id != null, "Known interrupted QA recording missing");
                byte[] expected = new byte[2 * 1024 * 1024 + 17];
                for (int i = 0; i < expected.length; i++) expected[i] = (byte) (i * 7 + 3);
                System.arraycopy(new byte[]{91, 92, 93, 94}, 0, expected, 13, 4);
                queue("status", new Class<?>[]{Context.class, boolean.class}, getTargetContext(), true);
                uploaded(id, expected);
                note("PASS: bytes retained by the old AtomicFile failure recovered after upgrade");
            } else if ("recover".equals(phase)) {
                java.util.List<File> files = (java.util.List<File>) queue("records", new Class<?>[]{Context.class}, getTargetContext());
                String id = null;
                for (File file : files) { JSONObject record = metadata(file); if (record.getString("id").contains("offline-check-")) id = record.getString("id"); }
                require(id != null, "Missing offline copy");
                queue("status", new Class<?>[]{Context.class, boolean.class}, getTargetContext(), true);
                uploaded(id, "offline source retained".getBytes("UTF-8"));
                note("PASS: retained file uploaded after service recovery");
            } else if ("outage".equals(phase) || "lostack".equals(phase) || "identity".equals(phase)) {
                String name = "offline-check-" + System.currentTimeMillis() + ".bin";
                Uri uri = DocumentsContract.createDocument(resolver, DocumentsContract.buildDocumentUri(authority, space), "application/octet-stream", name);
                String id = DocumentsContract.getDocumentId(uri);
                byte[] bytes = !"lostack".equals(phase) ? "offline source retained".getBytes("UTF-8") : new byte[2 * 1024 * 1024 + 17];
                if ("lostack".equals(phase)) for (int i = 0; i < bytes.length; i++) bytes[i] = (byte) (i * 13 + 19);
                write(resolver, uri, bytes);
                boolean failed = false;
                for (int i = 0; i < 90; i++) {
                    File file = find(id);
                    require(file != null, "Failed upload discarded local source");
                    JSONObject record = metadata(file);
                    if (!record.optString("error").isEmpty()) { failed = true; break; }
                    Thread.sleep(500);
                }
                require(failed, "Synthetic failure not observed");
                File file = find(id);
                require(new File(file.getPath() + ".bin").length() == bytes.length, "Source truncated after failure");
                note("PASS: upload error retained exact local source");
                if ("identity".equals(phase)) {
                    Class<?> session = Class.forName("com.cloudstorage.mobile.documents.CloudSession");
                    Method read = session.getDeclaredMethod("read", Context.class); read.setAccessible(true);
                    Method save = session.getDeclaredMethod("save", Context.class, String.class); save.setAccessible(true);
                    JSONObject original = (JSONObject) read.invoke(null, getTargetContext());
                    try {
                        save.invoke(null, getTargetContext(), "{}");
                        require(find(id) == null, "Signed out state exposed previous account's draft");
                        JSONObject other = new JSONObject(original.toString()).put("userId", "other-test-account").put("token", "other-test-token");
                        save.invoke(null, getTargetContext(), other.toString());
                        require(find(id) == null, "Another account exposed previous draft");
                        JSONObject status = (JSONObject) queue("status", new Class<?>[]{Context.class, boolean.class}, getTargetContext(), false);
                        require(status.getInt("pending") == 0, "Another account exposed pending queue");
                        for (int i = 0; i < 30 && (Boolean) queue("isFlushing", new Class<?>[]{}); i++) Thread.sleep(100);
                        boolean retry = (Boolean) queue("flush", new Class<?>[]{Context.class, java.util.function.BooleanSupplier.class},
                            getTargetContext(), (java.util.function.BooleanSupplier) () -> false);
                        require(!retry, "Another account attempted to upload the previous queue");
                        require(new File(file.getPath() + ".bin").length() == bytes.length, "Account switch discarded source");
                    } finally { save.invoke(null, getTargetContext(), original.toString()); }
                    require(find(id) != null, "Same account could not restore its pending file");
                    note("PASS: logout and another account cannot read or upload the retained queue; original account restores it");
                }
                if ("lostack".equals(phase)) {
                    String uploadId = metadata(file).optString("uploadId");
                    require(!uploadId.isEmpty(), "No resumable upload ID");
                    Method json = Class.forName("com.cloudstorage.mobile.documents.CloudHttp").getDeclaredMethod(
                        "json", Context.class, String.class, String.class, JSONObject.class, String.class);
                    json.setAccessible(true);
                    JSONObject server = (JSONObject) json.invoke(null, getTargetContext(), "/v1/uploads/" + Uri.encode(uploadId), "GET", null, null);
                    long received = server.getLong("received_bytes");
                    require(received > 0 && received < bytes.length, "Server did not retain the unacknowledged block");
                    queue("status", new Class<?>[]{Context.class, boolean.class}, getTargetContext(), true);
                    uploaded(id, bytes);
                    note("PASS: lost acknowledgement resumed from server offset without byte corruption");
                }
            } else {
                Uri parent = DocumentsContract.createDocument(resolver, DocumentsContract.buildDocumentUri(authority, space), DocumentsContract.Document.MIME_TYPE_DIR, "native-write-" + System.currentTimeMillis());
                require(parent != null, "Directory creation failed");
                Uri file = DocumentsContract.createDocument(resolver, parent, "application/octet-stream", "seek-save.bin");
                String id = DocumentsContract.getDocumentId(file);
                byte[] expected = new byte[2 * 1024 * 1024 + 17];
                for (int i = 0; i < expected.length; i++) expected[i] = (byte) (i * 7 + 3);
                try (ParcelFileDescriptor.AutoCloseOutputStream output = new ParcelFileDescriptor.AutoCloseOutputStream(resolver.openFileDescriptor(file, "rw"))) {
                    output.write(expected);
                    output.getChannel().position(13);
                    byte[] header = {91, 92, 93, 94};
                    output.write(header);
                    System.arraycopy(header, 0, expected, 13, header.length);
                    output.getFD().sync();
                }
                uploaded(id, expected);
                note("PASS: folder/file creation, seekable write, resumable upload and exact server bytes");
                Uri duplicate = DocumentsContract.createDocument(resolver, parent, "application/octet-stream", "seek-save.bin");
                require(!DocumentsContract.getDocumentId(duplicate).equals(id), "Duplicate name replaced original");
                write(resolver, duplicate, new byte[]{1, 2, 3});
                uploaded(DocumentsContract.getDocumentId(duplicate), new byte[]{1, 2, 3});
                require(Arrays.equals(expected, remote(id)), "Duplicate create changed original file");
                byte[] tail = {101, 102, 103};
                try (ParcelFileDescriptor.AutoCloseOutputStream output = new ParcelFileDescriptor.AutoCloseOutputStream(resolver.openFileDescriptor(file, "wa"))) {
                    output.write(tail);
                }
                byte[] appended = Arrays.copyOf(expected, expected.length + tail.length);
                System.arraycopy(tail, 0, appended, expected.length, tail.length);
                uploaded(id, appended);
                note("PASS: duplicate names preserved original; append preserved existing bytes");
                Uri interrupted = DocumentsContract.createDocument(resolver, parent, "text/plain", "interrupted.txt");
                ParcelFileDescriptor descriptor = resolver.openFileDescriptor(interrupted, "w");
                byte[] partial = "interrupted recording".getBytes("UTF-8");
                android.system.Os.write(descriptor.getFileDescriptor(), partial, 0, partial.length);
                descriptor.closeWithError("synthetic interrupted writer");
                String interruptedId = DocumentsContract.getDocumentId(interrupted);
                for (int i = 0; i < 30 && !"interrupted".equals(metadata(find(interruptedId)).optString("state")); i++) Thread.sleep(100);
                require("interrupted".equals(metadata(find(interruptedId)).optString("state")), "Writer error was ignored");
                require(new File(find(interruptedId).getPath() + ".bin").length() == partial.length, "Interrupted source lost");
                queue("status", new Class<?>[]{Context.class, boolean.class}, getTargetContext(), true);
                uploaded(interruptedId, partial);
                note("PASS: interrupted write retained locally and recovered only on explicit retry");
            }
            result.putString("stream", "PASS: native write phase " + phase + "\n");
            finish(-1, result);
        } catch (Throwable error) {
            result.putString("stream", "FAIL: " + error.toString() + "\n");
            finish(0, result);
        }
    }
}

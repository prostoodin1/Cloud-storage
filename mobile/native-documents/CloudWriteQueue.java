package com.cloudstorage.mobile.documents;

import android.app.job.*;
import android.content.*;
import android.os.*;
import android.provider.DocumentsContract;
import android.util.AtomicFile;
import java.io.*;
import java.net.HttpURLConnection;
import java.security.MessageDigest;
import java.util.*;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.function.BooleanSupplier;
import org.json.*;

final class CloudWriteQueue {
    private static final Set<String> writers = ConcurrentHashMap.newKeySet();
    private static final AtomicBoolean flushing = new AtomicBoolean();
    static boolean isFlushing() { return flushing.get(); }
    private static final int JOB_ID = 0x43534455;
    private static File directory(Context context) {
        File directory = new File(context.getFilesDir(), "cloud-documents-writes");
        directory.mkdirs();
        return directory;
    }
    private static File data(File record) { return new File(record.getPath() + ".bin"); }
    // AtomicFile has no locking. On older Android, openRead() can restore the
    // .bak file while startWrite() is still in progress, discarding the commit.
    private static synchronized JSONObject read(File file) throws Exception {
        return new JSONObject(new String(new AtomicFile(file).readFully(), "UTF-8"));
    }
    private static synchronized void save(File file, JSONObject record) throws Exception {
        AtomicFile atomic = new AtomicFile(file);
        FileOutputStream output = atomic.startWrite();
        try { output.write(record.toString().getBytes("UTF-8")); atomic.finishWrite(output); }
        catch (Exception error) { atomic.failWrite(output); throw error; }
    }
    static synchronized List<File> records(Context context) {
        File[] files = directory(context).listFiles((dir, name) -> name.endsWith(".json"));
        return files == null ? new ArrayList<>() : Arrays.asList(files);
    }
    static File find(Context context, String id) throws Exception {
        String identity = CloudHttp.identity(CloudSession.read(context));
        for (File file : records(context)) {
            JSONObject record = read(file);
            if ("uploaded".equals(record.optString("state"))) continue;
            if (identity.equals(record.optString("identity")) && id.equals(record.optString("id"))) return file;
        }
        return null;
    }
    static JSONObject metadata(File file) throws Exception {
        JSONObject record = read(file);
        record.put("size", data(file).length());
        return record;
    }
    static synchronized boolean deleteNew(Context context, String id) throws Exception {
        File file = find(context, id);
        if (file == null || !"new".equals(read(file).optString("state")) || writers.contains(file.getName())) return false;
        new AtomicFile(file).delete();
        data(file).delete();
        notifyChanged(context, id);
        return true;
    }
    static List<JSONObject> children(Context context, String parent) throws Exception {
        List<JSONObject> result = new ArrayList<>();
        String identity = CloudHttp.identity(CloudSession.read(context));
        for (File file : records(context)) {
            JSONObject record = metadata(file);
            if ("uploaded".equals(record.optString("state"))) continue;
            String id = record.getString("id");
            int colon = id.indexOf(':');
            int slash = id.lastIndexOf('/');
            String ownParent = slash > colon ? id.substring(0, slash) : id.substring(0, colon + 1);
            if (identity.equals(record.optString("identity")) && parent.equals(ownParent)) result.add(record);
        }
        return result;
    }
    static synchronized File create(Context context, String id, String mime, boolean fresh) throws Exception {
        if (CloudSession.read(context).optString("userId").isEmpty()) throw new IOException("Откройте приложение Cloud Storage для подтверждения аккаунта");
        if (find(context, id) != null) throw new IOException("Файл ещё отправляется в облако");
        File record = new File(directory(context), UUID.randomUUID().toString() + ".json");
        if (!data(record).createNewFile()) throw new IOException("Не удалось сохранить файл на телефоне");
        JSONObject value = new JSONObject().put("id", id).put("mime", mime).put("fresh", fresh)
            .put("identity", CloudHttp.identity(CloudSession.read(context))).put("state", "new");
        try { save(record, value); } catch (Exception error) { data(record).delete(); throw error; }
        return record;
    }
    static void notifyChanged(Context context, String id) {
        String authority = context.getPackageName() + ".documents";
        context.getContentResolver().notifyChange(DocumentsContract.buildDocumentUri(authority, id), null);
        int colon = id.indexOf(':');
        if (colon < 0) return;
        int slash = id.lastIndexOf('/');
        String parent = slash > colon ? id.substring(0, slash) : id.substring(0, colon + 1);
        context.getContentResolver().notifyChange(DocumentsContract.buildChildDocumentsUri(authority, parent), null);
    }
    static ParcelFileDescriptor openRead(File record) throws Exception {
        return ParcelFileDescriptor.open(data(record), ParcelFileDescriptor.MODE_READ_ONLY);
    }
    static ParcelFileDescriptor openWrite(Context context, String id, String mime, String mode, CancellationSignal cancellation) throws Exception {
        if (cancellation != null) cancellation.throwIfCanceled();
        int flags = ParcelFileDescriptor.parseMode(mode);
        File record;
        synchronized (CloudWriteQueue.class) {
            record = find(context, id);
            if (record == null) record = create(context, id, mime, false);
            JSONObject value = read(record);
            if (!"new".equals(value.getString("state")) || !writers.add(record.getName()))
                throw new IOException("Предыдущая запись ещё не отправлена");
        }
        final File target = record;
        boolean opened = false;
        HandlerThread closer = new HandlerThread("cloud-document-close");
        try {
            JSONObject value = read(record);
            if (!value.getBoolean("fresh") && (flags & ParcelFileDescriptor.MODE_TRUNCATE) == 0) {
                HttpURLConnection connection = CloudHttp.connect(context, CloudHttp.fileRoute(id), value.getString("identity"));
                try (InputStream input = connection.getInputStream(); OutputStream output = new FileOutputStream(data(record))) {
                    byte[] buffer = new byte[65536];
                    int count;
                    while ((count = input.read(buffer)) != -1) {
                        if (cancellation != null) cancellation.throwIfCanceled();
                        if (Thread.currentThread().isInterrupted()) throw new IOException("Cancelled");
                        if (data(record).getUsableSpace() < count + 16 * 1024 * 1024) throw new IOException("Недостаточно места на телефоне");
                        output.write(buffer, 0, count);
                    }
                } finally { connection.disconnect(); }
            }
            value.put("state", "writing");
            save(record, value);
            if (cancellation != null) cancellation.throwIfCanceled();
            closer.start();
            ParcelFileDescriptor descriptor = ParcelFileDescriptor.open(data(record), flags,
                new Handler(closer.getLooper()), error -> {
                    try {
                        IOException closeError = error;
                        if (closeError == null) {
                            try (RandomAccessFile stored = new RandomAccessFile(data(target), "rw")) { stored.getFD().sync(); }
                            catch (IOException syncError) { closeError = syncError; }
                        }
                        JSONObject closed = read(target);
                        closed.put("state", closeError == null ? "ready" : "interrupted");
                        if (closeError != null) closed.put("error", "Запись прервана; локальная копия сохранена");
                        save(target, closed);
                        notifyChanged(context, id);
                        if (closeError == null) schedule(context);
                    } catch (Exception ignored) {
                        // The writing record and bytes survive; recovery never deletes them.
                    } finally { writers.remove(target.getName()); closer.quitSafely(); }
                });
            opened = true;
            return descriptor;
        } finally {
            if (!opened) {
                closer.quitSafely();
                writers.remove(target.getName());
                JSONObject failed = read(target);
                failed.put("state", "interrupted").put("error", "Открытие записи прервано; локальная копия сохранена");
                save(target, failed);
            }
        }
    }
    static void schedule(Context context) {
        JobScheduler scheduler = context.getSystemService(JobScheduler.class);
        scheduler.schedule(new JobInfo.Builder(JOB_ID, new ComponentName(context, CloudUploadJob.class))
            .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY).setPersisted(true)
            .setBackoffCriteria(30_000, JobInfo.BACKOFF_POLICY_EXPONENTIAL).build());
    }
    static JSONObject status(Context context, boolean recover) throws Exception {
        String identity = CloudHttp.identity(CloudSession.read(context));
        int pending = 0, interrupted = 0;
        String error = "";
        for (File file : records(context)) {
            JSONObject record = read(file);
            if (!identity.equals(record.optString("identity"))) continue;
            String state = record.optString("state");
            boolean unfinished = "interrupted".equals(state) || ("writing".equals(state) && !writers.contains(file.getName()));
            if (unfinished && recover) { record.put("state", "ready"); save(file, record); unfinished = false; }
            if (unfinished) interrupted++;
            else if (!"new".equals(state)) pending++;
            if (!record.optString("error").isEmpty()) error = record.getString("error");
        }
        if (recover) schedule(context);
        return new JSONObject().put("pending", pending).put("interrupted", interrupted).put("error", error);
    }
    static boolean flush(Context context, BooleanSupplier stopped) {
        if (!flushing.compareAndSet(false, true)) return true;
        boolean retry = false;
        try {
            String identity = CloudHttp.identity(CloudSession.read(context));
            for (File file : records(context)) {
                if (stopped.getAsBoolean()) return true;
                JSONObject record = read(file);
                if ("uploaded".equals(record.optString("state"))) {
                    cleanup(file);
                    continue;
                }
                if (!identity.equals(record.optString("identity")) || !"ready".equals(record.optString("state"))) continue;
                try {
                    upload(context, file, record, stopped);
                    record.put("state", "uploaded");
                    save(file, record);
                    notifyChanged(context, record.getString("id"));
                    cleanup(file);
                } catch (Exception error) {
                    retry = true;
                    record.put("error", "Не удалось отправить файл; копия сохранена на телефоне");
                    save(file, record);
                }
            }
        } catch (Exception error) { retry = true; }
        finally { flushing.set(false); }
        return retry;
    }
    private static synchronized void cleanup(File file) throws IOException {
        File bytes = data(file);
        if (bytes.exists() && !bytes.delete()) throw new IOException("Local cleanup pending");
        new AtomicFile(file).delete();
        if (file.exists()) throw new IOException("Local cleanup pending");
    }
    private static void upload(Context context, File file, JSONObject record, BooleanSupplier stopped) throws Exception {
        String identity = record.getString("identity");
        String[] parts = record.getString("id").split(":", 2);
        long size = data(file).length();
        MessageDigest digest = MessageDigest.getInstance("SHA-256");
        try (InputStream input = new FileInputStream(data(file))) {
            byte[] buffer = new byte[65536];
            int count;
            while ((count = input.read(buffer)) != -1) {
                if (stopped.getAsBoolean()) throw new IOException("Stopped");
                digest.update(buffer, 0, count);
            }
        }
        String sha256 = CloudHttp.hex(digest.digest());
        if (!record.optString("sha256", sha256).equals(sha256)) throw new IOException("Local file changed");
        record.put("sha256", sha256);
        JSONObject upload;
        if (record.optString("uploadId").isEmpty()) {
            upload = CloudHttp.json(context, "/v1/spaces/" + CloudHttp.encode(parts[0]) + "/uploads", "POST",
                new JSONObject().put("logical_path", parts[1]).put("size_bytes", size)
                    .put("content_type", record.getString("mime")).put("sha256", sha256), identity);
            record.put("uploadId", upload.getString("id"));
            save(file, record);
        } else {
            try {
                upload = CloudHttp.json(context, "/v1/uploads/" + CloudHttp.encode(record.getString("uploadId")), "GET", null, identity);
            } catch (CloudHttp.HttpError error) {
                if (error.status == 404 || error.status == 410) {
                    record.remove("uploadId");
                    save(file, record);
                }
                throw error;
            }
        }
        String route = "/v1/uploads/" + CloudHttp.encode(record.getString("uploadId"));
        long offset = upload.getLong("received_bytes");
        if (offset < 0 || offset > size) throw new IOException("Invalid upload offset");
        int chunkSize = Math.max(1, Math.min(1024 * 1024, upload.optInt("max_chunk_bytes", 256 * 1024)));
        try (RandomAccessFile input = new RandomAccessFile(data(file), "r")) {
            input.seek(offset);
            byte[] buffer = new byte[chunkSize];
            while (offset < size) {
                if (stopped.getAsBoolean()) throw new IOException("Stopped");
                int count = (int) Math.min(buffer.length, size - offset);
                input.readFully(buffer, 0, count);
                HttpURLConnection connection = CloudHttp.connect(context, route, identity);
                try {
                    connection.setRequestMethod("PATCH");
                    connection.setRequestProperty("Content-Type", "application/offset+octet-stream");
                    connection.setRequestProperty("Upload-Offset", Long.toString(offset));
                    connection.setFixedLengthStreamingMode(count);
                    connection.setDoOutput(true);
                    try (OutputStream output = connection.getOutputStream()) { output.write(buffer, 0, count); }
                    long confirmed = CloudHttp.response(connection).getLong("received_bytes");
                    if (confirmed != offset + count) throw new IOException("Invalid upload acknowledgement");
                    offset = confirmed;
                } finally { connection.disconnect(); }
            }
        }
        for (int attempt = 0; attempt < 60; attempt++) {
            if (stopped.getAsBoolean()) throw new IOException("Stopped");
            JSONObject completed = CloudHttp.json(context, route + "/complete", "POST", new JSONObject(), identity);
            if (!completed.optBoolean("completion_pending")) {
                if (completed.getLong("size_bytes") != size || !sha256.equals(completed.getString("sha256")))
                    throw new IOException("Server verification differs");
                return;
            }
            Thread.sleep(2000);
        }
        throw new IOException("Verification pending");
    }
}

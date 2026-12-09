package com.cloudstorage.mobile.documents;

import android.database.Cursor;
import android.database.MatrixCursor;
import android.os.CancellationSignal;
import android.os.Bundle;
import android.os.ParcelFileDescriptor;
import android.os.ProxyFileDescriptorCallback;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.storage.StorageManager;
import android.system.ErrnoException;
import android.system.OsConstants;
import android.provider.DocumentsContract;
import android.provider.DocumentsProvider;
import android.webkit.MimeTypeMap;
import java.io.*;
import java.net.*;
import java.util.concurrent.*;
import java.util.Map;
import java.util.HashMap;
import org.json.*;

public class CloudDocumentsProvider extends DocumentsProvider {
    private static final String[] ROOTS = {"root_id", "document_id", "title", "summary", "flags", "mime_types", "icon"};
    private static final String[] DOCUMENTS = {"document_id", "_display_name", "mime_type", "flags", "_size"};
    private final ExecutorService network = Executors.newFixedThreadPool(3);
    public boolean onCreate() { return true; }
    private <T> T call(Callable<T> action) throws FileNotFoundException {
        return call(action, 35);
    }
    private <T> T call(Callable<T> action, int seconds) throws FileNotFoundException {
        Future<T> work = network.submit(action);
        try { return work.get(seconds, TimeUnit.SECONDS); }
        catch (Exception error) {
            work.cancel(true);
            FileNotFoundException failure = new FileNotFoundException("Облако недоступно");
            Throwable cause = error instanceof ExecutionException ? error.getCause() : error;
            android.util.Log.w("CloudDocuments", "Document request failed (" + cause.getClass().getSimpleName() + ")");
            failure.initCause(cause);
            throw failure;
        }
    }
    private HttpURLConnection connect(String route) throws Exception {
        JSONObject session = CloudIdentity.renew(getContext(), CloudSession.read(getContext()));
        String base = session.optString("serverUrl");
        URL url = new URL(base + route);
        if (!"https".equals(url.getProtocol())) throw new IOException("HTTPS required");
        HttpURLConnection connection = (HttpURLConnection) url.openConnection();
        CloudTls.configure(getContext(), connection);
        connection.setConnectTimeout(10000);
        connection.setReadTimeout(20000);
        connection.setInstanceFollowRedirects(false);
        connection.setRequestProperty("Authorization", "Bearer " + session.getString("token"));
        String remote = session.optString("remoteSession");
        if (!remote.isEmpty()) connection.setRequestProperty("X-Cloud-Remote-Session", remote);
        return connection;
    }
    private JSONArray array(String route) throws Exception {
        HttpURLConnection connection = connect(route);
        try (InputStream stream = connection.getInputStream()) {
            ByteArrayOutputStream bytes = new ByteArrayOutputStream();
            byte[] buffer = new byte[8192];
            int count;
            while ((count = stream.read(buffer)) != -1) {
                if (bytes.size() + count > 8 * 1024 * 1024) throw new IOException("Listing too large");
                bytes.write(buffer, 0, count);
            }
            return new JSONArray(bytes.toString("UTF-8"));
        } finally { connection.disconnect(); }
    }
    private static String encode(String text) throws Exception {
        return URLEncoder.encode(text, "UTF-8").replace("+", "%20");
    }
    private void row(MatrixCursor cursor, String id, String name, boolean directory, long size, String mime) {
        row(cursor, id, name, directory, size, mime, 0);
    }
    private void row(MatrixCursor cursor, String id, String name, boolean directory, long size, String mime, int flags) {
        Map<String, Object> values = new HashMap<>();
        values.put("document_id", id);
        values.put("_display_name", name);
        values.put("mime_type", directory ? DocumentsContract.Document.MIME_TYPE_DIR : mime);
        values.put("flags", flags);
        values.put("_size", directory ? null : size);
        addRow(cursor, values);
    }
    private void addRow(MatrixCursor cursor, Map<String, Object> values) {
        Object[] cells = new Object[cursor.getColumnCount()];
        String[] columns = cursor.getColumnNames();
        for (int i = 0; i < columns.length; i++) cells[i] = values.get(columns[i]);
        cursor.addRow(cells);
    }
    public Cursor queryRoots(String[] projection) {
        MatrixCursor cursor = new MatrixCursor(projection == null ? ROOTS : projection);
        try {
            JSONObject session = CloudSession.read(getContext());
            Map<String, Object> values = new HashMap<>();
            values.put("root_id", "cloud");
            values.put("document_id", "cloud");
            values.put("title", session.optString("serverName", "Cloud Storage"));
            values.put("summary", session.optString("token").isEmpty() ? "Войдите в аккаунт в приложении Cloud Storage" : "Файлы вашего облака");
            values.put("flags", DocumentsContract.Root.FLAG_SUPPORTS_IS_CHILD | DocumentsContract.Root.FLAG_SUPPORTS_CREATE);
            values.put("mime_types", "*/*");
            values.put("icon", getContext().getApplicationInfo().icon);
            addRow(cursor, values);
        } catch (Exception ignored) { }
        return cursor;
    }
    public Cursor queryChildDocuments(String parent, String[] projection, String sort) throws FileNotFoundException {
        return call(() -> {
            MatrixCursor cursor = new MatrixCursor(projection == null ? DOCUMENTS : projection);
            if (CloudSession.read(getContext()).optString("token").isEmpty()) {
                Bundle extras = new Bundle();
                extras.putString(DocumentsContract.EXTRA_INFO, "Войдите в аккаунт в приложении Cloud Storage");
                cursor.setExtras(extras);
                return cursor;
            }
            if ("cloud".equals(parent)) {
                JSONArray spaces = array("/v1/spaces");
                for (int i = 0; i < spaces.length(); i++) {
                    JSONObject space = spaces.getJSONObject(i);
                    row(cursor, space.getString("id") + ":", space.getString("name"), true, 0, "",
                        space.optBoolean("can_upload") ? DocumentsContract.Document.FLAG_DIR_SUPPORTS_CREATE : 0);
                }
            } else {
                String[] parts = parent.split(":", 2);
                java.util.List<JSONObject> local = CloudWriteQueue.children(getContext(), parent);
                JSONArray entries;
                JSONObject grant;
                try {
                    entries = array("/v1/spaces/" + encode(parts[0]) + "/entries?directory=" + encode(parts[1]));
                    grant = permissions(parts[0]);
                } catch (Exception offline) {
                    if (local.isEmpty()) throw offline;
                    entries = new JSONArray();
                    grant = new JSONObject();
                    Bundle extras = new Bundle();
                    extras.putString(DocumentsContract.EXTRA_INFO, "Нет соединения. Показаны сохранённые на телефоне файлы.");
                    cursor.setExtras(extras);
                }
                java.util.Set<String> localIds = new java.util.HashSet<>();
                for (JSONObject record : local) localIds.add(record.getString("id"));
                for (int i = 0; i < entries.length(); i++) {
                    JSONObject entry = entries.getJSONObject(i);
                    String name = entry.getString("name");
                    String path = parts[1].isEmpty() ? name : parts[1] + "/" + name;
                    String id = parts[0] + ":" + path;
                    if (localIds.contains(id)) continue;
                    boolean directory = "directory".equals(entry.getString("type"));
                    int flags = directory ? (grant.optBoolean("can_upload") ? DocumentsContract.Document.FLAG_DIR_SUPPORTS_CREATE : 0)
                        : (grant.optBoolean("can_upload") && grant.optBoolean("can_modify") ? DocumentsContract.Document.FLAG_SUPPORTS_WRITE : 0);
                    row(cursor, id, name, directory, entry.optLong("size_bytes"), entry.optString("content_type", "application/octet-stream"), flags);
                }
                for (JSONObject record : local) {
                    String id = record.getString("id");
                    String name = id.substring(Math.max(id.lastIndexOf('/'), id.indexOf(':')) + 1);
                    row(cursor, id, name, false, record.getLong("size"), record.getString("mime"),
                        "new".equals(record.getString("state")) ? DocumentsContract.Document.FLAG_SUPPORTS_WRITE : 0);
                }
            }
            cursor.setNotificationUri(getContext().getContentResolver(),
                DocumentsContract.buildChildDocumentsUri(getContext().getPackageName() + ".documents", parent));
            return cursor;
        });
    }
    public Cursor queryDocument(String id, String[] projection) throws FileNotFoundException {
        MatrixCursor cursor = new MatrixCursor(projection == null ? DOCUMENTS : projection);
        if ("cloud".equals(id)) { row(cursor, id, "Cloud Storage", true, 0, ""); return cursor; }
        try {
            File local = CloudWriteQueue.find(getContext(), id);
            if (local != null) {
                JSONObject record = CloudWriteQueue.metadata(local);
                String name = id.substring(Math.max(id.lastIndexOf('/'), id.indexOf(':')) + 1);
                row(cursor, id, name, false, record.getLong("size"), record.getString("mime"),
                    "new".equals(record.getString("state")) ? DocumentsContract.Document.FLAG_SUPPORTS_WRITE : 0);
                return cursor;
            }
        } catch (Exception error) { throw new FileNotFoundException("Локальная копия недоступна"); }
        String[] parts = id.split(":", 2);
        if (parts.length != 2) throw new FileNotFoundException();
        String path = parts[1];
        String parent = parts[0] + ":" + (path.contains("/") ? path.substring(0, path.lastIndexOf('/')) : "");
        if (path.isEmpty()) parent = "cloud";
        try (Cursor children = queryChildDocuments(parent, null, (String) null)) {
            while (children.moveToNext()) {
                if (id.equals(children.getString(0))) {
                    row(cursor, id, children.getString(1), DocumentsContract.Document.MIME_TYPE_DIR.equals(children.getString(2)),
                        children.getLong(4), children.getString(2), children.getInt(3));
                    return cursor;
                }
            }
        }
        throw new FileNotFoundException();
    }
    public boolean isChildDocument(String parent, String child) {
        return !parent.equals(child) && ("cloud".equals(parent) || child.startsWith(parent.endsWith(":") ? parent : parent + "/"));
    }
    private JSONObject permissions(String spaceId) throws Exception {
        JSONArray spaces = array("/v1/spaces");
        for (int i = 0; i < spaces.length(); i++) {
            JSONObject space = spaces.getJSONObject(i);
            if (spaceId.equals(space.getString("id"))) return space;
        }
        throw new FileNotFoundException("Хранилище недоступно");
    }
    public synchronized String createDocument(String parent, String mime, String displayName) throws FileNotFoundException {
        return call(() -> {
            String[] parts = parent.split(":", 2);
            if (parts.length != 2 || displayName == null || displayName.trim().isEmpty()
                || displayName.contains("/") || displayName.contains("\\") || displayName.contains("\0")
                || ".".equals(displayName) || "..".equals(displayName)) throw new IOException("Неверное имя файла");
            if (!permissions(parts[0]).optBoolean("can_upload")) throw new IOException("Нет права записи");
            java.util.Set<String> names = new java.util.HashSet<>();
            JSONArray entries = array("/v1/spaces/" + encode(parts[0]) + "/entries?directory=" + encode(parts[1]));
            for (int i = 0; i < entries.length(); i++) names.add(entries.getJSONObject(i).getString("name"));
            for (JSONObject record : CloudWriteQueue.children(getContext(), parent)) {
                String id = record.getString("id");
                names.add(id.substring(Math.max(id.lastIndexOf('/'), id.indexOf(':')) + 1));
            }
            String name = displayName;
            for (int suffix = 2; names.contains(name); suffix++) {
                if (suffix > 10000) throw new IOException("Слишком много одинаковых имён");
                int dot = displayName.lastIndexOf('.');
                name = dot > 0 ? displayName.substring(0, dot) + " (" + suffix + ")" + displayName.substring(dot)
                    : displayName + " (" + suffix + ")";
            }
            String path = parts[1].isEmpty() ? name : parts[1] + "/" + name;
            String id = parts[0] + ":" + path;
            if (DocumentsContract.Document.MIME_TYPE_DIR.equals(mime)) {
                CloudHttp.json(getContext(), "/v1/spaces/" + encode(parts[0]) + "/directories", "POST",
                    new JSONObject().put("logical_path", path), null);
            } else {
                CloudWriteQueue.create(getContext(), id, mime == null ? "application/octet-stream" : mime, true);
            }
            CloudWriteQueue.notifyChanged(getContext(), id);
            return id;
        });
    }
    public void deleteDocument(String id) throws FileNotFoundException {
        try {
            if (!CloudWriteQueue.deleteNew(getContext(), id)) throw new IOException("Файл уже записывается или отправляется");
        } catch (Exception error) { throw new FileNotFoundException("Не удалось удалить локальный черновик"); }
    }
    public ParcelFileDescriptor openDocument(String id, String mode, CancellationSignal cancellation) throws FileNotFoundException {
        if (!"r".equals(mode)) {
            return call(() -> {
                String[] parts = id.split(":", 2);
                if (parts.length != 2 || parts[1].isEmpty()) throw new FileNotFoundException();
                JSONObject grant = permissions(parts[0]);
                File local = CloudWriteQueue.find(getContext(), id);
                boolean fresh = local != null && CloudWriteQueue.metadata(local).optBoolean("fresh");
                if (!grant.optBoolean("can_upload") || (!fresh && !grant.optBoolean("can_modify"))) throw new IOException("Нет права изменения файла");
                String mime = "application/octet-stream";
                if (local != null) mime = CloudWriteQueue.metadata(local).getString("mime");
                else {
                    int slash = parts[1].lastIndexOf('/');
                    String directory = slash < 0 ? "" : parts[1].substring(0, slash);
                    String name = parts[1].substring(slash + 1);
                    JSONArray entries = array("/v1/spaces/" + encode(parts[0]) + "/entries?directory=" + encode(directory));
                    boolean found = false;
                    for (int i = 0; i < entries.length(); i++) {
                        JSONObject entry = entries.getJSONObject(i);
                        if (name.equals(entry.getString("name")) && "file".equals(entry.getString("type"))) {
                            mime = entry.optString("content_type", "application/octet-stream");
                            found = true;
                            break;
                        }
                    }
                    if (!found) throw new FileNotFoundException();
                }
                return CloudWriteQueue.openWrite(getContext(), id, mime, mode, cancellation);
            }, 1200);
        }
        try {
            File local = CloudWriteQueue.find(getContext(), id);
            if (local != null) return CloudWriteQueue.openRead(local);
            if (android.os.Build.VERSION.SDK_INT < 26) {
                return call(() -> openCachedDocument(id, cancellation), 1200);
            }
            String[] parts = id.split(":", 2);
            if (parts.length != 2 || parts[1].isEmpty()) throw new FileNotFoundException();
            long fileSize;
            try (Cursor metadata = queryDocument(id, null)) {
                if (!metadata.moveToFirst() || DocumentsContract.Document.MIME_TYPE_DIR.equals(metadata.getString(2)))
                    throw new FileNotFoundException();
                fileSize = metadata.getLong(4);
            }
            final long size = fileSize;
            final String session = CloudHttp.identity(CloudSession.read(getContext()));
            StringBuilder path = new StringBuilder();
            for (String segment : parts[1].split("/")) {
                if (path.length() > 0) path.append("/");
                path.append(encode(segment));
            }
            final String route = "/v1/spaces/" + encode(parts[0]) + "/files/" + path;
            HandlerThread reader = new HandlerThread("cloud-document-reader");
            reader.start();
            try {
                StorageManager storage = getContext().getSystemService(StorageManager.class);
                return storage.openProxyFileDescriptor(ParcelFileDescriptor.MODE_READ_ONLY, new ProxyFileDescriptorCallback() {
                    private String etag;
                    public long onGetSize() { return size; }
                    public int onRead(long offset, int requested, byte[] data) throws ErrnoException {
                        if (offset >= size) return 0;
                        HttpURLConnection connection = null;
                        try {
                            if (cancellation != null) cancellation.throwIfCanceled();
                            if (!session.equals(CloudHttp.identity(CloudSession.read(getContext())))) throw new IOException("Session changed");
                            int length = (int) Math.min(Math.min(requested, data.length), size - offset);
                            connection = connect(route);
                            connection.setRequestProperty("Range", "bytes=" + offset + "-" + (offset + length - 1));
                            if (connection.getResponseCode() != 206) throw new IOException("Range unavailable");
                            String range = "bytes " + offset + "-" + (offset + length - 1) + "/" + size;
                            if (!range.equals(connection.getHeaderField("Content-Range"))) throw new IOException("File changed");
                            String current = connection.getHeaderField("ETag");
                            if (current == null || (etag != null && !etag.equals(current))) throw new IOException("File changed");
                            etag = current;
                            try (InputStream input = connection.getInputStream()) {
                                int received = 0;
                                while (received < length) {
                                    if (cancellation != null) cancellation.throwIfCanceled();
                                    int count = input.read(data, received, length - received);
                                    if (count < 0) throw new EOFException();
                                    received += count;
                                }
                                return received;
                            }
                        } catch (Exception error) {
                            throw new ErrnoException("cloud read", OsConstants.EIO);
                        } finally { if (connection != null) connection.disconnect(); }
                    }
                    public void onRelease() { reader.quitSafely(); }
                }, new Handler(reader.getLooper()));
            } catch (Exception error) { reader.quitSafely(); throw error; }
        } catch (Exception error) { throw new FileNotFoundException("Не удалось открыть файл в облаке"); }
    }
    private ParcelFileDescriptor openCachedDocument(String id, CancellationSignal cancellation) throws Exception {
        // ProxyFileDescriptor is available from Android 8; Android 7 uses a
        // private, verified temporary copy and still receives a seekable FD.
        File cached = File.createTempFile("cloud-document-", ".tmp", getContext().getCacheDir());
        HttpURLConnection connection = connect(CloudHttp.fileRoute(id));
        try {
            java.security.MessageDigest digest = java.security.MessageDigest.getInstance("SHA-256");
            long expected = connection.getContentLengthLong();
            String etag = connection.getHeaderField("ETag");
            long received = 0;
            try (InputStream input = connection.getInputStream(); OutputStream output = new FileOutputStream(cached)) {
                byte[] buffer = new byte[65536];
                int count;
                while ((count = input.read(buffer)) != -1) {
                    if (cancellation != null) cancellation.throwIfCanceled();
                    if (Thread.currentThread().isInterrupted()) throw new IOException("Cancelled");
                    if (cached.getUsableSpace() < count + 16 * 1024 * 1024) throw new IOException("Недостаточно места");
                    digest.update(buffer, 0, count);
                    output.write(buffer, 0, count);
                    received += count;
                }
            }
            if (received != expected || !("\"sha256:" + CloudHttp.hex(digest.digest()) + "\"").equals(etag))
                throw new IOException("File verification failed");
            return ParcelFileDescriptor.open(cached, ParcelFileDescriptor.MODE_READ_ONLY);
        } finally { connection.disconnect(); cached.delete(); }
    }
}

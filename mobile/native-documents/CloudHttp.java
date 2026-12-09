package com.cloudstorage.mobile.documents;

import android.content.Context;
import java.io.*;
import java.net.*;
import java.security.MessageDigest;
import org.json.JSONObject;

final class CloudHttp {
    static final class HttpError extends IOException {
        final int status;
        HttpError(int status) { super("Сервер отклонил передачу (" + status + ")"); this.status = status; }
    }
    static String encode(String text) throws Exception {
        return URLEncoder.encode(text, "UTF-8").replace("+", "%20");
    }
    static String identity(JSONObject session) throws Exception {
        return hex(MessageDigest.getInstance("SHA-256").digest(
            (session.optString("serverUrl") + "\n" + (session.optString("userId").isEmpty()
                ? "token:" + session.optString("token") : "account:" + session.getString("userId"))).getBytes("UTF-8")));
    }
    static String hex(byte[] bytes) {
        StringBuilder result = new StringBuilder();
        for (byte value : bytes) result.append(String.format(java.util.Locale.ROOT, "%02x", value & 255));
        return result.toString();
    }
    static HttpURLConnection connect(Context context, String route, String identity) throws Exception {
        JSONObject session = CloudIdentity.renew(context, CloudSession.read(context));
        if (session.optString("token").isEmpty() || (identity != null && !identity.equals(identity(session))))
            throw new IOException("Подключение к облаку изменилось");
        if (!route.startsWith("/v1/")) throw new IOException("Invalid API route");
        URL url = new URL(session.getString("serverUrl") + route);
        if (!"https".equals(url.getProtocol())) throw new IOException("HTTPS required");
        HttpURLConnection connection = (HttpURLConnection) url.openConnection();
        CloudTls.configure(context, connection);
        connection.setConnectTimeout(10000);
        connection.setReadTimeout(60000);
        connection.setInstanceFollowRedirects(false);
        connection.setRequestProperty("Authorization", "Bearer " + session.getString("token"));
        String remote = session.optString("remoteSession");
        if (!remote.isEmpty()) connection.setRequestProperty("X-Cloud-Remote-Session", remote);
        return connection;
    }
    static JSONObject response(HttpURLConnection connection) throws Exception {
        int status = connection.getResponseCode();
        if (status < 200 || status >= 300) throw new HttpError(status);
        try (InputStream input = connection.getInputStream()) {
            ByteArrayOutputStream bytes = new ByteArrayOutputStream();
            byte[] buffer = new byte[8192];
            int count;
            while ((count = input.read(buffer)) != -1) {
                if (bytes.size() + count > 1024 * 1024) throw new IOException("Response too large");
                bytes.write(buffer, 0, count);
            }
            return bytes.size() == 0 ? new JSONObject() : new JSONObject(bytes.toString("UTF-8"));
        }
    }
    static JSONObject json(Context context, String route, String method, JSONObject body, String identity) throws Exception {
        HttpURLConnection connection = connect(context, route, identity);
        try {
            connection.setRequestMethod(method);
            if (body != null) {
                byte[] bytes = body.toString().getBytes("UTF-8");
                connection.setRequestProperty("Content-Type", "application/json");
                connection.setFixedLengthStreamingMode(bytes.length);
                connection.setDoOutput(true);
                try (OutputStream output = connection.getOutputStream()) { output.write(bytes); }
            }
            return response(connection);
        } finally { connection.disconnect(); }
    }
    static String fileRoute(String id) throws Exception {
        String[] parts = id.split(":", 2);
        if (parts.length != 2 || parts[0].isEmpty() || parts[1].isEmpty()) throw new IOException("Invalid file ID");
        StringBuilder path = new StringBuilder();
        for (String segment : parts[1].split("/")) {
            if (path.length() > 0) path.append('/');
            path.append(encode(segment));
        }
        return "/v1/spaces/" + encode(parts[0]) + "/files/" + path;
    }
}

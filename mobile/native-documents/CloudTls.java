package com.cloudstorage.mobile.documents;

import android.content.Context;
import com.facebook.react.modules.network.OkHttpClientProvider;
import java.io.*;
import java.net.*;
import java.security.MessageDigest;
import java.security.cert.*;
import java.util.*;
import java.util.concurrent.ConcurrentHashMap;
import javax.net.ssl.*;
import okhttp3.*;
import okio.*;

/** Pins are scoped to one HTTPS origin in this application's private storage.
 * Unregistered origins continue to use the platform trust store. */
public final class CloudTls {
    private static final String STORE = "cloud-certificate-pins";
    private static final Map<String, SSLSocketFactory> factories = new ConcurrentHashMap<>();
    private static final Map<Call, HttpURLConnection> active = new ConcurrentHashMap<>();

    private static String origin(URL url) throws IOException {
        if (!"https".equalsIgnoreCase(url.getProtocol()) || url.getHost().isEmpty()
            || url.getUserInfo() != null || url.getRef() != null)
            throw new IOException("Нужен HTTPS-адрес облака без логина и пароля");
        int port = url.getPort() < 0 ? 443 : url.getPort();
        if (port < 1 || port > 65535) throw new IOException("Некорректный порт облака");
        return "https://" + url.getHost().toLowerCase(Locale.ROOT) + ":" + port;
    }
    static String pin(Context context, String address) throws IOException {
        URL url = new URL(address);
        // HTTP loopback development requests have no TLS pin. Never upgrade or
        // downgrade a registered HTTPS origin by matching only its hostname.
        if (!"https".equalsIgnoreCase(url.getProtocol())) return "";
        String value;
        try { value = context.getSharedPreferences(STORE, 0).getString(origin(url), ""); }
        catch (RuntimeException error) { throw new IOException("Повреждён отпечаток сертификата", error); }
        if (!value.isEmpty() && !value.matches("[a-f0-9]{64}")) throw new IOException("Повреждён отпечаток сертификата");
        return value;
    }
    static synchronized void setPin(Context context, String address, String value) throws Exception {
        URL url = new URL(address);
        String key = origin(url);
        if (!(url.getPath().isEmpty() || "/".equals(url.getPath())) || url.getQuery() != null)
            throw new IOException("Нужен адрес облака без пути и параметров");
        String normalized = value.replace(":", "").trim().toLowerCase(Locale.ROOT);
        // A code without a pin is not permission to remove an existing pin.
        if (normalized.isEmpty()) return;
        if (!normalized.matches("[a-f0-9]{64}")) throw new IOException("Некорректный отпечаток сертификата");
        if (!context.getSharedPreferences(STORE, 0).edit().putString(key, normalized).commit())
            throw new IOException("Не удалось сохранить сертификат облака");
    }
    private static boolean matches(java.security.cert.Certificate certificate, String fingerprint) throws Exception {
        byte[] expected = new byte[32];
        for (int i = 0; i < expected.length; i++) expected[i] = (byte) Integer.parseInt(fingerprint.substring(i * 2, i * 2 + 2), 16);
        return MessageDigest.isEqual(expected, MessageDigest.getInstance("SHA-256").digest(certificate.getEncoded()));
    }
    private static SSLSocketFactory factory(String fingerprint) throws Exception {
        SSLSocketFactory existing = factories.get(fingerprint);
        if (existing != null) return existing;
        X509TrustManager trust = new X509TrustManager() {
            public X509Certificate[] getAcceptedIssuers() { return new X509Certificate[0]; }
            public void checkClientTrusted(X509Certificate[] chain, String kind) throws CertificateException {
                throw new CertificateException("Client certificate not supported");
            }
            public void checkServerTrusted(X509Certificate[] chain, String kind) throws CertificateException {
                try {
                    if (chain == null || chain.length == 0) throw new CertificateException("Missing certificate");
                    chain[0].checkValidity();
                    if (!matches(chain[0], fingerprint)) throw new CertificateException("Сертификат облака изменился");
                } catch (CertificateException error) { throw error; }
                catch (Exception error) { throw new CertificateException("Не удалось проверить сертификат облака", error); }
            }
        };
        SSLContext ssl = SSLContext.getInstance("TLS");
        ssl.init(null, new TrustManager[]{trust}, null);
        factories.put(fingerprint, ssl.getSocketFactory());
        return ssl.getSocketFactory();
    }
    static void configure(Context context, HttpURLConnection connection) throws Exception {
        connection.setInstanceFollowRedirects(false);
        String fingerprint = pin(context, connection.getURL().toString());
        if (fingerprint.isEmpty()) return;
        configurePin(connection, fingerprint);
    }
    private static void configurePin(HttpURLConnection connection, String fingerprint) throws Exception {
        connection.setInstanceFollowRedirects(false);
        if (!(connection instanceof HttpsURLConnection)) throw new IOException("HTTPS required");
        HttpsURLConnection secure = (HttpsURLConnection) connection;
        secure.setSSLSocketFactory(factory(fingerprint));
        // The exact certificate from the owner's code is the identity. Its SAN
        // can predate a changed LAN address; redirects are never followed.
        secure.setHostnameVerifier((host, session) -> {
            try { return matches(session.getPeerCertificates()[0], fingerprint); }
            catch (Exception error) { return false; }
        });
    }
    static void verifyAndSetPin(Context context, String address, String value) throws Exception {
        URL url = new URL(address);
        origin(url);
        if (!(url.getPath().isEmpty() || "/".equals(url.getPath())) || url.getQuery() != null)
            throw new IOException("Нужен адрес облака без пути и параметров");
        String normalized = value.replace(":", "").trim().toLowerCase(Locale.ROOT);
        if (!normalized.matches("[a-f0-9]{64}")) throw new IOException("Некорректный отпечаток сертификата");
        HttpURLConnection probe = (HttpURLConnection) new URL(address.replaceAll("/$", "") + "/v1/health").openConnection();
        try {
            configurePin(probe, normalized);
            probe.setConnectTimeout(10000);
            probe.setReadTimeout(10000);
            if (probe.getResponseCode() != 200) throw new IOException("Облако не отвечает");
        } finally { probe.disconnect(); }
        setPin(context, address, normalized);
    }
    public static void install(Context context) {
        final Context app = context.getApplicationContext();
        OkHttpClientProvider.setOkHttpClientFactory(() -> OkHttpClientProvider.createClientBuilder(app)
            .followRedirects(false).followSslRedirects(false)
            .eventListener(new okhttp3.EventListener() {
                public void canceled(Call call) {
                    HttpURLConnection connection = active.remove(call);
                    if (connection != null) connection.disconnect();
                }
            })
            .addInterceptor(chain -> {
                if (pin(app, chain.request().url().toString()).isEmpty()) return chain.proceed(chain.request());
                return pinnedResponse(app, chain);
            }).build());
    }
    private static void release(Call call, HttpURLConnection connection) {
        active.remove(call, connection);
        connection.disconnect();
    }
    private static Response pinnedResponse(Context context, Interceptor.Chain chain) throws IOException {
        Request request = chain.request();
        HttpURLConnection connection = (HttpURLConnection) request.url().url().openConnection();
        Call call = chain.call();
        boolean returned = false;
        try {
            configure(context, connection);
            active.put(call, connection);
            if (call.isCanceled()) throw new IOException("Cancelled");
            connection.setConnectTimeout(chain.connectTimeoutMillis() > 0 ? chain.connectTimeoutMillis() : 10000);
            connection.setReadTimeout(chain.readTimeoutMillis() > 0 ? chain.readTimeoutMillis() : 60000);
            connection.setRequestMethod(request.method());
            for (int i = 0; i < request.headers().size(); i++) {
                String name = request.headers().name(i);
                if (Arrays.asList("host", "connection", "content-length", "transfer-encoding", "accept-encoding").contains(name.toLowerCase(Locale.ROOT))) continue;
                connection.addRequestProperty(name, request.headers().value(i));
            }
            // Avoid a second transparent decompression layer around Expo fetch.
            connection.setRequestProperty("Accept-Encoding", "identity");
            RequestBody body = request.body();
            if (body != null) {
                if (request.header("Content-Type") == null && body.contentType() != null)
                    connection.setRequestProperty("Content-Type", body.contentType().toString());
                connection.setDoOutput(true);
                long length = body.contentLength();
                if (length >= 0) connection.setFixedLengthStreamingMode(length);
                else connection.setChunkedStreamingMode(65536);
                try (BufferedSink sink = Okio.buffer(Okio.sink(connection.getOutputStream()))) { body.writeTo(sink); }
            }
            int status = connection.getResponseCode();
            Headers.Builder headers = new Headers.Builder();
            for (Map.Entry<String, List<String>> entry : connection.getHeaderFields().entrySet()) {
                if (entry.getKey() != null) for (String value : entry.getValue()) headers.add(entry.getKey(), value);
            }
            InputStream input = status >= 400 ? connection.getErrorStream() : connection.getInputStream();
            if (input == null) input = new ByteArrayInputStream(new byte[0]);
            BufferedSource source = Okio.buffer(new ForwardingSource(Okio.source(input)) {
                public long read(Buffer sink, long count) throws IOException {
                    try {
                        if (call.isCanceled()) throw new IOException("Cancelled");
                        long received = super.read(sink, count);
                        if (received == -1) release(call, connection);
                        return received;
                    } catch (IOException error) { release(call, connection); throw error; }
                }
                public void close() throws IOException {
                    try { super.close(); } finally { release(call, connection); }
                }
            });
            final MediaType contentType = MediaType.parse(connection.getContentType() == null ? "application/octet-stream" : connection.getContentType());
            final long contentLength = "HEAD".equals(request.method()) || status == 204 || status == 304
                ? 0 : connection.getContentLengthLong();
            ResponseBody responseBody = new ResponseBody() {
                public MediaType contentType() { return contentType; }
                public long contentLength() { return contentLength; }
                public BufferedSource source() { return source; }
            };
            Response response = new Response.Builder().request(request).protocol(Protocol.HTTP_1_1)
                .code(status).message(connection.getResponseMessage() == null ? "" : connection.getResponseMessage())
                .headers(headers.build()).body(responseBody).build();
            returned = true;
            return response;
        } catch (IOException error) { throw error; }
        catch (Exception error) { throw new IOException("Не удалось проверить подключение к облаку", error); }
        finally { if (!returned) release(call, connection); }
    }
}

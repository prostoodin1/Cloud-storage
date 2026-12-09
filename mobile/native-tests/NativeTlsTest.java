package com.cloudstorage.qa;

import android.app.Instrumentation;
import android.content.Context;
import android.os.Bundle;
import java.io.*;
import java.lang.reflect.*;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicReference;

/** Uses the real RN OkHttp factory through reflection, keeping the standalone
 * instrumentation build independent of a particular OkHttp dependency path. */
public class NativeTlsTest extends Instrumentation {
    private Bundle arguments;
    private static void require(boolean value, String message) { if (!value) throw new AssertionError(message); }
    public void onCreate(Bundle value) { super.onCreate(value); arguments = value; start(); }
    private Object tls(String method, String address, String fingerprint) throws Exception {
        Class<?> type = Class.forName("com.cloudstorage.mobile.documents.CloudTls");
        Method call = fingerprint == null ? type.getDeclaredMethod(method, Context.class, String.class)
            : type.getDeclaredMethod(method, Context.class, String.class, String.class);
        call.setAccessible(true);
        return fingerprint == null ? call.invoke(null, getTargetContext(), address)
            : call.invoke(null, getTargetContext(), address, fingerprint);
    }
    private Object call(String url) throws Exception {
        return call(url, null);
    }
    private Object call(String url, byte[] payload) throws Exception {
        Class<?> builderType = Class.forName("okhttp3.Request$Builder");
        Object builder = builderType.getDeclaredConstructor().newInstance();
        builderType.getMethod("url", String.class).invoke(builder, url);
        builderType.getMethod("header", String.class, String.class).invoke(builder, "Authorization", "Bearer public-qa-probe");
        if (payload != null) {
            Class<?> mediaType = Class.forName("okhttp3.MediaType"), bodyType = Class.forName("okhttp3.RequestBody");
            Object media = mediaType.getMethod("parse", String.class).invoke(null, "application/offset+octet-stream");
            Object body = bodyType.getMethod("create", mediaType, byte[].class).invoke(null, media, payload);
            builderType.getMethod("method", String.class, bodyType).invoke(builder, "PATCH", body);
        }
        Object request = builderType.getMethod("build").invoke(builder);
        Object client = Class.forName("com.facebook.react.modules.network.OkHttpClientProvider")
            .getMethod("createClient", Context.class).invoke(null, getTargetContext());
        return Class.forName("okhttp3.OkHttpClient").getMethod("newCall", Class.forName("okhttp3.Request")).invoke(client, request);
    }
    private Object execute(Object call) throws Exception {
        return Class.forName("okhttp3.Call").getMethod("execute").invoke(call);
    }
    private int code(Object response) throws Exception {
        return (Integer) Class.forName("okhttp3.Response").getMethod("code").invoke(response);
    }
    private InputStream body(Object response) throws Exception {
        Object body = Class.forName("okhttp3.Response").getMethod("body").invoke(response);
        return (InputStream) Class.forName("okhttp3.ResponseBody").getMethod("byteStream").invoke(body);
    }
    private void mustFail(Object call) throws Exception {
        try {
            Object response = execute(call);
            ((Closeable) response).close();
            throw new AssertionError("Untrusted TLS connection was accepted");
        } catch (InvocationTargetException error) {
            require(error.getCause() instanceof javax.net.ssl.SSLException, "Expected a certificate/TLS rejection, not a connection failure");
        }
    }
    private void note(String message) { Bundle value = new Bundle(); value.putString("stream", message + "\n"); sendStatus(1, value); }
    public void onStart() {
        super.onStart();
        Bundle result = new Bundle();
        String origin = arguments.getString("origin", "https://10.0.2.2:18783");
        String fingerprint = arguments.getString("fingerprint", "");
        String normal = arguments.getString("normal", "");
        String other = arguments.getString("other", "https://127.0.0.1:18782");
        boolean initiallyEmpty = false;
        int resultCode = -1;
        try {
            waitForIdleSync();
            require(fingerprint.matches("[a-f0-9]{64}"), "QA fingerprint required");
            require("".equals(tls("pin", origin, null)), "Use a fresh unpinned test origin");
            initiallyEmpty = true;
            if (!normal.isEmpty()) {
                Object publicResponse = execute(call(normal + "/v1/health"));
                require(code(publicResponse) == 200, "Normal public TLS stopped working");
                ((Closeable) publicResponse).close();
                note("PASS: unpinned public HTTPS continues to use system trust");
            }
            mustFail(call(origin + "/v1/qa/untrusted"));
            note("PASS: unregistered self-signed origin rejected by normal system trust");
            tls("verifyAndSetPin", origin, fingerprint);
            Object valid = execute(call(origin + "/v1/qa/pinned"));
            require(code(valid) == 200 && body(valid).read() == '{', "Pinned HTTP response invalid");
            ((Closeable) valid).close();
            Object manager = execute(call(origin + "/v1/admin/users"));
            require(code(manager) == 404, "LAN listener exposed Manager API");
            ((Closeable) manager).close();
            require("".equals(tls("pin", origin.replace(":18783", ":18784"), null)), "Pin leaked to another port");
            require("".equals(tls("pin", other, null)), "Use an unpinned alternate origin");
            mustFail(call(other + "/v1/qa/other-origin"));
            note("PASS: exact origin pin accepted; different origin has no inherited pin");
            String wrong = "0000000000000000000000000000000000000000000000000000000000000000";
            try {
                tls("verifyAndSetPin", origin, wrong);
                throw new AssertionError("Wrong certificate preflight accepted");
            } catch (InvocationTargetException expected) { }
            require(fingerprint.equals(tls("pin", origin, null)), "Failed preflight replaced trusted pin");
            tls("setPin", origin, wrong);
            try { mustFail(call(origin + "/v1/qa/mismatched")); }
            finally { tls("setPin", origin, fingerprint); }
            note("PASS: mismatch rejected before HTTP; failed preflight preserves previous pin");
            byte[] payload = new byte[1024 * 1024 + 17];
            for (int i = 0; i < payload.length; i++) payload[i] = (byte) (i * 11 + 3);
            Object echo = execute(call(origin + "/v1/qa/echo", payload));
            require(code(echo) == 200, "Pinned PATCH failed");
            Object echoBody = Class.forName("okhttp3.Response").getMethod("body").invoke(echo);
            byte[] actual = (byte[]) Class.forName("okhttp3.ResponseBody").getMethod("bytes").invoke(echoBody);
            require(java.util.Arrays.equals(payload, actual), "Pinned binary body changed");
            String method = (String) Class.forName("okhttp3.Response").getMethod("header", String.class).invoke(echo, "X-QA-Method");
            require("PATCH".equals(method), "Upload method changed");
            String media = (String) Class.forName("okhttp3.Response").getMethod("header", String.class).invoke(echo, "Content-Type");
            require(media != null && media.startsWith("application/offset+octet-stream"), "Upload content type lost");
            ((Closeable) echo).close();
            note("PASS: pinned PATCH upload and binary streaming response preserve exact bytes");
            Object redirect = execute(call(origin + "/v1/qa/redirect"));
            require(code(redirect) == 307, "Authenticated request followed redirect");
            ((Closeable) redirect).close();
            note("PASS: redirect returned without forwarding credentials");
            Object pending = call(origin + "/v1/qa/slow-stream");
            Object response = execute(pending);
            InputStream input = body(response);
            byte[] initial = new byte[65536];
            int offset = 0;
            while (offset < initial.length) { int n = input.read(initial, offset, initial.length - offset); require(n > 0, "Short initial stream"); offset += n; }
            AtomicBoolean stopped = new AtomicBoolean();
            AtomicReference<Throwable> failure = new AtomicReference<>();
            Thread reader = new Thread(() -> {
                try { if (input.read() != -1) failure.set(new AssertionError("Canceled stream delivered tail")); }
                catch (IOException expected) { }
                finally { stopped.set(true); }
            });
            reader.start();
            Thread.sleep(100);
            Class.forName("okhttp3.Call").getMethod("cancel").invoke(pending);
            reader.join(3000);
            ((Closeable) response).close();
            require(stopped.get() && failure.get() == null, "Cancellation did not interrupt native stream");
            Field active = Class.forName("com.cloudstorage.mobile.documents.CloudTls").getDeclaredField("active");
            active.setAccessible(true);
            require(((java.util.Map<?, ?>) active.get(null)).isEmpty(), "Pinned connection leaked after closing body");
            note("PASS: cancellation interrupts pinned streaming response");
            result.putString("stream", "PASS: native TLS origin pinning, rejection, redirects and cancellation\n");
        } catch (Throwable error) {
            Throwable root = error;
            while (root.getCause() != null && root.getCause() != root) root = root.getCause();
            android.util.Log.e("CloudTlsQA", "TLS test failed", error);
            result.putString("stream", "FAIL: " + error.toString() + "; cause=" + root.toString() + "\n");
            resultCode = 0;
        } finally {
            // Restore only the test entry created in this run. Other approved
            // origins and the user's account/session are never changed.
            if (initiallyEmpty) try {
                Method key = Class.forName("com.cloudstorage.mobile.documents.CloudTls").getDeclaredMethod("origin", java.net.URL.class);
                key.setAccessible(true);
                String name = (String) key.invoke(null, new java.net.URL(origin));
                if (!getTargetContext().getSharedPreferences("cloud-certificate-pins", 0).edit().remove(name).commit())
                    throw new IOException("Could not restore QA trust entry");
            } catch (Exception error) { result.putString("stream", "FAIL: QA cleanup " + error + "\n"); resultCode = 0; }
        }
        finish(resultCode, result);
    }
}

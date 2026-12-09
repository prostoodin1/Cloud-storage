package com.cloudstorage.mobile.documents;

import android.content.Context;
import android.util.Base64;
import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.io.IOException;
import java.net.HttpURLConnection;
import java.net.URL;
import org.json.JSONObject;

/** A separate revocable provider session; never shares rotating JS credentials. */
final class CloudIdentity {
    private static final String ORIGIN = "https://cloud-storage-site.prosto-v-odin1.workers.dev";
    private static JSONObject request(String path, JSONObject body, String access) throws Exception {
        HttpURLConnection connection = (HttpURLConnection)new URL(ORIGIN+path).openConnection();
        connection.setConnectTimeout(10000); connection.setReadTimeout(20000);
        connection.setInstanceFollowRedirects(false); connection.setRequestMethod("POST");
        connection.setRequestProperty("Content-Type", "application/json");
        if (access != null) connection.setRequestProperty("Authorization", "Bearer "+access);
        connection.setDoOutput(true);
        try {
            try (java.io.OutputStream output = connection.getOutputStream()) { output.write(body.toString().getBytes("UTF-8")); }
            if (connection.getResponseCode() != 200) throw new IOException("Cloud Storage login required");
            try (InputStream input = connection.getInputStream()) {
                ByteArrayOutputStream output = new ByteArrayOutputStream();
                byte[] buffer = new byte[4096]; int count;
                while ((count = input.read(buffer)) != -1) { output.write(buffer,0,count); if(output.size()>65536)throw new IOException("Identity response too large"); }
                return new JSONObject(output.toString("UTF-8"));
            }
        } finally { connection.disconnect(); }
    }
    static synchronized JSONObject renew(Context context, JSONObject session) throws Exception {
        String value = session.optString("token");
        if (!value.startsWith("csi_")) return session;
        String payload = value.substring(4).split("\\.")[0];
        JSONObject claims = new JSONObject(new String(Base64.decode(payload,Base64.URL_SAFE|Base64.NO_WRAP|Base64.NO_PADDING),"UTF-8"));
        if (!ORIGIN.equals(claims.optString("iss"))) throw new IOException("Unknown identity authority");
        if (claims.getLong("exp") > System.currentTimeMillis()/1000+60) return session;
        String refresh = session.optString("identityRefresh");
        if (refresh.isEmpty()) throw new IOException("Open Cloud Storage to renew login");
        JSONObject tokens = request("/v2/oauth/token",new JSONObject().put("grant_type","refresh_token").put("refresh_token",refresh),null);
        session.put("identityRefresh", tokens.getString("refresh_token"));
        // Persist rotation before making a second request, including failure paths.
        CloudSession.save(context,session.toString());
        JSONObject grant = request("/v2/servers/"+claims.getString("aud")+"/ticket",new JSONObject(),tokens.getString("access_token"));
        if (!session.getString("serverUrl").equals(grant.getString("server_url")))throw new IOException("Server address changed");
        session.put("token","csi_"+grant.getString("ticket"));
        CloudSession.save(context,session.toString());
        return session;
    }
}

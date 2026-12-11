// Only small signed release metadata. Customer file contents never pass here.
export default {
  async fetch(request, env) {
    if (env.CHANNEL_PAUSED === "1") {
      return new Response("Update publication in progress", {
        status: 503, headers: {"Retry-After": "60", "Cache-Control": "no-store"},
      });
    }
    if (!["GET", "HEAD"].includes(request.method)) {
      return new Response(null, {status: 405, headers: {Allow: "GET, HEAD"}});
    }
    const url = new URL(request.url);
    if (url.pathname !== "/stable/manifest.json") {
      return new Response(null, {status: 404});
    }
    const response = await env.ASSETS.fetch(request);
    const headers = new Headers(response.headers);
    headers.set("Cache-Control", "no-store");
    headers.set("X-Content-Type-Options", "nosniff");
    headers.set("Access-Control-Allow-Origin", "*");
    if (response.ok) headers.set("Content-Type", "application/json; charset=utf-8");
    return new Response(request.method === "HEAD" ? null : response.body, {
      status: response.status, headers,
    });
  },
};

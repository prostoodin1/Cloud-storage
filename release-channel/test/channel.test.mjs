import assert from "node:assert/strict";
import test from "node:test";
import worker from "../src/index.js";

test("paused publication returns a retryable error instead of offering a withdrawn package", async () => {
  const response = await worker.fetch(new Request("https://updates.test/stable/manifest.json"), {
    CHANNEL_PAUSED: "1", ASSETS: {fetch: () => { throw new Error("must not offer a package"); }},
  });
  assert.equal(response.status, 503);
  assert.equal(response.headers.get("Retry-After"), "60");
});

test("serves signed metadata without stale caching or modifying the signed bytes", async () => {
  const signed = '{"payload":"signed","signature":"signature"}';
  const response = await worker.fetch(new Request("https://updates.test/stable/manifest.json"), {
    ASSETS: {fetch: async () => new Response(signed)},
  });
  assert.equal(await response.text(), signed);
  assert.equal(response.headers.get("Cache-Control"), "no-store");
  assert.equal(response.headers.get("X-Content-Type-Options"), "nosniff");
});

test("does not proxy downloads, customer API requests or arbitrary asset paths", async () => {
  for (const path of ["/api/files", "/downloads/server.zip", "/other.json"]) {
    const response = await worker.fetch(new Request("https://updates.test" + path), {
      ASSETS: {fetch: () => { throw new Error("must not access assets"); }},
    });
    assert.equal(response.status, 404);
  }
});

test("read only, HEAD has no body, and a missing manifest stays an error", async () => {
  assert.equal((await worker.fetch(new Request("https://updates.test/stable/manifest.json", {method:"POST"}), {})).status, 405);
  const response = await worker.fetch(new Request("https://updates.test/stable/manifest.json", {method:"HEAD"}), {
    ASSETS: {fetch: async () => new Response("signed")},
  });
  assert.equal(await response.text(), "");
  const missing = await worker.fetch(new Request("https://updates.test/stable/manifest.json"), {
    ASSETS: {fetch: async () => new Response("missing", {status:404})},
  });
  assert.equal(missing.status, 404);
});

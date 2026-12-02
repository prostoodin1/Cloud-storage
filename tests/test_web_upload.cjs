const assert = require("node:assert/strict");
const {createHash, webcrypto} = require("node:crypto");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {test} = require("node:test");
const vm = require("node:vm");

const source = readFileSync(join(__dirname, "../cloud_storage/core/web_assets/app.js"), "utf8");
const base = "/v1/spaces/qa";
const session = "/v1/uploads/session";
const digest = value => createHash("sha256").update(value).digest("hex");
const state = (received, status = "active") => ({
  id: "session", received_bytes: received, status
});
const file = value => new File([value], "file.bin");

function browser(fetch, {saved = false, confirm = false} = {}) {
  const elements = new Map();
  const values = new Map();
  if (saved) {
    values.set(JSON.stringify(["cloud-storage-upload", "", base, "file.bin", 4]), "session");
  }
  const context = vm.createContext({
    crypto: webcrypto, TypeError, fetch, setTimeout: callback => callback(),
    window: {addEventListener() {}, confirm: () => confirm},
    document: {
      getElementById(id) {
        if (!elements.has(id)) {
          elements.set(id, {addEventListener() {}, querySelector() { return this; }});
        }
        return elements.get(id);
      }
    },
    localStorage: {
      getItem: key => values.get(key),
      setItem: (key, value) => values.set(key, value),
      removeItem: key => values.delete(key)
    }
  });
  vm.runInContext(source, context);
  return {
    upload: value => context.uploadOne(file(value), base, "file.bin"),
    message: () => elements.get("transfer-state")?.textContent,
    setLimit: bytes => vm.runInContext(`maxUploadBytes = ${bytes}`, context),
    checkpoints: values
  };
}

test("lost PATCH response recovers the offset and verifies the accepted bytes", async () => {
  const calls = [];
  const client = browser(async (url, init) => {
    calls.push([init.method || "GET", url]);
    if (url === base + "/uploads") return Response.json(state(0));
    if (init.method === "PATCH") throw new TypeError("response lost");
    if (url === session) return Response.json(state(4));
    if (url === session + "/chunk-digest?offset=0&length=4") {
      return Response.json({sha256: digest("data")});
    }
    if (url === session + "/complete") return Response.json({id: "file"});
    assert.fail(url);
  });
  await client.upload("data");
  assert.deepEqual(calls.map(([method]) => method), ["POST", "PATCH", "GET", "GET", "POST"]);
  assert.equal(client.message(), "Файл сохранён");
  assert.equal(client.checkpoints.size, 0);
});

test("stale completed upload cannot confirm a different file of identical size", async () => {
  const calls = [];
  const client = browser(async (url, init) => {
    calls.push(init.method || "GET");
    if (url === session) return Response.json(state(4, "completed"));
    if (url === session + "/chunk-digest?offset=0&length=4") {
      return Response.json({sha256: digest("old!")});
    }
    assert.fail(url);
  }, {saved: true});
  await assert.rejects(client.upload("new!"), /Выберите исходный файл/);
  assert.deepEqual(calls, ["GET", "GET"]);
  assert.notEqual(client.message(), "Файл сохранён");
});

test("lost completion response retries the same session", async () => {
  let completions = 0;
  const client = browser(async (url, init) => {
    if (url === base + "/uploads") return Response.json(state(0));
    if (init.method === "PATCH") {
      return Response.json(state(4), {headers: {"Upload-Offset": "4"}});
    }
    assert.equal(url, session + "/complete");
    if (++completions === 1) return Response.json({}, {status: 503, headers: {"Retry-After": "2"}});
    return Response.json({id: "file"});
  });
  await client.upload("data");
  assert.equal(completions, 2);
  assert.equal(client.message(), "Файл сохранён");
  assert.equal(client.checkpoints.size, 0);
});

test("web upload enforces the limit advertised by the server", async () => {
  const client = browser(() => assert.fail("request sent for oversized file"));
  client.setLimit(3);
  await assert.rejects(client.upload("data"), /Максимальный размер файла/);
});

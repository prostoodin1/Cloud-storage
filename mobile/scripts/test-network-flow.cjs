const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { createHash } = require('node:crypto');
const { test } = require('node:test');
const ts = require('typescript');

function load(file, imports) {
  const exports = {};
  const source = ts.transpileModule(fs.readFileSync(path.join(__dirname, '../src', file), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  vm.runInNewContext(source, { exports, URL, AbortController, setTimeout, clearTimeout, require: name => {
    if (!(name in imports)) throw Error('Unexpected dependency ' + name);
    return imports[name];
  } });
  return exports;
}
const storage = new Map();
const secure = {
  getItemAsync: async key => storage.get(key) ?? null,
  setItemAsync: async (key, value) => storage.set(key, value),
  deleteItemAsync: async key => storage.delete(key),
};
const invitations = load('invitations.ts', {});
const network = load('network.ts', { 'expo/fetch': {}, 'expo-secure-store': secure,
  './deployment': { CLOUD_ORIGIN: 'https://hub.example' }, './invitations': invitations });
const networkCode = 'CSN1.' + 'a'.repeat(32) + '.' + 'x'.repeat(43);
const signup = 'CSA1.' + 'y'.repeat(43);
const bundle = 'CSJ1.' + Buffer.from(JSON.stringify({ n: networkCode, s: 'b'.repeat(32), a: signup })).toString('base64url');

test('network invitation carries selected server and signup, then strips used signup', async () => {
  const parsed = network.parseNetworkInvitation(bundle);
  assert.equal(parsed.serverId, 'b'.repeat(32));
  assert.equal(parsed.signup, signup);
  await network.saveNetworkInvitation(bundle);
  await network.clearPendingRegistration();
  assert.equal(await network.loadNetworkInvitation(), networkCode);
  for (const invalid of ['CSS1.' + 'a'.repeat(32) + '.' + 'x'.repeat(43), 'CSJ1.A', networkCode + 'extra']) {
    assert.throws(() => network.parseNetworkInvitation(invalid));
  }
});

test('directory refuses private origins, cross-network responses, and duplicate server ids', () => {
  const invitation = network.parseNetworkInvitation(networkCode);
  const server = { id: 'b'.repeat(32), name: 'Home', url: 'https://home.example', online: true };
  const result = { network_id: invitation.networkId, name: 'Family', servers: [server] };
  assert.equal(network.validateDirectory(result, invitation).servers[0].url, server.url);
  assert.throws(() => network.validateDirectory({ ...result, network_id: 'c'.repeat(32) }, invitation));
  assert.throws(() => network.validateDirectory({ ...result, servers: [server, server] }, invitation));
  for (const url of ['http://home.example', 'https://127.0.0.1', 'https://192.168.1.1', 'https://server.local', 'https://user:pass@home.example', 'https://home.example/path']) {
    assert.throws(() => network.validateDirectory({ ...result, servers: [{ ...server, url }] }, invitation));
  }
});

test('remembered accounts stay scoped to their server and forgetting one preserves another', async () => {
  const accounts = load('rememberedAccounts.ts', {
    'expo-secure-store': secure,
    '@noble/hashes/sha2.js': { sha256: value => createHash('sha256').update(value).digest() },
    '@noble/hashes/utils.js': { utf8ToBytes: value => Buffer.from(value), bytesToHex: value => Buffer.from(value).toString('hex') },
  });
  const first = { networkId: 'a'.repeat(32), serverId: 'b'.repeat(32), serverUrl: 'https://one.example', userId: 'one', username: 'member' };
  const second = { ...first, serverId: 'c'.repeat(32), serverUrl: 'https://two.example', userId: 'two' };
  await accounts.rememberAccount(first, 'first-token', 'first-session');
  await accounts.rememberAccount(second, 'second-token', 'second-session');
  const server = profile => ({ id: profile.serverId, networkId: profile.networkId, url: profile.serverUrl, name: 'QA', online: true });
  assert.equal((await accounts.restoreAccount(server(first))).token, 'first-token');
  assert.equal((await accounts.restoreAccount(server(second))).token, 'second-token');
  assert.equal(await accounts.restoreAccount({ ...server(first), networkId: 'd'.repeat(32) }), null);
  await accounts.forgetAccount(first);
  assert.equal(await accounts.restoreAccount(server(first)), null);
  assert.equal((await accounts.restoreAccount(server(second))).session, 'second-session');
});

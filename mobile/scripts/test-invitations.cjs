const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');
const ts = require('typescript');
const code = ts.transpileModule(fs.readFileSync(path.join(__dirname, '../src/invitations.ts'), 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;
const exportsObject = {};
vm.runInNewContext(code, { exports: exportsObject, URL });
const { parseInvitation, isLocalCloudAddress } = exportsObject;
const dynamicCode = require('./fixtures/dynamic-code.json').code;

test('real Python CS3 fixture fills address without modifying signed code', () => {
  const result = parseInvitation(` ${dynamicCode} `);
  assert.equal(result.code, dynamicCode);
  assert.equal(result.serverUrl, 'https://cloud.example');
  assert.equal(result.serverUrls.join(','), 'https://cloud.example,https://backup.example');
  assert.equal(result.username, '');
});

test('damaged and oversized CS3 payloads cannot select a server', () => {
  const encode = payload => `CS3.${Buffer.from(JSON.stringify(payload)).toString('base64url')}.${'a'.repeat(43)}`;
  const original = JSON.parse(Buffer.from(dynamicCode.split('.')[1], 'base64url').toString());
  for (const value of [
    'CS3.A.a', `CS3.${'A'.repeat(4097)}.${'a'.repeat(43)}`,
    encode(null), encode([]), encode({ ...original, v: 4 }),
    encode({ ...original, exp: '2000000000' }),
    encode({ ...original, s: 'https://user:password@cloud.example' }),
    encode({ ...original, s: 'file:///private' }),
    encode({ ...original, a: ['javascript:alert(1)'] }),
    encode({ ...original, a: Array(9).fill('https://cloud.example') }),
    encode({ ...original, unexpected: true }),
  ]) assert.throws(() => parseInvitation(value));
});

test('invitation fills account and cloud address without a password', () => {
  const result = parseInvitation(' cloudstorage://pair?code=abcd-1234&server=https%3A%2F%2Fcloud.example%2F&username=phoneqa ');
  assert.equal(result.code, 'ABCD-1234');
  assert.equal(result.serverUrl, 'https://cloud.example');
  assert.equal(result.username, 'phoneqa');
  assert.equal(result.certificateFingerprint, '');
});

test('LAN certificate fingerprints survive both CS3 and legacy links', () => {
  const payload = JSON.parse(Buffer.from(dynamicCode.split('.')[1], 'base64url').toString());
  payload.f = 'AB'.repeat(32);
  const code = `CS3.${Buffer.from(JSON.stringify(payload)).toString('base64url')}.${'a'.repeat(43)}`;
  assert.equal(parseInvitation(code).certificateFingerprint, 'ab'.repeat(32));
  const link = `cloudstorage://pair?code=ABCD1234&server=https://192.168.1.2:8765&fingerprint=${'AB:'.repeat(31)}AB`;
  assert.equal(parseInvitation(link).certificateFingerprint, 'ab'.repeat(32));
  assert.throws(() => parseInvitation(link + '&fingerprint=' + 'ab'.repeat(32)));
  assert.throws(() => parseInvitation(link.replace('AB:', 'XX:')));
});

test('LAN alternatives are distinguished from public TLS endpoints', () => {
  for (const host of ['192.168.1.2', '10.0.2.2', '172.16.0.1', '172.31.255.255', '127.0.0.1', 'localhost', 'cloud.local', '[::1]', '[fd00::1]', '[fe80::1]'])
    assert.equal(isLocalCloudAddress(`https://${host}:8765`), true, host);
  for (const host of ['172.32.0.1', '8.8.8.8', 'cloud.example', '[2001:4860::1]'])
    assert.equal(isLocalCloudAddress(`https://${host}`), false, host);
  assert.equal(isLocalCloudAddress('http://192.168.1.2'), false);
});

test('fallback addresses are deduplicated and unrelated protocols are ignored', () => {
  const link = new URL('cloudstorage://pair?code=ABCD1234&server=https://cloud.example');
  for (const address of ['https://cloud.example/', 'https://other.example/', 'file:///private', 'javascript:alert(1)']) link.searchParams.append('alt', address);
  const result = parseInvitation(link.toString());
  assert.equal(result.serverUrls.join(','), 'https://cloud.example,https://other.example');
});

test('invalid scheme, missing address and damaged codes cannot connect', () => {
  for (const link of ['https://cloud.example', 'cloudstorage://pair?code=ABCD1234',
    'cloudstorage://pair?server=https://cloud.example&code=123',
    'cloudstorage://pair?server=file:///private&code=ABCD1234']) {
    assert.throws(() => parseInvitation(link));
  }
});

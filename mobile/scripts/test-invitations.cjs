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
const { parseInvitation } = exportsObject;

test('invitation fills account and cloud address without a password', () => {
  const result = parseInvitation(' cloudstorage://pair?code=abcd-1234&server=https%3A%2F%2Fcloud.example%2F&username=phoneqa ');
  assert.equal(result.code, 'ABCD-1234');
  assert.equal(result.serverUrl, 'https://cloud.example');
  assert.equal(result.username, 'phoneqa');
  assert.equal(Object.keys(result).sort().join(','), 'code,serverUrl,serverUrls,username');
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

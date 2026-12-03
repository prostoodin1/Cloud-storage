const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');
const ts = require('typescript');
const dynamicCode = require('./fixtures/dynamic-code.json').code;

// Render the real screen's event handlers with deterministic hook state. Native
// widgets are represented as nodes; networking is observed rather than mocked
// by copying the login decision into the test.
function screenHarness() {
  const states = [];
  let cursor = 0;
  const requests = [];
  const connected = [];
  const pins = [];
  const timeline = [];
  const react = {
    useState(initial) {
      const index = cursor++;
      if (!(index in states)) states[index] = initial;
      return [states[index], value => { states[index] = value; }];
    },
    useEffect() {},
    useMemo: fn => fn(),
  };
  const jsx = (type, props) => ({ type, props });
  function load(filename, imports) {
    const output = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
    }).outputText;
    const exports = {};
    vm.runInNewContext(output, { exports, URL, require(name) {
      if (!(name in imports)) throw new Error(`Unexpected dependency ${name}`);
      return imports[name];
    } });
    return exports;
  }
  const invitations = load(path.join(__dirname, '../src/invitations.ts'), {});
  class CloudApi {
    constructor(url) { this.serverUrl = url; }
    async health() { timeline.push('health'); requests.push(['health', this.serverUrl]); return { server_name: 'QA' }; }
    async loginNewDevice(username, password) {
      requests.push(['login', this.serverUrl, username, password]);
      timeline.push('login');
      return { device: { id: 'test-device', user_id: 'existing-account', username, name: 'QA phone', status: 'pending' } };
    }
    async redeemInvitation() { throw new Error('Phone must never redeem a registration code'); }
  }
  const { LoginScreen } = load(path.join(__dirname, '../src/screens/LoginScreen.tsx'), {
    react,
    'react/jsx-runtime': { jsx, jsxs: jsx },
    'react-native': { Pressable: 'Pressable', Text: 'Text', View: 'View', Platform: { OS: 'android' }, StyleSheet: { create: value => value }, Linking: {} },
    'expo-camera': { CameraView: 'CameraView', useCameraPermissions: () => [{ granted: true }, () => {}] },
    'expo-device': { deviceName: 'QA phone' },
    'expo-document-picker': {},
    'expo-file-system': {},
    '../api': { CloudApi },
    '../invitations': invitations,
    '../documents': { trustCloudCertificate: async (address, fingerprint) => {
      if (fingerprint) { pins.push([address, fingerprint]); timeline.push('pin'); }
    } },
    '../components/Ui': { Brand: 'Brand', Button: 'Button', Card: 'Card', Field: 'Field', Notice: 'Notice', Screen: 'Screen', Title: 'Title' },
    '../theme': { colors: {}, radius: {}, spacing: {} },
  });
  let nodes;
  function render() {
    cursor = 0;
    nodes = [];
    function walk(node) {
      if (Array.isArray(node)) return node.forEach(walk);
      if (!node || typeof node !== 'object') return;
      nodes.push(node);
      walk(node.props?.children);
    }
    walk(LoginScreen({ onConnected: async (...values) => connected.push(values) }));
  }
  function find(prop, value) {
    const found = nodes.find(node => node.props?.[prop] === value);
    assert.ok(found, `Missing ${prop}=${value}`);
    return found.props;
  }
  render();
  return { render, find, requests, connected, pins, timeline };
}

test('CS3 paste selects cloud then requires existing-account password before any request', async () => {
  const ui = screenHarness();
  ui.find('title', 'Код или ссылка').onPress();
  ui.render();
  ui.find('label', 'Код или ссылка из Server Manager').onChangeText(dynamicCode);
  ui.render();
  await ui.find('title', 'Продолжить').onPress();
  ui.render();
  assert.equal(ui.find('label', 'Адрес облака').value, 'https://cloud.example');
  assert.deepEqual(ui.requests, []);
  await ui.find('title', 'Войти').onPress();
  assert.deepEqual(ui.requests, []);
  ui.find('label', 'Логин').onChangeText('existing');
  ui.render();
  await ui.find('title', 'Войти').onPress();
  assert.deepEqual(ui.requests, []);
  ui.find('label', 'Пароль').onChangeText('test-password');
  ui.render();
  await ui.find('title', 'Войти').onPress();
  assert.deepEqual(ui.requests, [
    ['health', 'https://cloud.example'], ['login', 'https://cloud.example', 'existing', 'test-password'],
  ]);
  assert.equal(ui.connected.length, 1);
});

test('LAN code configures its exact fingerprint before credentials are sent', async () => {
  const payload = JSON.parse(Buffer.from(dynamicCode.split('.')[1], 'base64url').toString());
  payload.s = 'https://192.168.1.2:8765';
  payload.f = 'ab'.repeat(32);
  const code = `CS3.${Buffer.from(JSON.stringify(payload)).toString('base64url')}.${'a'.repeat(43)}`;
  const ui = screenHarness();
  ui.find('title', 'Код или ссылка').onPress(); ui.render();
  ui.find('label', 'Код или ссылка из Server Manager').onChangeText(code); ui.render();
  await ui.find('title', 'Продолжить').onPress(); ui.render();
  assert.deepEqual(ui.pins, []);
  ui.find('label', 'Логин').onChangeText('existing');
  ui.find('label', 'Пароль').onChangeText('test-password'); ui.render();
  await ui.find('title', 'Войти').onPress();
  assert.deepEqual(ui.pins, [['https://192.168.1.2:8765', 'ab'.repeat(32)]]);
  assert.deepEqual(ui.timeline, ['pin', 'health', 'login']);
});

test('QR opens account login and editing address discards previous fallbacks', async () => {
  const ui = screenHarness();
  ui.find('title', 'QR-code').onPress();
  ui.render();
  // The actual scanner callback is the event under test.
  const scanner = ui.find('facing', 'back');
  scanner.onBarcodeScanned({ data: dynamicCode });
  ui.render();
  ui.find('label', 'Адрес облака').onChangeText('https://new.example');
  ui.find('label', 'Логин').onChangeText('existing');
  ui.find('label', 'Пароль').onChangeText('test-password');
  ui.render();
  await ui.find('title', 'Войти').onPress();
  assert.deepEqual(ui.requests, [
    ['health', 'https://new.example'], ['login', 'https://new.example', 'existing', 'test-password'],
  ]);
});

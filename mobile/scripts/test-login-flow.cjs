const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');
const ts = require('typescript');
const deployment = { CLOUD_ORIGIN: 'https://cloud-storage.prosto-v-odin1.workers.dev' };

// Render the real screen's event handlers with deterministic hook state. Native
// widgets are represented as nodes; networking is observed rather than mocked
// by copying the login decision into the test.
function screenHarness({ legacy = false, server, signupInvitation } = {}) {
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
      return { device_token: 'csd_test', remote_session_token: legacy ? undefined : 'css_remembered', device: { id: 'test-device', user_id: 'existing-account', username, name: 'QA phone', status: 'pending' } };
    }
    async signup(username, password) {
      requests.push(['signup', this.serverUrl, username, password]);
      return { username, quota_bytes: 100 * 1024 ** 3, message: 'Created' };
    }
    async registerAccount(username, password, code) {
      requests.push(['register', this.serverUrl, username, password, code]);
      return { device_token: 'csd_test', remote_session_token: 'css_new', device: { id: 'new-device', user_id: 'new-account', username, name: 'QA phone', status: 'trusted' } };
    }
    async createRemoteSession(username, password) {
      requests.push(['session', this.serverUrl, username, password]);
      return { session_token: 'css_legacy', expires_at: 123 };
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
    '../deployment': deployment,
    '../network': { parseNetworkInvitation: () => { throw new Error('Wrong invitation'); } },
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
    walk(LoginScreen({ server, signupInvitation, onConnected: async (...values) => connected.push(values) }));
  }
  function find(prop, value) {
    const found = nodes.find(node => node.props?.[prop] === value);
    assert.ok(found, `Missing ${prop}=${value}`);
    return found.props;
  }
  render();
  return { render, find, requests, connected, pins, timeline, nodes: () => nodes };
}

test('login screen exposes account fields and an explicit invited registration action', () => {
  const ui = screenHarness();
  const labels = ui.nodes().filter(n => n.type === 'Field').map(n => n.props.label);
  assert.deepEqual(labels, ['Логин', 'Пароль']);
  assert.equal(ui.nodes().some(n => /Адрес|QR|Код/.test(n.props.title ?? '')), false);
});
test('credentials are required before networking, then sent only to our fixed cloud', async () => {
  const ui = screenHarness();
  await ui.find('title', 'Войти').onPress(); ui.render();
  assert.deepEqual(ui.requests, []);
  ui.find('label', 'Логин').onChangeText('existing'); ui.render();
  await ui.find('title', 'Войти').onPress(); ui.render();
  assert.deepEqual(ui.requests, []);
  ui.find('label', 'Пароль').onChangeText('test-password'); ui.render();
  await ui.find('title', 'Войти').onPress(); ui.render();
  assert.deepEqual(ui.requests, [
    ['health', deployment.CLOUD_ORIGIN], ['login', deployment.CLOUD_ORIGIN, 'existing', 'test-password'],
  ]);
  assert.equal(ui.connected.length, 1);
  assert.equal(ui.connected[0][0].serverUrl, deployment.CLOUD_ORIGIN);
  assert.equal(ui.find('label', 'Пароль').value, '');
});

test('older server session is obtained with the same entered credentials, without a second prompt', async () => {
  const ui = screenHarness({ legacy: true });
  ui.find('label', 'Логин').onChangeText('existing');
  ui.find('label', 'Пароль').onChangeText('test-password'); ui.render();
  await ui.find('title', 'Войти').onPress();
  assert.equal(ui.connected[0][1].remote_session_token, 'css_legacy');
  assert.equal(ui.requests.filter(r => r[0] === 'session').length, 1);
});


test('selected server receives credentials instead of the directory hub', async () => {
  const server = { id: 'a'.repeat(32), networkId: 'b'.repeat(32), name: 'Second server', url: 'https://other.example.com', online: true };
  const ui = screenHarness({ server });
  ui.find('label', 'Логин').onChangeText('existing');
  ui.find('label', 'Пароль').onChangeText('test-password'); ui.render();
  await ui.find('title', 'Войти').onPress();
  assert.equal(ui.requests.find(r => r[0] === 'login')[1], server.url);
  assert.equal(ui.connected[0][0].serverId, server.id);
});

test('invited signup checks password confirmation before registering once', async () => {
  const signupInvitation = 'CSA1.' + 'x'.repeat(43);
  const ui = screenHarness({ signupInvitation });
  ui.find('label', 'Логин').onChangeText('newuser');
  ui.find('label', 'Пароль').onChangeText('test-password'); ui.render();
  await ui.find('title', 'Создать аккаунт и войти').onPress(); ui.render();
  assert.deepEqual(ui.requests, []);
  ui.find('label', 'Повтор пароля').onChangeText('test-password'); ui.render();
  await ui.find('title', 'Создать аккаунт и войти').onPress();
  assert.equal(ui.requests.filter(r => r[0] === 'register').length, 1);
  assert.equal(ui.connected[0][1].device.status, 'trusted');
});


test('open registration returns to login without pretending the user is signed in', async () => {
  const server = {id: 'a'.repeat(32), networkId: 'public', name: 'Home', url: 'https://chosen.example', online: true, registration: 'open'};
  const ui = screenHarness({server});
  ui.find('title', 'Создать аккаунт · 100 ГБ').onPress(); ui.render();
  ui.find('label', 'Логин').onChangeText('newuser');
  ui.find('label', 'Пароль').onChangeText('synthetic-password');
  ui.find('label', 'Повтор пароля').onChangeText('synthetic-password'); ui.render();
  await ui.find('title', 'Создать аккаунт').onPress(); ui.render();
  assert.equal(ui.requests.find(r => r[0] === 'signup')[1], server.url);
  assert.equal(ui.connected.length, 0);
  assert.equal(ui.find('label', 'Пароль').value, '');
  assert.ok(ui.find('title', 'Войти'));
});

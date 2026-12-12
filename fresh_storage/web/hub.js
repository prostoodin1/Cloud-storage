const $ = id => document.getElementById(id);
let csrf = '';
let requestedServer = new URLSearchParams(location.search).get('server');
if (!/^[a-f0-9]{64}$/.test(requestedServer || '')) requestedServer = null;
let action = new URLSearchParams(location.hash.slice(1)).get('token');
if (action) history.replaceState(null, '', location.pathname);
const notice = message => { $('notice').textContent = message || ''; };
async function api(path, body) {
  const response = await fetch('/api' + path, {method: body === undefined ? 'GET' : 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf}, ...(body === undefined ? {} : {body: JSON.stringify(body)})});
  const value = await response.json();
  if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : 'Не удалось выполнить действие');
  return value;
}
const run = fn => async event => { event?.preventDefault(); try { await fn(event); } catch (error) { notice(error.message); } };
async function enter() {
  const me = await api('/me'); csrf = me.csrf;
  $('identity').textContent = me.user.email;
  $('auth').hidden = true; $('confirmation').hidden = true; $('cabinet').hidden = false;
  await servers();
  if (requestedServer) {
    const selected = requestedServer; requestedServer = null;
    const result = await api('/network/join', {installation: selected});
    const target = new URL(result.url); if (target.protocol !== 'https:') throw new Error('Неверный адрес');
    location.assign(target.href);
  }
}
async function servers() {
  if (!csrf) return;
  const data = await api('/network/servers');
  const rows = data.servers.map(server => {
    const row = document.createElement('section');
    const title = document.createElement('p'); title.textContent = `${server.name || "Cloud Storage"} · ${server.url} · ${server.online ? 'В сети' : 'Не в сети'} · ${server.access_mode === 'open' ? 'Открытый' : 'Закрытый'}${server.owned ? ' · Ваш сервер' : ''}`;
    const join = document.createElement('button'); join.textContent = server.access_mode === 'open' ? 'Подключиться' : 'Запросить доступ / войти'; join.disabled = !server.online;
    join.onclick = run(async () => { const result = await api('/network/join', {installation: server.id}); const target = new URL(result.url); if (target.protocol !== 'https:') throw new Error('Неверный адрес'); location.assign(target.href); });
    row.append(title, join);
    if (server.owned) {
      const revoke = document.createElement('button'); revoke.textContent = 'Отозвать установку';
      revoke.onclick = run(async () => { if (!confirm('Отключить эту установку от общей сети? Её файлы останутся на дисках владельца.')) return; await api('/network/revoke', {installation: server.id}); await servers(); });
      row.append(revoke);
      const transfer = document.createElement('button'); transfer.textContent = 'Перенести адрес на новую установку';
      transfer.onclick = run(async () => { const code = prompt('Введите код новой установки из терминала. Прежняя установка отключится. Файлы автоматически не переносятся.'); if (!code) return; await api('/network/transfer', {installation: server.id, code: code.trim().toUpperCase()}); await servers(); notice('Адрес перенесён. Новая установка завершит подключение автоматически.'); });
      row.append(transfer);
    }
    return row;
  });
  if (!rows.length) { const empty = document.createElement('p'); empty.textContent = 'Серверов пока нет. Привяжите установку кодом из терминала.'; rows.push(empty); }
  $('servers').replaceChildren(...rows);
}
$('login').onsubmit = run(async () => { const result = await api('/login', {email: $('email').value, password: $('password').value, remember: true}); $('password').value = ''; csrf = result.csrf; await enter(); notice('Вход выполнен'); });
$('register').onclick = run(async () => { $('password').value = ''; notice((await api('/register', {email: $('email').value})).message); });
$('forgot').onclick = run(async () => notice((await api('/forgot', {email: $('email').value})).message));
$('resend').onclick = run(async () => notice((await api('/resend', {email: $('email').value})).message));
$('confirm').onsubmit = run(async () => { const endpoint = location.pathname === '/reset' ? '/reset' : '/verify'; const result = await api(endpoint, {token: action, password: $('new-password').value}); action = ''; $('new-password').value = ''; history.replaceState(null, '', '/'); $('confirmation').hidden = true; if (result.csrf) { csrf = result.csrf; await enter(); } else { $('auth').hidden = false; notice(result.message); } });
$('pair').onsubmit = run(async () => { await api('/network/approve', {code: $('code').value.trim().toUpperCase()}); $('code').value = ''; notice('Сервер привязан. Терминал завершит подключение автоматически.'); await servers(); });
$('logout').onclick = run(async () => { await api('/logout', {}); csrf = ''; $('servers').replaceChildren(); $('cabinet').hidden = true; $('auth').hidden = false; notice('Вы вышли'); });
if (action && ['/verify', '/reset'].includes(location.pathname)) { $('auth').hidden = true; $('confirmation').hidden = false; }
else run(enter)();
setInterval(() => { if (csrf) servers().catch(error => notice(error.message)); }, 10000);

import {sha256} from './hash/sha2.js';

const $ = id => document.getElementById(id);
let csrf = '', parent = null, generation = 0, registering = false, sharing = null, sessionGeneration = 0;
const jobs = new Map();
let localJob = 0;
let uploadChunkBytes = 8 * 1024 ** 2;
const size = n => n < 1024 ? `${n} Б` : n < 1024 ** 2 ? `${(n / 1024).toFixed(1)} КБ` : n < 1024 ** 3 ? `${(n / 1024 ** 2).toFixed(1)} МБ` : `${(n / 1024 ** 3).toFixed(2)} ГБ`;
function loseSession() {
  csrf = ''; parent = null; generation++; sessionGeneration++;
  for (const job of jobs.values()) { job.paused = true; job.cancelled = true; job.controller?.abort(); }
  jobs.clear(); $('jobs').replaceChildren(); $('entries').replaceChildren(); $('links').replaceChildren();
  $('identity').textContent = ''; $('drive').hidden = true; $('logout').hidden = true; $('welcome').hidden = false;
  for (const id of ['preview', 'share-dialog']) if ($(id).open) $(id).close();
}
function notice(message = '', error = false) { $('notice').textContent = message; $('notice').className = error ? 'error' : ''; }
function run(fn) { return async (...args) => { try { await fn(...args); } catch (e) { notice(e.message, true); } }; }
async function api(path, options = {}) {
  const headers = {...options.headers};
  if (csrf) headers['X-CSRF-Token'] = csrf;
  if (options.body && typeof options.body === 'object' && !(options.body instanceof Blob)) {
    headers['Content-Type'] = 'application/json'; options.body = JSON.stringify(options.body);
  }
  const response = await fetch('/api' + path, {...options, headers, credentials: 'same-origin'});
  if (response.status === 401 && path !== '/login') loseSession();
  let result;
  try { result = await response.json(); }
  catch { throw new Error('Сервер временно недоступен. Повторите попытку.'); }
  if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : 'Не удалось выполнить запрос');
  return result;
}
function button(text, fn) { const el = document.createElement('button'); el.textContent = text; el.onclick = run(fn); return el; }
function text(tag, value, cls) { const el = document.createElement(tag); el.textContent = value; if (cls) el.className = cls; return el; }
function downloadLink(url) { const a = text('a', 'Скачать', 'button'); a.href = url + '?attachment=true'; return a; }
function preview(name, url) { $('preview-title').textContent = name; $('preview-frame').src = url; $('preview').showModal(); }
$('close-preview').onclick = () => { $('preview').close(); $('preview-frame').src = 'about:blank'; };
$('preview').addEventListener('close', () => $('preview-frame').src = 'about:blank');
function authMode() {
  $('auth-title').textContent = registering ? 'Создать личную папку' : 'Войти в свою папку';
  $('submit').textContent = registering ? 'Получить письмо' : 'Войти';
  $('switch').textContent = registering ? 'Уже есть аккаунт? Войти' : 'Создать аккаунт';
  $('password').parentElement.hidden = registering; $('password').required = !registering;
  $('remember').parentElement.hidden = registering;
  $('auth').querySelector('.muted').textContent = registering ? 'Отправим ссылку для подтверждения. Пароль вы зададите после перехода из письма.' : 'Не менее 12 символов';
}
$('switch').onclick = () => { registering = !registering; authMode(); notice(); };
$('auth').onsubmit = run(async e => {
  e.preventDefault(); $('submit').disabled = true;
  try {
    const data = await api(registering ? '/register' : '/login', {method: 'POST', body: {email: $('email').value, password: $('password').value, remember: $('remember').checked}});
    $('password').value = '';
    if (registering) notice(data.message); else { csrf = data.csrf; notice(); await enter(); }
  } finally { $('submit').disabled = false; }
});
for (const [id, endpoint] of [['forgot', '/forgot'], ['resend', '/resend']]) {
  $(id).onclick = run(async () => {
    if (!$('email').reportValidity()) return;
    $(id).disabled = true;
    try { notice((await api(endpoint, {method: 'POST', body: {email: $('email').value}})).message); }
    finally { $(id).disabled = false; }
  });
}
let actionToken = new URLSearchParams(location.hash.slice(1)).get('token');
if (actionToken) history.replaceState(null, '', location.pathname);
$('reset-form').onsubmit = run(async e => {
  e.preventDefault(); const submit = e.target.querySelector('button'); submit.disabled = true;
  try {
    const data = await api(location.pathname === '/verify' ? '/verify' : '/reset', {method: 'POST', body: {token: actionToken, password: $('new-password').value}});
    actionToken = ''; $('new-password').value = ''; $('reset-view').hidden = true; history.replaceState(null, '', '/');
    if (data.csrf) { csrf = data.csrf; await enter(); notice('Почта подтверждена. Ваша папка готова.'); }
    else { $('welcome').hidden = false; notice(data.message); }
  } finally { submit.disabled = false; }
});
async function enter() {
  const me = await api('/me'); csrf = me.csrf;
  uploadChunkBytes = me.upload_chunk_bytes || 8 * 1024 ** 2;
  $('welcome').hidden = true; $('drive').hidden = false; $('logout').hidden = false;
  $('identity').textContent = me.user.email;
  $('usage').textContent = `Хранится ${size(me.used)}` + (me.quota ? ` из ${size(me.quota)}` : ' · объём ограничен свободным местом сервера');
  await load(); await restoreJobs();
}
$('logout').onclick = run(async () => {
  if ([...jobs.values()].some(j => j.running) && !confirm('Приостановить загрузки и выйти?')) return;
  await api('/logout', {method: 'POST'}); sessionGeneration++;
  for (const job of jobs.values()) { job.paused = true; job.controller?.abort(); }
  location.replace('/');
});
async function load() {
  const version = ++generation, target = parent;
  const data = await api('/files' + (target ? '?parent=' + encodeURIComponent(target) : ''));
  if (version !== generation) return;
  $('breadcrumbs').replaceChildren(button('Мои файлы', async () => { parent = null; await load(); }));
  for (const crumb of data.breadcrumbs) $('breadcrumbs').append(text('span', '/'), button(crumb.name, async () => { parent = crumb.id; await load(); }));
  $('entries').replaceChildren();
  if (!data.entries.length) $('entries').append(text('p', 'Здесь пока пусто. Загрузите файл или создайте папку.', 'muted'));
  for (const item of data.entries) {
    const row = text('div', '', 'row'); row.dataset.id = item.id;
    const name = button((item.kind === 'folder' ? '▣ ' : '↗ ') + item.name, async () => {
      if (item.kind === 'folder') { parent = item.id; await load(); }
      else preview(item.name, `/api/files/${item.id}/content`);
    });
    name.className = 'name'; row.append(name, text('span', item.kind === 'file' ? size(item.size) : 'Папка', 'meta'));
    if (item.kind === 'file') {
      row.append(downloadLink(`/api/files/${item.id}/content`), button('Поделиться', () => {
        sharing = item.id; $('share-url').value = ''; $('share-dialog').showModal();
      }));
    }
    row.append(button('Переименовать', async () => {
      const name = prompt('Новое имя', item.name); if (!name) return;
      await api('/files/' + item.id, {method: 'PATCH', body: {name}}); await load();
    }), button('Удалить', async () => {
      if (!confirm(`Удалить «${item.name}»${item.kind === 'folder' ? ' и всё содержимое' : ''}?`)) return;
      await api('/files/' + item.id, {method: 'DELETE'}); await load();
    }));
    $('entries').append(row);
  }
}
$('new-folder').onclick = run(async () => { const name = prompt('Имя папки'); if (name) { await api('/folders', {method: 'POST', body: {name, parent}}); await load(); } });
$('files-tab').onclick = run(async () => { $('file-view').hidden = false; $('links').hidden = true; await load(); });
async function links() {
  $('links').replaceChildren();
  for (const item of await api('/shares')) {
    const row = text('div', '', 'row'), active = !item.revoked && item.expires * 1000 > Date.now();
    row.append(text('span', item.name, 'name'), text('span', active ? 'До ' + new Date(item.expires * 1000).toLocaleString() : 'Недоступна', 'meta'));
    if (active) {
      const input = document.createElement('input'); input.value = item.url; input.readOnly = true;
      row.append(button('Скопировать', () => copy(item.url)), button('Отключить', async () => { await api('/shares/' + item.id, {method: 'DELETE'}); await links(); }), input);
    }
    $('links').append(row);
  }
  if (!$('links').children.length) $('links').append(text('p', 'Ссылок пока нет. Нажмите «Поделиться» рядом с файлом.', 'muted'));
}
$('links-tab').onclick = run(async () => { $('file-view').hidden = true; $('links').hidden = false; await links(); });
$('close-share').onclick = () => $('share-dialog').close();
$('create-share').onclick = run(async () => { const data = await api(`/files/${sharing}/shares`, {method: 'POST', body: {hours: Number($('share-hours').value)}}); $('share-url').value = data.url; });
async function copy(value) {
  if (!value) return;
  if (navigator.clipboard) { await navigator.clipboard.writeText(value); notice('Ссылка скопирована'); }
  else notice('Выделите ссылку и скопируйте её вручную');
}
$('copy-share').onclick = run(() => copy($('share-url').value));

function draw(job) {
  if (!job.element) { job.element = text('div', '', 'job'); $('jobs').append(job.element); }
  const progress = document.createElement('progress'); progress.max = job.size || 1; progress.value = job.received || 0;
  job.element.replaceChildren(text('strong', job.name), text('div', job.message || `${size(job.received || 0)} / ${size(job.size)}`), progress);
  if (job.running) job.element.append(button('Пауза', () => { job.paused = true; job.controller?.abort(); }));
  else if (job.file) job.element.append(button('Продолжить', () => transfer(job)));
  else job.element.append(button('Выбрать исходный файл', () => {
    const input = document.createElement('input'); input.type = 'file'; input.onchange = run(async () => {
      const file = input.files[0]; if (!file) return;
      const hash = await checksum(file, job);
      if (file.size !== job.size || hash !== job.sha256) throw new Error('Это другой файл. Выберите тот же исходный файл для продолжения');
      job.file = file; await transfer(job);
    }); input.click();
  }));
  job.element.append(button('Отменить', async () => {
    job.cancelled = true; job.paused = true; job.controller?.abort();
    if (job.id) await api('/uploads/' + job.id, {method: 'DELETE'});
    job.element.remove(); jobs.delete(job.id || job.local);
  }));
}
async function checksum(file, job) {
  const hash = sha256.create();
  for (let offset = 0; offset < file.size; offset += 8 * 1024 ** 2) {
    if (job.cancelled || job.session !== sessionGeneration) throw new Error('Загрузка отменена');
    hash.update(new Uint8Array(await file.slice(offset, offset + 8 * 1024 ** 2).arrayBuffer()));
    job.message = `Подготовка файла: ${Math.min(100, Math.round((offset + 8 * 1024 ** 2) / file.size * 100))}%`; draw(job);
  }
  return Array.from(hash.digest(), b => b.toString(16).padStart(2, '0')).join('');
}
async function transfer(job) {
  if (job.running || job.cancelled) return;
  job.running = true; job.paused = false; job.message = 'Подготовка…'; draw(job);
  try {
    if (!job.id) {
      job.sha256 = await checksum(job.file, job);
      if (job.paused || job.cancelled) return;
      let status;
      try { status = await api('/uploads', {method: 'POST', body: {name: job.name, parent: job.parent, size: job.size, sha256: job.sha256}}); }
      catch (error) {
        // The server may have created the upload even if its response was lost.
        const existing = await api('/uploads');
        status = existing.find(item => item.name === job.name && item.parent === job.parent && item.size === job.size && item.sha256 === job.sha256);
        if (!status) throw error;
      }
      jobs.delete(job.local); Object.assign(job, status); jobs.set(job.id, job);
    }
    let status = await api('/uploads/' + job.id); job.received = status.received;
    while (job.received < job.size && !job.paused && !job.cancelled) {
      job.controller = new AbortController(); job.message = ''; draw(job);
      status = await api('/uploads/' + job.id, {method: 'PUT', headers: {'Upload-Offset': String(job.received), 'Content-Type': 'application/octet-stream'}, body: job.file.slice(job.received, job.received + uploadChunkBytes), signal: job.controller.signal});
      job.received = status.received;
    }
    if (job.paused || job.cancelled) return;
    job.message = 'Проверка целостности на сервере…'; draw(job);
    await api('/uploads/' + job.id + '/complete', {method: 'POST'});
    jobs.delete(job.id); job.element.remove(); notice(`Загружен: ${job.name}`); await load();
  } catch (e) {
    if (!job.cancelled) job.message = job.paused ? 'Приостановлено. Можно продолжить.' : 'Загрузка остановлена: ' + e.message;
  } finally {
    job.running = false; job.controller = null;
    if (!job.cancelled && jobs.has(job.id || job.local)) { if (job.paused) job.message = 'Приостановлено'; draw(job); }
  }
}
async function restoreJobs() {
  for (const item of await api('/uploads')) if (!jobs.has(item.id)) {
    const job = {...item, session: sessionGeneration, message: 'Незавершённая загрузка. Выберите исходный файл, чтобы продолжить.'}; jobs.set(item.id, job); draw(job);
  }
}
$('file-input').onchange = run(async e => {
  const target = parent, selected = [...e.target.files], selectedSession = sessionGeneration; e.target.value = '';
  for (const file of selected) {
    if (selectedSession !== sessionGeneration) break;
    const job = {local: 'local-' + (++localJob), file, name: file.name, size: file.size, parent: target, session: sessionGeneration};
    jobs.set(job.local, job); draw(job); await transfer(job);
  }
});

async function start() {
  const central = new URLSearchParams(location.hash.slice(1)).get('cloud-login');
  if (central) {
    history.replaceState(null, '', location.pathname);
    const envelope = JSON.parse(atob(central.replaceAll('-', '+').replaceAll('_', '/')));
    const result = await api('/network/join', {method: 'POST', body: envelope});
    if (result.csrf) { csrf = result.csrf; await enter(); }
    else notice(result.message);
    return;
  }
  if (location.pathname.startsWith('/s/')) {
    $('welcome').hidden = true;
    const token = location.pathname.slice(3), item = await api('/public/' + token);
    $('public').hidden = false; $('public-name').textContent = item.name;
    $('public-info').textContent = `${size(item.size)} · доступно до ${new Date(item.expires * 1000).toLocaleString()}`;
    $('public-download').href = `/api/public/${token}/content?attachment=true`;
    $('public-preview').onclick = () => preview(item.name, `/api/public/${token}/content`); return;
  }
  if (location.pathname === '/verify' || location.pathname === '/reset') {
    $('welcome').hidden = true;
    if (!actionToken) { notice('В ссылке нет кода. Откройте полную ссылку из письма или запросите новое письмо.', true); $('welcome').hidden = false; return; }
    $('reset-view').hidden = false;
    $('reset-view').querySelector('h1').textContent = location.pathname === '/verify' ? 'Задайте пароль для своей папки' : 'Новый пароль'; return;
  }
  try {
    const network = await api('/network/info');
    if (network.managed) {
      const link = document.createElement('a'); link.textContent = 'Войти через общий аккаунт Cloud Storage'; link.href = network.sign_in_url;
      $('welcome').prepend(link); $('switch').hidden = true;
    }
  } catch { /* Local login remains available if the network is not configured. */ }
  try { await enter(); } catch { $('welcome').hidden = false; $('drive').hidden = true; }
}
run(start)();

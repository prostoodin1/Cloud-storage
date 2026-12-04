const BACKEND = 'https://cloud-storage.prosto-v-odin1.workers.dev';
const MUTATIONS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);
const allowed = path => [
  '/v1/health', '/v1/portal/server', '/v1/public/servers', '/v1/account',
].includes(path) || /^\/v1\/web\/(login|signup|session|logout|pair|account|shares)$/.test(path)
  || /^\/v1\/(spaces|uploads|public\/shares)\//.test(path) || path === '/v1/spaces';

const json = (body, status = 200) => Response.json(body, {status, headers: {'Cache-Control': 'no-store'}});

function secure(response) {
  const headers = new Headers(response.headers);
  headers.set('Cache-Control', 'no-store');
  headers.set('X-Content-Type-Options', 'nosniff');
  headers.set('Referrer-Policy', 'same-origin');
  headers.set('X-Frame-Options', 'DENY');
  headers.set('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob: data:; media-src 'self' blob:; frame-src 'self' blob:; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'");
  return new Response(response.body, {status: response.status, headers});
}

function proxyHeaders(request) {
  const headers = new Headers();
  for (const name of ['accept', 'content-type', 'content-length', 'range', 'if-match', 'if-none-match', 'upload-offset', 'x-csrf-token']) {
    if (request.headers.has(name)) headers.set(name, request.headers.get(name));
  }
  // Forward only this application's session, never unrelated site or Cloudflare cookies.
  const session = (request.headers.get('cookie') || '').split(';').map(value => value.trim())
    .find(value => /^cloud_storage_session=[A-Za-z0-9_-]+$/.test(value));
  if (session) headers.set('Cookie', session);
  headers.set('skip_zrok_interstitial', '1');
  if (MUTATIONS.has(request.method)) {
    headers.set('Origin', BACKEND);
    headers.set('Sec-Fetch-Site', 'same-origin');
  }
  return headers;
}

async function callBackend(env, path, request, method = request.method, body = undefined) {
  const headers = proxyHeaders(request);
  if (body !== undefined) {
    headers.delete('content-length');
    headers.set('content-type', 'application/json');
  }
  const init = {method, headers, redirect: 'manual', duplex: 'half'};
  if (!['GET', 'HEAD'].includes(method)) init.body = body === undefined ? request.body : JSON.stringify(body);
  return env.STORAGE_SERVER.fetch(new Request(new URL(path, BACKEND), init));
}

async function legacyInfo(env, request, siteOrigin) {
  const response = await callBackend(env, '/v1/health', request, 'GET');
  if (!response.ok) return null;
  const health = await response.json();
  if (health.status !== 'ok') return null;
  const id = [...new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(BACKEND)))].map(value => value.toString(16).padStart(2, '0')).join('').slice(0, 32);
  return {id, network_id: 'public', name: health.server_name || 'Cloud Storage', url: siteOrigin,
    online: true, registration: 'upgrade-required', quota_gib: null, server_version: health.version};
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname;
    if (path === '/site-health') return secure(json({site: 'Cloud Storage', status: 'ok'}));
    if (!path.startsWith('/v1/')) {
      if (!['GET', 'HEAD'].includes(request.method)) return secure(json({detail: 'Method not allowed'}, 405));
      const asset = new URL(request.url);
      if (/^\/s\/csh_[A-Za-z0-9_-]+$/.test(path)) asset.pathname = '/share.html';
      return secure(await env.ASSETS.fetch(new Request(asset, request)));
    }
    if (!allowed(path)) return secure(json({detail: 'Not found'}, 404));
    if (MUTATIONS.has(request.method) && (request.headers.get('origin') !== url.origin
      || !['same-origin', 'none'].includes(request.headers.get('sec-fetch-site') || 'same-origin'))) {
      return secure(json({detail: 'Запрос с другого сайта запрещён'}, 403));
    }
    try {
      let response = await callBackend(env, path + url.search, request);
      if (request.method === 'GET' && ['/v1/public/servers', '/v1/portal/server'].includes(path)) {
        if (response.status === 404) {
          const current = await legacyInfo(env, request, url.origin);
          if (!current) return secure(json({detail: 'Сервер файлов сейчас недоступен. Сам сайт продолжает работать.'}, 503));
          return secure(json(path.endsWith('/servers') ? {servers: [current]} : current));
        }
        if (response.ok) {
          const data = await response.json();
          for (const row of path.endsWith('/servers') ? data.servers : [data]) {
            if (row.url?.replace(/\/$/, '') === BACKEND) row.url = url.origin;
          }
          return secure(json(data));
        }
      }
      if (path === '/v1/web/signup' && response.status === 404) {
        return secure(json({detail: 'Сайт готов. Для регистрации нужно установить Cloud Storage Server b14.'}, 503));
      }
      if (path === '/v1/web/account' && response.status === 404 && request.method === 'GET') {
        const accountResponse = await callBackend(env, '/v1/account', request, 'GET');
        if (!accountResponse.ok) return secure(accountResponse);
        const spaceResponse = await callBackend(env, '/v1/spaces', request, 'GET');
        if (!spaceResponse.ok) return secure(spaceResponse);
        const [account, spaces] = await Promise.all([accountResponse.json(), spaceResponse.json()]);
        return secure(json({username: account.username, quota_bytes: account.quota_bytes ?? spaces.find(space => space.kind === 'personal')?.quota_bytes ?? null,
          password: null, servers: [{name: 'Cloud Storage', url: url.origin}]}));
      }
      // The old server already supports authenticated password changes at this route.
      // JSON bodies are copied only for this small, bounded request, never for file streams.
      if (path === '/v1/web/account' && response.status === 404 && request.method === 'PATCH') {
        return secure(json({detail: 'Для изменения данных из нового кабинета обновите сервер до b14.'}, 503));
      }
      return secure(response);
    } catch {
      return secure(json({detail: 'Сервер файлов сейчас недоступен. Проверьте, что Cloud Storage Server включён.'}, 503));
    }
  },
};

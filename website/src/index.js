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
  headers.set('Content-Security-Policy', "default-src 'self'; script-src 'self' https://challenges.cloudflare.com; style-src 'self'; img-src 'self' blob: data:; media-src 'self' blob:; frame-src 'self' blob: https://challenges.cloudflare.com; connect-src 'self' https://challenges.cloudflare.com; base-uri 'none'; form-action 'self'; frame-ancestors 'none'");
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
  if (['/v1/health', '/v1/public/servers', '/v1/portal/server'].includes(path)) init.signal = AbortSignal.timeout(6000);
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

const captchaActions = new Map([
  ['/v1/web/signup', 'signup'], ['/v1/web/login', 'login'], ['/v1/web/pair', 'pair'],
]);

async function smallJson(request) {
  const reader = request.body?.getReader();
  if (!reader) throw new Error('invalid-json');
  const chunks = [];
  let length = 0;
  while (true) {
    const {value, done} = await reader.read();
    if (done) break;
    length += value.byteLength;
    if (length > 16384) { await reader.cancel(); throw new Error('too-large'); }
    chunks.push(value);
  }
  const bytes = new Uint8Array(length);
  let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
  const data = JSON.parse(new TextDecoder().decode(bytes));
  if (!data || typeof data !== 'object' || Array.isArray(data)) throw new Error('invalid-json');
  return data;
}

async function verifyCaptcha(request, env, action, data) {
  if (!env.TURNSTILE_SECRET || !env.TURNSTILE_SITE_KEY) {
    return json({detail: 'Защита от спама временно недоступна. Попробуйте позже.'}, 503);
  }
  const token = data.captcha_token;
  if (typeof token !== 'string' || !token.trim() || token.length > 2048) {
    return json({detail: 'Пройдите проверку «Я не робот» перед отправкой формы.'}, 422);
  }
  try {
    const body = new URLSearchParams({secret: env.TURNSTILE_SECRET, response: token});
    const ip = request.headers.get('CF-Connecting-IP');
    if (ip) body.set('remoteip', ip);
    const response = await fetch('https://challenges.cloudflare.com/turnstile/v0/siteverify', {
      method: 'POST', body, signal: AbortSignal.timeout(10000),
    });
    if (!response.ok) return json({detail: 'Проверка защиты временно недоступна. Попробуйте позже.'}, 503);
    const result = await response.json();
    if (result.success !== true || result.action !== action || result.hostname !== new URL(request.url).hostname) {
      return json({detail: 'Проверка не пройдена или истекла. Обновите капчу и повторите.'}, 403);
    }
  } catch {
    return json({detail: 'Не удалось проверить капчу. Попробуйте ещё раз.'}, 503);
  }
  return null;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname;
    if (path === '/account' || path.startsWith('/account/')) {
      const asset = new URL(request.url);
      asset.pathname = path === '/account' || path === '/account/' ? '/account/index.html' : path;
      if (!['GET', 'HEAD'].includes(request.method)) return secure(json({detail:'Method not allowed'},405));
      return secure(await env.ASSETS.fetch(new Request(asset, request)));
    }
    if (path.startsWith('/v2/')) {
      if (!env.IDENTITY) return secure(json({detail:'Единый аккаунт ещё не включён. Существующий вход на сервер продолжает работать.',enabled:false},503));
      if (MUTATIONS.has(request.method) && request.headers.get('origin') && request.headers.get('origin') !== url.origin) return secure(json({detail:'Запрос с другого сайта запрещён'},403));
      try {
        const headers = new Headers();
        for (const name of ['content-type','authorization','origin','x-csrf-token']) if (request.headers.has(name)) headers.set(name,request.headers.get(name));
        const cookie=(request.headers.get('cookie')||'').split(';').map(value=>value.trim()).find(value=>/^cs_identity=[A-Za-z0-9_-]+$/.test(value));
        if(cookie) headers.set('Cookie',cookie);
        const storage=/^\/v2\/storage\/([A-Za-z0-9_-]+)\/(spaces(?:\/.*)?|uploads\/.*)$/.exec(path);
        const migration=/^\/v2\/migration\/([A-Za-z0-9_-]+)$/.exec(path);
        if(migration){
          if(request.method!=='POST')return secure(json({detail:'Method not allowed'},405));
          const payload=await smallJson(request);
          const grant=await env.IDENTITY.fetch(new Request(new URL('/v2/servers/'+migration[1]+'/ticket',request.url),{method:'POST',headers}));
          if(!grant.ok)return secure(grant);
          const data=await grant.json(),target=new URL(data.server_url);
          if(target.protocol!=='https:'||!(env.IDENTITY_STORAGE_ORIGINS||'').split(',').map(value=>value.trim()).includes(target.origin))return secure(json({detail:'Маршрут сервера ещё не подготовлен'},503));
          return secure(await fetch(new Request(new URL('/v1/identity/link-legacy',target),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ticket:'csi_'+data.ticket,username:payload.username,password:payload.password}),redirect:'manual'})));
        }
        if(storage){
          // Ask the authority to check the session, CSRF and membership. Never
          // forward its global cookie or token to a storage server.
          const grant=await env.IDENTITY.fetch(new Request(new URL('/v2/servers/'+storage[1]+'/ticket',request.url),{method:['GET','HEAD'].includes(request.method)?'GET':'POST',headers}));
          if(!grant.ok)return secure(grant);
          const data=await grant.json();
          const target=new URL(data.server_url);
          const origins=(env.IDENTITY_STORAGE_ORIGINS||'').split(',').map(value=>value.trim());
          if(target.protocol!=='https:'||target.username||target.password||!origins.includes(target.origin))return secure(json({detail:'Маршрут сервера ещё не подготовлен'},503));
          const route='/v1/'+storage[2]+url.search;
          if(storage[2].split('/').some(part=>['.','..'].includes(part)))return secure(json({detail:'Not found'},404));
          const outgoing=new Headers({'Authorization':'Bearer csi_'+data.ticket});
          for(const name of ['content-type','upload-offset','range','if-range','if-match','prefer'])if(request.headers.has(name))outgoing.set(name,request.headers.get(name));
          const result=await fetch(new Request(new URL(route,target),{method:request.method,headers:outgoing,body:['GET','HEAD'].includes(request.method)?undefined:request.body,redirect:'manual',duplex:'half'}));
          const clean=new Headers(result.headers);clean.delete('set-cookie');
          return secure(new Response(result.body,{status:result.status,headers:clean}));
        }
        return secure(await env.IDENTITY.fetch(new Request(request.url,{method:request.method,headers,body:['GET','HEAD'].includes(request.method)?undefined:request.body,duplex:'half',redirect:'manual'})));
      }catch{return secure(json({detail:'Служба аккаунтов временно недоступна. Ваши файлы остаются на сервере.'},503));}
    }
    if (path === '/site-health') return secure(json({site: 'Cloud Storage', status: 'ok'}));
    if (path === '/v1/site/captcha' && request.method === 'GET') {
      return secure(json({enabled: Boolean(env.TURNSTILE_SECRET && env.TURNSTILE_SITE_KEY), sitekey: env.TURNSTILE_SITE_KEY || ''}));
    }
    if (path === '/v1/site/servers' && request.method === 'GET') {
      const checked_at = new Date().toISOString();
      try {
        const healthResponse = await callBackend(env, '/v1/health', request, 'GET');
        if (!healthResponse.ok || (await healthResponse.clone().json()).status !== 'ok') throw Error('unreachable');
        const health = await healthResponse.json();
        let current = await legacyInfo(env, request, url.origin);
        let peers = [];
        try {
          const response = await callBackend(env, '/v1/public/servers', request, 'GET');
          if (response.ok) {
            const data = await response.json();
            const own = data.servers.find(row => row.url?.replace(/\/$/, '') === BACKEND);
            if (own) current = {...own, url: url.origin};
            peers = data.servers.filter(row => row.url?.replace(/\/$/, '') !== BACKEND)
              .map(row => ({...row, status_source: 'heartbeat', checked_at}));
          }
        } catch { /* A working health endpoint still permits existing account login. */ }
        if (!current) throw Error('unreachable');
        return secure(json({checked_at, servers: [{...current, online: true, server_version: health.version,
          status_source: 'health', checked_at}, ...peers]}));
      } catch {
        return secure(json({checked_at, servers: [{id: 'own-server', name: 'Cloud Storage', url: url.origin,
          online: false, registration: 'unavailable', quota_gib: null, status_source: 'health', checked_at}]}));
      }
    }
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
      let payload;
      if (request.method === 'POST' && captchaActions.has(path)) {
        try { payload = await smallJson(request); }
        catch (error) { return secure(json({detail: 'Некорректная или слишком большая форма.'}, error.message === 'too-large' ? 413 : 400)); }
        const rejected = await verifyCaptcha(request, env, captchaActions.get(path), payload);
        if (rejected) return secure(rejected);
        delete payload.captcha_token;
        delete payload['cf-turnstile-response'];
      }
      let response = await callBackend(env, path + url.search, request, request.method, payload);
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

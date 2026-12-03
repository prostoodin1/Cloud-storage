export type Invitation = {
  code: string;
  serverUrl: string;
  serverUrls: string[];
  username: string;
  certificateFingerprint: string;
};

export function isLocalCloudAddress(address: string): boolean {
  const parsed = new URL(address);
  if (parsed.protocol !== 'https:') return false;
  const host = parsed.hostname.toLowerCase().replace(/^\[|\]$/g, '');
  if (host === 'localhost' || host.endsWith('.local') || host === '::1'
    || /^f[cd][0-9a-f]{2}:/.test(host) || /^fe[89ab][0-9a-f]:/.test(host)) return true;
  const parts = host.split('.').map(Number);
  return parts.length === 4 && parts.every(value => Number.isInteger(value) && value >= 0 && value <= 255)
    && (parts[0] === 10 || parts[0] === 127 || (parts[0] === 172 && parts[1]! >= 16 && parts[1]! <= 31)
      || (parts[0] === 192 && parts[1] === 168) || (parts[0] === 169 && parts[1] === 254));
}

function serverAddress(value: unknown): string {
  if (typeof value !== 'string') throw new Error('В коде нет адреса облака.');
  const parsed = new URL(value.trim());
  if (!['http:', 'https:'].includes(parsed.protocol) || !parsed.hostname
    || parsed.username || parsed.password || parsed.search || parsed.hash
    || !['', '/'].includes(parsed.pathname)) {
    throw new Error('В коде некорректный адрес облака.');
  }
  return parsed.origin;
}

// React Native does not require a Buffer/atob polyfill for this small decoder.
function decodePayload(value: string): unknown {
  if (!/^[A-Za-z0-9_-]+$/.test(value) || value.length > 4096 || value.length % 4 === 1) {
    throw new Error('Код подключения повреждён.');
  }
  const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_';
  let accumulator = 0;
  let bits = 0;
  let escaped = '';
  for (const character of value) {
    accumulator = (accumulator << 6) | alphabet.indexOf(character);
    bits += 6;
    if (bits >= 8) {
      bits -= 8;
      escaped += `%${((accumulator >>> bits) & 255).toString(16).padStart(2, '0')}`;
    }
  }
  if (bits && (accumulator & ((1 << bits) - 1))) throw new Error('Код подключения повреждён.');
  return JSON.parse(decodeURIComponent(escaped));
}

function parseDynamicCode(candidate: string): Invitation {
  const parts = candidate.split('.');
  if (parts.length !== 3 || !/^[A-Za-z0-9_-]{43}$/.test(parts[2] ?? '')) {
    throw new Error('Код подключения повреждён.');
  }
  const value = decodePayload(parts[1] ?? '');
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error('Код подключения повреждён.');
  }
  const payload = value as Record<string, unknown>;
  const keys = Object.keys(payload).sort().join(',');
  if (!['a,exp,f,n,s,sid,v', 'a,exp,f,n,s,sid,u,v'].includes(keys)
    || payload.v !== 3 || !Number.isSafeInteger(payload.exp)
    || typeof payload.sid !== 'string' || !/^[a-f0-9]{16,64}$/.test(payload.sid)
    || typeof payload.n !== 'string' || !/^[A-Za-z0-9_-]{16,64}$/.test(payload.n)
    || typeof payload.f !== 'string' || !/^(?:[a-fA-F0-9]{64})?$/.test(payload.f)
    || ('u' in payload && (typeof payload.u !== 'string' || !/^[a-f0-9-]{36}$/.test(payload.u)))
    || !Array.isArray(payload.a) || payload.a.length > 8) {
    throw new Error('Код подключения повреждён.');
  }
  const serverUrl = serverAddress(payload.s);
  // This is an address hint, not client-side signature verification. The phone
  // always signs in to an existing account; it never redeems a generic CS3 code
  // (the server's desktop flow can create an account when redeeming that code).
  return {
    code: candidate,
    serverUrl,
    serverUrls: [...new Set([serverUrl, ...payload.a.map(serverAddress)])],
    username: '',
    certificateFingerprint: payload.f.toLowerCase(),
  };
}

export function parseInvitation(value: string): Invitation {
  const candidate = value.trim();
  if (/^CS3\./i.test(candidate)) return parseDynamicCode(candidate);
  if (!candidate.toLocaleLowerCase().startsWith('cloudstorage://pair?')) {
    throw new Error('Нужен код CS3 или ссылка cloudstorage://pair из Server Manager.');
  }
  const parsed = new URL(candidate);
  const code = (parsed.searchParams.get('code') ?? '').trim().toLocaleUpperCase();
  const serverUrl = serverAddress(parsed.searchParams.get('server'));
  const alternateUrls = parsed.searchParams.getAll('alt')
    .filter(item => /^https?:\/\//i.test(item)).map(serverAddress);
  const username = (parsed.searchParams.get('username') ?? '').trim();
  const certificateFingerprint = (parsed.searchParams.get('fingerprint') ?? '').replace(/:/g, '').trim().toLowerCase();
  if (!/^[A-Z0-9]{4}-?[A-Z0-9]{4}$/.test(code) || username.length > 128
    || !/^(?:[a-f0-9]{64})?$/.test(certificateFingerprint)
    || parsed.searchParams.getAll('fingerprint').length > 1
    || parsed.searchParams.getAll('code').length !== 1
    || parsed.searchParams.getAll('server').length !== 1 || alternateUrls.length > 8) {
    throw new Error('Ссылка подключения повреждена или не содержит адрес сервера.');
  }
  return { code, serverUrl, serverUrls: [...new Set([serverUrl, ...alternateUrls])], username, certificateFingerprint };
}

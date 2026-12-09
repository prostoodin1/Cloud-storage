import { fetch } from 'expo/fetch';
import * as SecureStore from 'expo-secure-store';
import { CLOUD_ORIGIN } from './deployment';
import { isLocalCloudAddress } from './invitations';

export type NetworkInvitation = { networkId: string; token: string; serverId: string; signup: string; networkCode: string };
export type DirectoryServer = { id: string; networkId: string; name: string; url: string; online: boolean; registration?: string; quota_gib?: number };
const KEY = 'cloud-network-invitation-v1';

function decode(value: string): unknown {
  if (!/^[A-Za-z0-9_-]+$/.test(value) || value.length > 1800 || value.length % 4 === 1) throw new Error('Приглашение повреждено.');
  const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_';
  let bits = 0, number = 0, escaped = '';
  for (const c of value) {
    number = (number << 6) | alphabet.indexOf(c); bits += 6;
    if (bits >= 8) { bits -= 8; escaped += '%' + ((number >>> bits) & 255).toString(16).padStart(2, '0'); }
  }
  if (bits && (number & ((1 << bits) - 1))) throw new Error('Приглашение повреждено.');
  return JSON.parse(decodeURIComponent(escaped));
}

export function parseNetworkInvitation(input: string): NetworkInvitation {
  let code = input.trim(), serverId = '', signup = '';
  if (code.length > 2048) throw new Error('Приглашение слишком большое.');
  if (code.startsWith('CSJ1.')) {
    const value = decode(code.slice(5)) as Record<string, unknown>;
    if (!value || Array.isArray(value) || Object.keys(value).sort().join(',') !== 'a,n,s'
      || typeof value.n !== 'string' || typeof value.s !== 'string' || typeof value.a !== 'string'
      || !/^[a-f0-9]{32}$/.test(value.s) || !/^CSA1\.[A-Za-z0-9_-]{43}$/.test(value.a)) throw new Error('Приглашение аккаунта повреждено.');
    code = value.n; serverId = value.s; signup = value.a;
  }
  const match = /^CSN1\.([a-f0-9]{32})\.([A-Za-z0-9_-]{43})$/.exec(code);
  if (!match) throw new Error('Нужно приглашение для клиента: попросите его у владельца сервера.');
  return { networkId: match[1]!, token: match[2]!, serverId, signup, networkCode: code };
}

export function validateDirectory(value: unknown, invitation: NetworkInvitation): { name: string; servers: DirectoryServer[] } {
  const data = value as { network_id?: unknown; name?: unknown; servers?: unknown };
  if (!data || data.network_id !== invitation.networkId || typeof data.name !== 'string'
    || data.name.length > 80 || !Array.isArray(data.servers) || data.servers.length > 32) throw new Error('Каталог вернул некорректный список серверов.');
  const ids = new Set<string>();
  const servers = data.servers.map((entry: unknown) => {
    const row = entry as Record<string, unknown>;
    if (!row || typeof row.id !== 'string' || !/^[a-f0-9]{32}$/.test(row.id) || ids.has(row.id)
      || typeof row.name !== 'string' || !row.name.trim() || row.name.length > 80
      || typeof row.online !== 'boolean' || typeof row.url !== 'string') throw new Error('Каталог вернул некорректный сервер.');
    const url = new URL(row.url);
    if (url.protocol !== 'https:' || isLocalCloudAddress(url.origin) || !url.hostname.includes('.') || url.username || url.password || url.search || url.hash
      || !['', '/'].includes(url.pathname) || (url.port && url.port !== '443')) throw new Error('У сервера нет защищённого интернет-адреса.');
    ids.add(row.id);
    return { id: row.id, networkId: invitation.networkId, name: row.name, url: url.origin, online: row.online };
  });
  return { name: data.name, servers };
}

export async function listNetworkServers(code: string) {
  const invitation = parseNetworkInvitation(code);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 15000);
  try {
    const response = await fetch(`${CLOUD_ORIGIN}/v1/directory/networks/${invitation.networkId}/servers`, {
      headers: { Authorization: `Bearer ${invitation.token}` }, redirect: 'error', signal: controller.signal,
    });
    if (!response.ok) throw new Error(response.status === 404 ? 'Приглашение сети не действует. Попросите владельца выдать новое.' : 'Каталог сейчас недоступен. Повторите позже.');
    const text = await response.text();
    if (text.length > 65536) throw new Error('Ответ каталога слишком большой.');
    return { ...validateDirectory(JSON.parse(text), invitation), invitation };
  } finally { clearTimeout(timer); }
}

export async function saveNetworkInvitation(code: string) {
  parseNetworkInvitation(code);
  await SecureStore.setItemAsync(KEY, code.trim());
}
export async function loadNetworkInvitation(): Promise<string> { return (await SecureStore.getItemAsync(KEY)) ?? ''; }
export async function clearPendingRegistration() {
  const code = await loadNetworkInvitation();
  if (code) await saveNetworkInvitation(parseNetworkInvitation(code).networkCode);
}

export async function listPublicServers(): Promise<DirectoryServer[]> {
  const controller = new AbortController(); const timer = setTimeout(() => controller.abort(), 15000);
  try {
    const response = await fetch(CLOUD_ORIGIN + '/v1/public/servers', { signal: controller.signal, redirect: 'error' });
    if (!response.ok) throw new Error('Список серверов недоступен. Повторите позже.');
    const data = await response.json() as { servers: Record<string, unknown>[] };
    const invitation = { networkId: 'public', token: '', serverId: '', signup: '', networkCode: '' };
    const checked = validateDirectory({ network_id: 'public', name: 'Cloud Storage', servers: data.servers }, invitation).servers;
    return checked.map((server, index) => ({ ...server, registration: String(data.servers[index]?.registration ?? 'invitation'), quota_gib: Number(data.servers[index]?.quota_gib ?? 100) }));
  } finally { clearTimeout(timer); }
}

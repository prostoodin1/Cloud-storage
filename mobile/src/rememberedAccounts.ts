import * as SecureStore from 'expo-secure-store';
import { sha256 } from '@noble/hashes/sha2.js';
import { bytesToHex, utf8ToBytes } from '@noble/hashes/utils.js';
import type { ConnectionProfile } from './types';
import type { DirectoryServer } from './network';

type Remembered = { profile: ConnectionProfile; token: string; session: string };
const INDEX = 'cloud-remembered-accounts-v1';
function key(profile: ConnectionProfile) {
  return 'ca-' + bytesToHex(sha256(utf8ToBytes(`${profile.networkId ?? ''}/${profile.serverId ?? profile.serverUrl}/${profile.userId ?? profile.username}`))).slice(0, 32);
}
async function index(): Promise<string[]> {
  try {
    const list = JSON.parse((await SecureStore.getItemAsync(INDEX)) ?? '[]');
    return Array.isArray(list) ? list.filter(value => typeof value === 'string' && /^ca-[a-f0-9]{32}$/.test(value)).slice(0, 32) : [];
  } catch { return []; }
}
export async function rememberAccount(profile: ConnectionProfile, token: string, session: string) {
  if (!token) return;
  const id = key(profile);
  await SecureStore.setItemAsync(id, JSON.stringify({ profile, token, session }));
  const all = [id, ...(await index()).filter(value => value !== id)];
  const keys = all.slice(0, 32);
  for (const expired of all.slice(32)) await SecureStore.deleteItemAsync(expired);
  await SecureStore.setItemAsync(INDEX, JSON.stringify(keys));
}
export async function restoreAccount(server: DirectoryServer): Promise<Remembered | null> {
  for (const id of await index()) {
    try {
      const record = JSON.parse((await SecureStore.getItemAsync(id)) ?? 'null') as Remembered | null;
      if (record?.profile && record.token && ((record.profile.serverId === server.id && record.profile.networkId === server.networkId)
        || (!record.profile.serverId && record.profile.serverUrl === server.url))) {
        return { ...record, profile: { ...record.profile, serverId: server.id, networkId: server.networkId, serverUrl: server.url, serverName: server.name } };
      }
    } catch { /* A damaged saved entry does not prevent another account from opening. */ }
  }
  return null;
}
export async function forgetAccount(profile: ConnectionProfile) {
  const id = key(profile);
  await SecureStore.deleteItemAsync(id);
  await SecureStore.setItemAsync(INDEX, JSON.stringify((await index()).filter(value => value !== id)));
}

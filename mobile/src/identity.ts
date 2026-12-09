import { Linking } from 'react-native';
import * as Crypto from 'expo-crypto';
import * as SecureStore from 'expo-secure-store';
import type { ConnectionProfile, DeviceRecord, PairingResult } from './types';

export const IDENTITY_ORIGIN = 'https://cloud-storage-site.prosto-v-odin1.workers.dev';
const KEY = 'cloud-storage-identity-refresh-v2';
let access = '', expires = 0;
let renewal: Promise<void> | null = null;
export interface IdentityServer {id: string; name: string; url: string; online: boolean; quota_bytes: number; permission: 'read'|'write'; storage_ready: boolean}
async function request(path: string, body?: unknown, authenticated = true): Promise<any> {
  if (authenticated && Date.now() >= expires - 30000) {
    if (!renewal) renewal = (async () => {
      const refresh = await SecureStore.getItemAsync(KEY);
      if (!refresh) throw Error('Войдите в Cloud Storage через браузер.');
      await save(await request('/v2/oauth/token', {grant_type:'refresh_token', refresh_token:refresh}, false));
    })().finally(() => {renewal = null;});
    await renewal;
  }
  const response = await fetch(IDENTITY_ORIGIN + path, {method:body === undefined?'GET':'POST', redirect:'error',
    headers:{'Content-Type':'application/json', ...(authenticated?{Authorization:'Bearer '+access}:{})}, body:body===undefined?undefined:JSON.stringify(body)});
  const data = await response.json();
  if (!response.ok) throw Error(typeof data.detail === 'string'?data.detail:'Служба аккаунтов недоступна');
  return data;
}
async function save(data: {access_token: string;refresh_token: string;expires_in: number}) {
  await SecureStore.setItemAsync(KEY, data.refresh_token);
  access=data.access_token;expires=Date.now()+data.expires_in*1000;
}
export async function identityLogin(): Promise<IdentityServer[]> {
  await request('/v2/config',undefined,false);
  if(await SecureStore.getItemAsync(KEY)) {
    try {return (await request('/v2/servers')).servers;} catch { /* Explicit login after expired/revoked session. */ }
  }
  const verifier=Array.from(await Crypto.getRandomBytesAsync(32),v=>v.toString(16).padStart(2,'0')).join('');
  const state=Array.from(await Crypto.getRandomBytesAsync(24),v=>v.toString(16).padStart(2,'0')).join('');
  const challenge=(await Crypto.digestStringAsync(Crypto.CryptoDigestAlgorithm.SHA256,verifier,{encoding:Crypto.CryptoEncoding.BASE64})).replace(/=/g,'').replace(/\+/g,'-').replace(/\//g,'_');
  const redirect='cloudstorage://oauth/callback';
  const code=await new Promise<string>((resolve,reject)=>{
    const timer=setTimeout(()=>{listener.remove();reject(Error('Вход не завершён. Повторите попытку.'));},180000);
    const listener=Linking.addEventListener('url',event=>{
      const url=new URL(event.url);
      if(url.protocol!=='cloudstorage:'||url.host!=='oauth'||url.pathname!=='/callback'||url.searchParams.get('state')!==state)return;
      const value=url.searchParams.get('code');if(!value||value.length>256)return;
      clearTimeout(timer);listener.remove();resolve(value);
    });
    const params=new URLSearchParams({client_id:'android',redirect_uri:redirect,state,code_challenge:challenge});
    void Linking.openURL(IDENTITY_ORIGIN+'/account/#'+params).catch(error=>{clearTimeout(timer);listener.remove();reject(error);});
  });
  await save(await request('/v2/oauth/token',{grant_type:'authorization_code',client_id:'android',redirect_uri:redirect,code,code_verifier:verifier},false));
  return (await request('/v2/servers')).servers;
}
export async function identityConnect(server: IdentityServer, legacy?: {username:string;password:string}): Promise<{profile:ConnectionProfile;result:PairingResult}> {
  const grant=await request('/v2/servers/'+encodeURIComponent(server.id)+'/ticket',{});
  if(grant.server_url!==server.url)throw Error('Адрес сервера изменился. Обновите список.');
  let token='csi_'+grant.ticket;
  if(legacy){
    const linked=await fetch(server.url+'/v1/identity/link-legacy',{method:'POST',redirect:'error',headers:{'Content-Type':'application/json'},body:JSON.stringify({ticket:token,...legacy})});
    if(!linked.ok){const error=await linked.json();throw Error(error.detail||'Не удалось связать старый аккаунт');}
    const updated=await request('/v2/servers/'+encodeURIComponent(server.id)+'/ticket',{});
    if(updated.server_url!==server.url)throw Error('Адрес сервера изменился. Обновите список.');
    token='csi_'+updated.ticket;
  }
  const response=await fetch(server.url+'/v1/auth/identity-session',{headers:{Authorization:'Bearer '+token},redirect:'error'});
  const data:{device:DeviceRecord;detail?:string}=await response.json();
  if(!response.ok)throw Error(data.detail||'Сервер ещё не поддерживает единый вход');
  const device=data.device;
  return {profile:{serverId:server.id,userId:device.user_id,serverUrl:server.url,serverName:server.name,
    username:device.username,deviceId:device.id,deviceName:'Android',deviceStatus:device.status},
    result:{device,device_token:token,message:'Вы вошли'}};
}
export async function refreshIdentityTicket(value: string, serverUrl: string, force=false): Promise<string> {
  if(!value.startsWith('csi_'))return value;
  const raw=(value.slice(4).split('.')[0]??'').replace(/-/g,'+').replace(/_/g,'/');
  const claims=JSON.parse(atob(raw.padEnd(Math.ceil(raw.length/4)*4,'=')));
  if(claims.iss!==IDENTITY_ORIGIN)throw Error('Неизвестная служба входа');
  if(!force&&Date.now()<claims.exp*1000-60000)return value;
  const grant=await request('/v2/servers/'+encodeURIComponent(claims.aud)+'/ticket',{});
  if(grant.server_url.replace(/\/$/,'')!==serverUrl.replace(/\/$/,''))throw Error('Обновите подключение к серверу');
  return 'csi_'+grant.ticket;
}
export async function identityProviderRefresh(): Promise<string> {
  return (await request('/v2/oauth/provider-session',{})).refresh_token;
}

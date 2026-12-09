import { useState } from 'react';
import { Text } from 'react-native';
import { Brand, Button, Card, Field, Notice, Screen, Title } from '../components/Ui';
import { identityConnect, identityLogin, type IdentityServer } from '../identity';
import type { ConnectionProfile, PairingResult } from '../types';

export function IdentityScreen({onConnected,onLegacy}:{onConnected:(profile:ConnectionProfile,result:PairingResult)=>Promise<void>;onLegacy:()=>void}) {
  const [rows,setRows]=useState<IdentityServer[]|null>(null);
  const [busy,setBusy]=useState(false),[error,setError]=useState('');
  const [migration,setMigration]=useState(''),[username,setUsername]=useState(''),[password,setPassword]=useState('');
  const run=async(action:()=>Promise<void>)=>{if(busy)return;setBusy(true);setError('');try{await action();}catch(e){setError(e instanceof Error?e.message:'Не удалось подключиться');}finally{setBusy(false);}};
  return <Screen><Brand/><Title subtitle="Войдите на сайте Cloud Storage. Пароль остаётся в браузере.">Один аккаунт. Ваши серверы.</Title>
    <Button title={rows?'Обновить мои серверы':'Войти в Cloud Storage'} busy={busy} onPress={()=>void run(async()=>setRows(await identityLogin()))}/>
    {rows?.length===0?<Notice>Серверов пока нет. Примите приглашение на сайте или установите свой сервер.</Notice>:null}
    {rows?.map(row=><Card key={row.id}><Text>{row.name}</Text><Text>{row.online?'● В сети':'○ Нет ответа'} · {Math.round(row.quota_bytes/1024**3)} ГиБ</Text><Button title="Открыть файлы" disabled={busy||!row.online} onPress={()=>void run(async()=>{const result=await identityConnect(row);await onConnected(result.profile,result.result);})}/>
      <Button title="У меня уже есть старый аккаунт этого сервера" secondary onPress={()=>{setMigration(row.id);setPassword('');}}/>
      {migration===row.id?<><Notice>До первого открытия файлов свяжите старый аккаунт. Его данные и файлы сохранятся. Здесь нужен прежний пароль сервера.</Notice><Field label="Старый логин" value={username} onChangeText={setUsername}/><Field label="Старый пароль сервера" value={password} onChangeText={setPassword} secureTextEntry/><Button title="Связать и открыть прежние файлы" disabled={busy||!username||!password} onPress={()=>void run(async()=>{const result=await identityConnect(row,{username,password});setPassword('');await onConnected(result.profile,result.result);})}/></>:null}
    </Card>)}
    {error?<Notice>{error}</Notice>:null}<Button title="Прежний вход на отдельный сервер" secondary onPress={onLegacy}/>
  </Screen>;
}

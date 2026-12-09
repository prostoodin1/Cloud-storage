import { useState } from 'react';
import { Platform } from 'react-native';
import * as Device from 'expo-device';
import { CloudApi } from '../api';
import { CLOUD_ORIGIN } from '../deployment';
import { parseNetworkInvitation, type DirectoryServer } from '../network';
import { Brand, Button, Card, Field, Notice, Screen, Title } from '../components/Ui';
import type { ConnectionProfile, PairingResult } from '../types';

export function LoginScreen({ onConnected, server, signupInvitation = '', onChangeServer }: {
  server?: DirectoryServer;
  signupInvitation?: string;
  onChangeServer?: () => void;
  onConnected: (profile: ConnectionProfile, result: PairingResult) => Promise<void>;
}) {
  const [registering, setRegistering] = useState(Boolean(signupInvitation));
  const [invitation, setInvitation] = useState(signupInvitation);
  const [confirmation, setConfirmation] = useState('');
  const targetUrl = server?.url ?? CLOUD_ORIGIN;
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const connect = async () => {
    if (busy) return;
    if (username.trim().length < 3 || !password) {
      setError('Введите логин и пароль своего аккаунта.'); return;
    }
    setBusy(true); setError('');
    try {
      let registrationCode = invitation.trim();
      if (registering) {
        if (password.length < 8 || password !== confirmation) throw new Error('Пароль должен содержать от 8 символов и совпадать с повтором.');
        if (registrationCode.startsWith('CSJ1.')) {
          const parsed = parseNetworkInvitation(registrationCode);
          if (parsed.serverId !== server?.id || parsed.networkId !== server?.networkId) throw new Error('Это приглашение для другого сервера. Выберите его в списке серверов.');
          registrationCode = parsed.signup;
        }
        if (!(server?.registration === 'open' && !registrationCode) && !/^CSA1\.[A-Za-z0-9_-]{43}$/.test(registrationCode)) throw new Error('Вставьте приглашение для создания аккаунта, которое выдал владелец сервера.');
      }
      const api = new CloudApi(targetUrl);
      const health = await api.health();
      const accountName = username.trim().toLocaleLowerCase();
      const deviceName = Device.deviceName ?? 'Мой телефон';
      const platform = Platform.OS === 'android' ? 'Android' : Platform.OS;
      if (registering && server?.registration === 'open' && !registrationCode) {
        const created = await api.signup(accountName, password);
        setUsername(created.username); setPassword(''); setConfirmation(''); setRegistering(false);
        setError('Аккаунт создан. Теперь введите выбранный пароль и войдите.');
        return;
      }
      const result = registering
        ? await api.registerAccount(accountName, password, registrationCode, deviceName, platform)
        : await api.loginNewDevice(accountName, password, deviceName, platform);
      if (!result.remote_session_token) {
        try {
          const session = await new CloudApi(targetUrl, result.device_token)
            .createRemoteSession(username.trim().toLocaleLowerCase(), password);
          result.remote_session_token = session.session_token;
          result.remote_session_expires_at = session.expires_at;
        } catch {
          // Keep the registered device; the existing unlock screen can retry later.
        }
      }
      await onConnected({
        serverUrl: targetUrl, serverId: server?.id, networkId: server?.networkId, userId: result.device.user_id,
        serverName: health.server_name ?? 'Домашнее облако',
        username: result.device.username, deviceId: result.device.id,
        deviceName: result.device.name, deviceStatus: result.device.status,
      }, result);
      setPassword('');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Не удалось войти. Повторите попытку.');
    } finally { setBusy(false); }
  };
  return (
    <Screen>
      <Brand />
      <Title subtitle={`Сервер: ${server?.name ?? 'Домашнее облако'}. ${registering ? 'Придумайте свой логин и пароль.' : 'Войдите в существующий аккаунт.'}`}>{registering ? 'Создать аккаунт' : 'Войти в аккаунт'}</Title>
      <Card>
        <Field label="Логин" value={username} onChangeText={setUsername}
          placeholder="Логин аккаунта" autoCorrect={false} autoCapitalize="none" />
        <Field label="Пароль" value={password} onChangeText={setPassword}
          placeholder="Пароль аккаунта" secureTextEntry textContentType="password" />
        {registering ? <>
          <Field label="Повтор пароля" value={confirmation} onChangeText={setConfirmation} secureTextEntry />
          {!signupInvitation && server?.registration !== 'open' ? <Field label="Приглашение от владельца" value={invitation} onChangeText={setInvitation}
            placeholder="CSA1.… или CSJ1.…" autoCorrect={false} autoCapitalize="none" /> : null}
        </> : null}
        {error ? <Notice tone="red">{error}</Notice> : null}
        <Button title={registering ? server?.registration === 'open' ? 'Создать аккаунт' : 'Создать аккаунт и войти' : 'Войти'} onPress={connect} busy={busy} />
        <Button title={registering ? 'У меня уже есть аккаунт — войти' : server?.registration === 'open' ? 'Создать аккаунт · 100 ГБ' : 'Нет аккаунта — создать по приглашению'} secondary
          disabled={busy} onPress={() => { setRegistering(!registering); setError(''); }} />
      </Card>
      {onChangeServer ? <Button title="Выбрать другой сервер" secondary disabled={busy} onPress={onChangeServer} /> : null}
      <Notice tone="blue">Вход сохраняется на этом телефоне. Пароль не записывается; доступ хранится в защищённом хранилище устройства.</Notice>
    </Screen>
  );
}

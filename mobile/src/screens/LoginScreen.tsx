import { useState } from 'react';
import { Platform } from 'react-native';
import * as Device from 'expo-device';
import { CloudApi } from '../api';
import { CLOUD_ORIGIN } from '../deployment';
import { Brand, Button, Card, Field, Notice, Screen, Title } from '../components/Ui';
import type { ConnectionProfile, PairingResult } from '../types';

export function LoginScreen({ onConnected }: {
  onConnected: (profile: ConnectionProfile, result: PairingResult) => Promise<void>;
}) {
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
      const api = new CloudApi(CLOUD_ORIGIN);
      const health = await api.health();
      const result = await api.loginNewDevice(
        username.trim().toLocaleLowerCase(), password,
        Device.deviceName ?? 'Мой телефон', Platform.OS === 'android' ? 'Android' : Platform.OS,
      );
      if (!result.remote_session_token) {
        try {
          const session = await new CloudApi(CLOUD_ORIGIN, result.device_token)
            .createRemoteSession(username.trim().toLocaleLowerCase(), password);
          result.remote_session_token = session.session_token;
          result.remote_session_expires_at = session.expires_at;
        } catch {
          // Keep the registered device; the existing unlock screen can retry later.
        }
      }
      await onConnected({
        serverUrl: CLOUD_ORIGIN, userId: result.device.user_id,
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
      <Title subtitle="Ваше облако уже настроено. Войдите в существующий аккаунт.">Войти в облако</Title>
      <Card>
        <Field label="Логин" value={username} onChangeText={setUsername}
          placeholder="Логин аккаунта" autoCorrect={false} autoCapitalize="none" />
        <Field label="Пароль" value={password} onChangeText={setPassword}
          placeholder="Пароль аккаунта" secureTextEntry textContentType="password" />
        {error ? <Notice tone="red">{error}</Notice> : null}
        <Button title="Войти" onPress={connect} busy={busy} />
      </Card>
      <Notice tone="blue">Вход сохраняется на этом телефоне. Пароль не записывается; доступ хранится в защищённом хранилище устройства.</Notice>
    </Screen>
  );
}

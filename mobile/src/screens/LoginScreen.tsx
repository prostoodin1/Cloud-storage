import { useEffect, useMemo, useState } from 'react';
import { Linking, Platform, Pressable, StyleSheet, Text, View } from 'react-native';
import { CameraView, useCameraPermissions, type BarcodeScanningResult } from 'expo-camera';
import * as Device from 'expo-device';
import * as DocumentPicker from 'expo-document-picker';
import { File } from 'expo-file-system';

import { CloudApi } from '../api';
import { isLocalCloudAddress, parseInvitation } from '../invitations';
import { trustCloudCertificate } from '../documents';
import { Brand, Button, Card, Field, Notice, Screen, Title } from '../components/Ui';
import { colors, radius, spacing } from '../theme';
import type { ConnectionProfile, PairingResult } from '../types';

type Mode = 'account' | 'link' | 'qr';

export function LoginScreen({
  onConnected,
  initialServerUrl = '',
}: {
  onConnected: (profile: ConnectionProfile, result: PairingResult) => Promise<void>;
  initialServerUrl?: string;
}) {
  const [mode, setMode] = useState<Mode>('account');
  const [serverUrl, setServerUrl] = useState(initialServerUrl);
  const [serverUrls, setServerUrls] = useState<string[]>([]);
  const [certificateFingerprint, setCertificateFingerprint] = useState('');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [link, setLink] = useState('');
  const [qrScanned, setQrScanned] = useState(false);
  const [cameraPermission, requestCameraPermission] = useCameraPermissions();
  const [deviceName, setDeviceName] = useState(Device.deviceName ?? 'Мой телефон');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [connectionHint, setConnectionHint] = useState('');
  const platformName = useMemo(() => (Platform.OS === 'ios' ? 'iOS' : 'Android'), []);

  useEffect(() => {
    let active = true;
    const receive = (url: string | null) => {
      if (!active || !url?.toLocaleLowerCase().startsWith('cloudstorage://pair?')) return;
      try {
        applyInvitation(url);
        setError('');
      } catch (reason) {
        setError(reason instanceof Error ? reason.message : 'Приглашение не распознано.');
      }
    };
    const listener = Linking.addEventListener('url', ({ url }) => receive(url));
    void Linking.getInitialURL().then(receive).catch(() => {});
    return () => { active = false; listener.remove(); };
  }, []);

  const importAccessFile = async () => {
    setError('');
    try {
      const result = await DocumentPicker.getDocumentAsync({
        copyToCacheDirectory: true,
        multiple: false,
        type: 'application/json',
      });
      const asset = result.assets?.[0];
      if (result.canceled || !asset) return;
      if ((asset.size ?? 0) > 64 * 1024) throw new Error('Файл доступа слишком большой.');
      const value = JSON.parse(await new File(asset.uri).text()) as {
        format?: string;
        addresses?: unknown;
        username?: unknown;
        one_time_code?: unknown;
        login_link?: unknown;
        certificate_fingerprint?: unknown;
        certificate_fingerprints?: unknown;
      };
      if (!['cloud-storage-access-v1', 'cloud-storage-access-v2'].includes(String(value.format))) {
        throw new Error('Это не файл доступа Cloud Storage.');
      }
      if (!Array.isArray(value.addresses) || !value.addresses[0]) {
        throw new Error('В файле нет адреса сервера.');
      }
      const importedAddresses = value.addresses.map(String).filter((item) => /^https?:\/\//i.test(item));
      const importedServerUrl = importedAddresses[0];
      if (!importedServerUrl) throw new Error('В файле нет рабочего адреса сервера.');
      const importedCode = String(value.one_time_code ?? '').trim();
      const importedUsername = String(value.username ?? '').trim();
      const importedPins = value.certificate_fingerprints && typeof value.certificate_fingerprints === 'object'
        ? value.certificate_fingerprints as Record<string, unknown> : {};
      const importedFingerprint = String(importedPins[importedServerUrl] ?? value.certificate_fingerprint ?? '').trim();
      if (!importedCode || !importedUsername) {
        throw new Error('В файле не хватает данных входа.');
      }
      applyInvitation(
        typeof value.login_link === 'string' && value.login_link
          ? value.login_link
          : `cloudstorage://pair?code=${encodeURIComponent(importedCode)}&server=${encodeURIComponent(importedServerUrl)}&username=${encodeURIComponent(importedUsername)}${importedFingerprint ? `&fingerprint=${encodeURIComponent(importedFingerprint)}` : ''}${importedAddresses.slice(1).map((address) => `&alt=${encodeURIComponent(address)}`).join('')}`,
      );
    } catch (reason) {
      setError(
        reason instanceof Error ? reason.message : 'Файл доступа не импортирован.',
      );
    }
  };

  const applyInvitation = (value: string) => {
    const invitation = parseInvitation(value);
    setServerUrl(invitation.serverUrl);
    setServerUrls(invitation.serverUrls);
    setCertificateFingerprint(invitation.certificateFingerprint);
    if (invitation.username) setUsername(invitation.username);
    setLink(value.trim());
    setPassword('');
    setMode('account');
    setConnectionHint('Облако найдено. Введите логин и пароль существующего аккаунта.');
    return invitation;
  };

  const scanQr = ({ data }: BarcodeScanningResult) => {
    if (qrScanned) return;
    try {
      applyInvitation(data);
      setQrScanned(true);
      setError('');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'QR-код не распознан.');
    }
  };

  const connect = async () => {
    if (!deviceName.trim()) {
      setError('Введите название телефона.');
      return;
    }
    if (mode !== 'account') {
      try {
        applyInvitation(link);
        setError('');
      } catch (reason) {
        setError(reason instanceof Error ? reason.message : 'Приглашение не распознано.');
      }
      return;
    }
    const targetServers = serverUrls[0] === serverUrl ? serverUrls : serverUrl ? [serverUrl] : [];
    if (username.trim().length < 3) {
      setError('Введите логин, созданный администратором.');
      return;
    }
    if (!password) {
      setError('Введите пароль аккаунта.');
      return;
    }
    if (!serverUrl) {
      setError('Введите адрес облака, который выдал владелец сервера.');
      return;
    }
    setBusy(true);
    setError('');
    try {
      let connected: { api: CloudApi; health: Awaited<ReturnType<CloudApi['health']>>; result: PairingResult } | null = null;
      let lastError: unknown = null;
      for (const candidate of targetServers) {
        try {
          if (candidate === serverUrl || isLocalCloudAddress(candidate)) {
            await trustCloudCertificate(candidate, certificateFingerprint);
          }
          const api = new CloudApi(candidate);
          const health = await api.health();
          const result = await api.loginNewDevice(
            username.trim().toLocaleLowerCase(),
            password,
            deviceName.trim(),
            platformName,
          );
          connected = { api, health, result };
          break;
        } catch (reason) {
          lastError = reason;
        }
      }
      if (!connected) {
        throw lastError instanceof Error
          ? lastError
          : new Error('Сервер недоступен ни по одному адресу из приглашения.');
      }
      const { api, health, result } = connected;
      await onConnected(
        {
          serverUrl: api.serverUrl,
          userId: result.device.user_id,
          serverName: health.server_name ?? 'Домашнее облако',
          username: result.device.username,
          deviceId: result.device.id,
          deviceName: result.device.name,
          deviceStatus: result.device.status,
        },
        result,
      );
      setPassword('');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Подключение не выполнено.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <Screen>
      <Brand />
      <Title subtitle="Войдите в аккаунт, который создал владелец сервера. Регистрация в приложении закрыта.">
        Войти в облако
      </Title>
      <View style={styles.switcher}>
        <ModeButton active={mode === 'account'} title="Логин и пароль" onPress={() => setMode('account')} />
        <ModeButton active={mode === 'link'} title="Код или ссылка" onPress={() => setMode('link')} />
        <ModeButton active={mode === 'qr'} title="QR-code" onPress={() => setMode('qr')} />
      </View>
      <Card>
        {mode === 'account' ? (
          <>
            <Notice tone="blue">
              {connectionHint || 'Сканируйте QR или вставьте код из Server Manager — адрес подставится автоматически.'}
            </Notice>
            <Field
              label="Адрес облака"
              value={serverUrl}
              onChangeText={(value) => {
                setServerUrl(value);
                setServerUrls([]);
                setCertificateFingerprint('');
                setConnectionHint('');
              }}
              placeholder="https://cloud.example.com"
              keyboardType="url"
              autoCorrect={false}
            />
            <Field
              label="Логин"
              value={username}
              onChangeText={setUsername}
              placeholder="ivan"
              autoCorrect={false}
            />
          </>
        ) : mode === 'link' ? (
          <Field
            label="Код или ссылка из Server Manager"
            value={link}
            onChangeText={(value) => {
              setLink(value);
              setQrScanned(false);
            }}
            placeholder="CS3.… или cloudstorage://pair?…"
            keyboardType="url"
            autoCorrect={false}
          />
        ) : cameraPermission?.granted && !qrScanned ? (
          <View style={styles.cameraBox}>
            <CameraView
              style={styles.camera}
              facing="back"
              barcodeScannerSettings={{ barcodeTypes: ['qr'] }}
              onBarcodeScanned={scanQr}
            />
            <Text style={styles.cameraHelp}>Наведите камеру на QR в Server Manager</Text>
          </View>
        ) : qrScanned ? (
          <Notice tone="green">QR распознан. Войдите в существующий аккаунт.</Notice>
        ) : (
          <Button title="Разрешить камеру и сканировать QR" onPress={() => void requestCameraPermission()} />
        )}
        {mode === 'account' ? (
          <Field
            label="Пароль"
            value={password}
            onChangeText={setPassword}
            placeholder="Пароль аккаунта"
            secureTextEntry
            textContentType="password"
          />
        ) : (
          <Notice tone="blue">Код подставит адрес облака. Затем потребуется логин и пароль аккаунта.</Notice>
        )}
        <Field
          label="Название телефона"
          value={deviceName}
          onChangeText={setDeviceName}
          placeholder="Телефон Ивана"
          autoCapitalize="sentences"
        />
        {error ? <Notice tone="red">{error}</Notice> : null}
        <Button title="Импортировать файл входа" onPress={importAccessFile} />
        {mode === 'qr' && qrScanned ? (
          <Button
            title="Сканировать другой QR"
            secondary
            onPress={() => {
              setQrScanned(false);
              setLink('');
            }}
          />
        ) : null}
        <Button
          title={mode === 'account' ? 'Войти' : 'Продолжить'}
          onPress={connect}
          busy={busy}
          disabled={mode === 'qr' && !qrScanned}
        />
      </Card>
      <Notice tone="blue">
        Пароль не сохраняется в приложении. Токен устройства хранится в Android Keystore или iOS Keychain. Для доступа через интернет используйте публичный HTTPS-адрес облака.
      </Notice>
    </Screen>
  );
}

function ModeButton({ active, title, onPress }: { active: boolean; title: string; onPress: () => void }) {
  return (
    <Pressable onPress={onPress} style={[styles.modeButton, active && styles.modeButtonActive]}>
      <Text style={[styles.modeText, active && styles.modeTextActive]}>{title}</Text>
    </Pressable>
  );
}

const styles = StyleSheet.create({
  switcher: {
    flexDirection: 'row',
    padding: 4,
    borderRadius: radius.md,
    backgroundColor: colors.surface,
    borderWidth: 1,
    borderColor: colors.border,
  },
  modeButton: { flex: 1, borderRadius: radius.sm, padding: spacing.sm, alignItems: 'center' },
  modeButtonActive: { backgroundColor: colors.red },
  modeText: { color: colors.muted, fontWeight: '700' },
  modeTextActive: { color: colors.white },
  cameraBox: {
    overflow: 'hidden',
    borderRadius: radius.md,
    borderWidth: 1,
    borderColor: colors.border,
    backgroundColor: colors.surfaceAlt,
  },
  camera: { width: '100%', height: 280 },
  cameraHelp: { color: colors.muted, textAlign: 'center', padding: spacing.sm },
});

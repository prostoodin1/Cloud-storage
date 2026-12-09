import { useEffect, useRef, useState } from 'react';
import { Text } from 'react-native';
import { Brand, Button, Card, Field, Notice, Screen, Title } from '../components/Ui';
import {
  listNetworkServers, listPublicServers, loadNetworkInvitation, saveNetworkInvitation,
  type DirectoryServer, type NetworkInvitation,
} from '../network';
import { colors } from '../theme';

export function ServersScreen({ onSelected, onBack, onIdentity }: {
  onSelected: (server: DirectoryServer, signup: string) => Promise<void>;
  onBack?: () => void;
  onIdentity?: () => void;
}) {
  const generation = useRef(0);
  const [code, setCode] = useState('');
  const [invitation, setInvitation] = useState<NetworkInvitation | null>(null);
  const [networkName, setNetworkName] = useState('');
  const [servers, setServers] = useState<DirectoryServer[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [help, setHelp] = useState(false);

  const refresh = async (value: string) => {
    const request = ++generation.current;
    setBusy(true); setError('');
    try {
      const result = await listNetworkServers(value);
      if (request !== generation.current) return;
      await saveNetworkInvitation(value);
      setInvitation(result.invitation); setNetworkName(result.name); setServers(result.servers);
    } catch (reason) {
      if (request === generation.current) setError(reason instanceof Error ? reason.message : 'Не удалось получить серверы.');
    } finally { if (request === generation.current) setBusy(false); }
  };

  useEffect(() => {
    let active = true;
    void loadNetworkInvitation().then(value => {
      if (active && value) { setCode(value); void refresh(value); }
      else if (active) { void listPublicServers().then(rows => { if (active) setServers(rows); }).catch(reason => { if (active) setError(String(reason.message)); }); }
    });
    return () => { active = false; generation.current += 1; };
  }, []);

  const choose = async (server: DirectoryServer) => {
    if (busy || !server.online) return;
    setBusy(true); setError('');
    try { await onSelected(server, invitation?.serverId === server.id ? invitation.signup : ''); }
    catch (reason) { setError(reason instanceof Error ? reason.message : 'Не удалось выбрать сервер.'); }
    finally { setBusy(false); }
  };

  return (
    <Screen>
      <Brand />
      {onIdentity ? <Button title="Вернуться к единому аккаунту" secondary onPress={onIdentity} /> : null}
      <Title subtitle="Сначала выберите сервер, затем войдите или создайте аккаунт по приглашению владельца.">
        {networkName ? `Серверы · ${networkName}` : 'Добро пожаловать'}
      </Title>
      {!invitation && servers.length ? <Card>
        <Text style={{ color: colors.text, fontSize: 20, fontWeight: '700' }}>Доступные серверы</Text>
        {servers.map(server => <Button key={server.id} title={`${server.name} · ${server.quota_gib ?? 100} ГБ → Войти / создать аккаунт`}
          disabled={busy || !server.online} onPress={() => void choose(server)} />)}
      </Card> : null}
      {!invitation ? (
        <Card>
          <Text style={{ color: colors.text, fontSize: 20, fontWeight: '700' }}>Подключиться к серверу</Text>
          <Notice tone="blue">Для закрытого сервера попросите владельца нажать «Пригласить человека» в Server Manager и вставьте полученное приглашение. Адрес и сеть Wi-Fi знать не нужно.</Notice>
          <Field label="Приглашение в сеть" value={code} onChangeText={setCode}
            placeholder="CSN1.… или CSJ1.…" editable={!busy} autoCorrect={false} autoCapitalize="none" />
          <Button title="Присоединиться к сети" onPress={() => void refresh(code)} busy={busy} />
        </Card>
      ) : (
        <>
          {invitation.signup ? <Notice tone="green">По этому приглашению можно создать свой аккаунт. Выберите приглашённый сервер, затем придумайте логин и пароль.</Notice> : null}
          {servers.map(server => (
            <Card key={server.id}>
              <Text style={{ color: colors.text, fontSize: 20, fontWeight: '700' }}>{server.name}</Text>
              <Notice tone={server.online ? 'green' : 'blue'}>{server.online ? 'Сервер сообщает: в сети' : 'Сервер сейчас не в сети. Попросите владельца включить его.'}</Notice>
              <Button title={invitation.serverId === server.id && invitation.signup ? 'Выбрать и создать аккаунт' : 'Выбрать сервер'}
                disabled={!server.online || busy} onPress={() => void choose(server)} />
            </Card>
          ))}
          {!servers.length ? <Notice tone="blue">В этой сети пока нет серверов. Владельцу нужно завершить настройку в Server Manager.</Notice> : null}
          <Button title="Обновить список серверов" onPress={() => void refresh(code)} busy={busy} secondary />
          <Button title="Присоединиться к другой сети" disabled={busy} secondary onPress={() => {
            setInvitation(null); setServers([]); setNetworkName(''); setCode(''); setError('');
          }} />
        </>
      )}
      {error ? <Notice tone="red">{error}</Notice> : null}
      <Button title="Открытые серверы Cloud Storage" secondary disabled={busy} onPress={() => {
        setInvitation(null); setNetworkName(''); setError(''); setBusy(true);
        void listPublicServers().then(setServers).catch(reason => setError(String(reason.message))).finally(() => setBusy(false));
      }} />
      <Button title={help ? 'Скрыть инструкцию владельца' : 'Я хочу создать свой сервер — с чего начать?'} secondary onPress={() => setHelp(!help)} />
      {help ? (
        <Card>
          <Notice tone="blue">1. На Windows установите Server Manager и откройте «Настроить сервер по шагам».</Notice>
          <Notice tone="blue">2. Создайте свой аккаунт, проверьте хранилище и интернет-доступ, затем создайте закрытую сеть.</Notice>
          <Notice tone="blue">3. Нажмите «Пригласить человека». На телефоне вставьте приглашение в поле выше. Телефон работает только как клиент.</Notice>
        </Card>
      ) : null}
      {onBack ? <Button title="Вернуться в свой аккаунт" disabled={busy} secondary onPress={onBack} /> : null}
    </Screen>
  );
}

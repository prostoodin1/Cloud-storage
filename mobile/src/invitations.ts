export type Invitation = {
  code: string;
  serverUrl: string;
  serverUrls: string[];
  username: string;
};

export function parseInvitation(value: string): Invitation {
  const candidate = value.trim();
  if (!candidate.toLocaleLowerCase().startsWith('cloudstorage://pair?')) {
    throw new Error('Нужна ссылка cloudstorage://pair из Server Manager.');
  }
  const parsed = new URL(candidate);
  const code = (parsed.searchParams.get('code') ?? '').trim().toLocaleUpperCase();
  const serverUrl = (parsed.searchParams.get('server') ?? '').trim().replace(/\/$/, '');
  const alternateUrls = parsed.searchParams.getAll('alt')
    .map(item => item.trim().replace(/\/$/, '')).filter(item => /^https?:\/\//i.test(item));
  const username = (parsed.searchParams.get('username') ?? '').trim();
  if (code.replace(/[-\s]/g, '').length !== 8 || !/^https?:\/\//i.test(serverUrl)) {
    throw new Error('Ссылка подключения повреждена или не содержит адрес сервера.');
  }
  return { code, serverUrl, serverUrls: [...new Set([serverUrl, ...alternateUrls])], username };
}

import { NativeModules, Platform } from 'react-native';
import type { ConnectionProfile } from './types';
import { identityProviderRefresh } from './identity';

export type DocumentsStatus = { pending: number; interrupted: number; error: string };

export async function trustCloudCertificate(address: string, fingerprint: string): Promise<void> {
  if (!fingerprint) return;
  if (Platform.OS !== 'android' || !NativeModules.CloudDocuments?.setCertificatePin) {
    throw new Error('Подключение с собственным сертификатом недоступно в этой сборке.');
  }
  await NativeModules.CloudDocuments.setCertificatePin(address, fingerprint);
}

export async function hasCloudCertificatePin(address: string): Promise<boolean> {
  if (Platform.OS !== 'android' || !NativeModules.CloudDocuments?.certificatePin) return false;
  return Boolean(await NativeModules.CloudDocuments.certificatePin(address));
}

export async function openDocuments(): Promise<void> {
  if (Platform.OS !== 'android' || !NativeModules.CloudDocuments?.openDrive) {
    throw new Error('Облако в проводнике недоступно в этой сборке.');
  }
  await NativeModules.CloudDocuments.openDrive();
}

export async function documentsStatus(recover = false): Promise<DocumentsStatus> {
  if (Platform.OS !== 'android' || !NativeModules.CloudDocuments?.writeStatus) {
    return { pending: 0, interrupted: 0, error: '' };
  }
  return JSON.parse(await NativeModules.CloudDocuments.writeStatus(recover)) as DocumentsStatus;
}

export async function connectDocuments(
  connection: ConnectionProfile | null, token: string, remoteSession: string,
): Promise<void> {
  if (Platform.OS !== 'android' || !NativeModules.CloudDocuments) return;
  const identityRefresh = connection && token.startsWith('csi_') ? await identityProviderRefresh() : '';
  await NativeModules.CloudDocuments.setSession(JSON.stringify(
    connection && token ? {
      serverUrl: connection.serverUrl, serverName: connection.serverName, userId: connection.userId ?? '', token, remoteSession, identityRefresh,
    } : {},
  ));
}

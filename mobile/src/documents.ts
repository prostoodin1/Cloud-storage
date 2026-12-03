import { NativeModules, Platform } from 'react-native';
import type { ConnectionProfile } from './types';

export type DocumentsStatus = { pending: number; interrupted: number; error: string };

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
  await NativeModules.CloudDocuments.setSession(JSON.stringify(
    connection && token ? {
      serverUrl: connection.serverUrl, serverName: connection.serverName, userId: connection.userId ?? '', token, remoteSession,
    } : {},
  ));
}

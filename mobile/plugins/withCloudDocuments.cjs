const {withAndroidManifest, withDangerousMod, withMainApplication} = require('expo/config-plugins');
const fs = require('node:fs/promises');
const path = require('node:path');

module.exports = config => {
  config = withAndroidManifest(config, config => {
    const app = config.modResults.manifest.application[0];
    const manifest = config.modResults.manifest;
    manifest['uses-permission'] = manifest['uses-permission'] || [];
    if (!manifest['uses-permission'].some(p => p.$['android:name'] === 'android.permission.RECEIVE_BOOT_COMPLETED')) {
      manifest['uses-permission'].push({$: {'android:name': 'android.permission.RECEIVE_BOOT_COMPLETED'}});
    }
    app.service = (app.service || []).filter(s => s.$['android:name'] !== 'com.cloudstorage.mobile.documents.CloudUploadJob');
    app.service.push({$: {
      'android:name': 'com.cloudstorage.mobile.documents.CloudUploadJob',
      'android:permission': 'android.permission.BIND_JOB_SERVICE', 'android:exported': 'true',
    }});
    app.provider = (app.provider || []).filter(p => ![
      '.documents.CloudDocumentsProvider', 'com.cloudstorage.mobile.documents.CloudDocumentsProvider',
    ].includes(p.$['android:name']));
    app.provider.push({
      $: {
        'android:name': 'com.cloudstorage.mobile.documents.CloudDocumentsProvider',
        'android:authorities': config.android.package + '.documents',
        'android:exported': 'true',
        'android:grantUriPermissions': 'true',
        'android:permission': 'android.permission.MANAGE_DOCUMENTS',
      },
      'intent-filter': [{action: [{$: {'android:name': 'android.content.action.DOCUMENTS_PROVIDER'}}]}],
    });
    return config;
  });
  config = withMainApplication(config, config => {
    const marker = 'PackageList(this).packages.apply {';
    const registration = 'add(com.cloudstorage.mobile.documents.CloudDocumentsPackage())';
    if (!config.modResults.contents.includes(registration)) {
      if (!config.modResults.contents.includes(marker)) {
        throw new Error('Cannot register CloudDocuments package in MainApplication');
      }
      config.modResults.contents = config.modResults.contents.replace(marker, marker + '\n          ' + registration);
    }
    const tlsRegistration = 'com.cloudstorage.mobile.documents.CloudTls.install(this)';
    if (!config.modResults.contents.includes(tlsRegistration)) {
      const initialization = 'loadReactNative(this)';
      if (!config.modResults.contents.includes(initialization)) throw new Error('Cannot initialize cloud TLS transport');
      config.modResults.contents = config.modResults.contents.replace(initialization, tlsRegistration + '\n    ' + initialization);
    }
    return config;
  });
  return withDangerousMod(config, ['android', async config => {
    const target = path.join(config.modRequest.platformProjectRoot, 'app/src/main/java/com/cloudstorage/mobile/documents');
    await fs.mkdir(target, {recursive: true});
    for (const name of await fs.readdir(path.join(__dirname, '../native-documents'))) {
      if (!name.endsWith('.java')) continue;
      await fs.copyFile(path.join(__dirname, '../native-documents', name), path.join(target, name));
    }
    const notices = path.join(config.modRequest.platformProjectRoot, 'app/src/main/assets');
    await fs.mkdir(notices, {recursive: true});
    await fs.copyFile(path.join(__dirname, '../native-documents/THIRD-PARTY-NOTICES.txt'), path.join(notices, 'THIRD-PARTY-NOTICES.txt'));
    return config;
  }]);
};

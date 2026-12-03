package com.cloudstorage.mobile.documents;

import android.content.Context;
import android.net.Uri;
import android.provider.DocumentsContract;
import com.facebook.react.ReactPackage;
import com.facebook.react.bridge.*;
import com.facebook.react.uimanager.ViewManager;
import java.util.Collections;
import java.util.List;

public class CloudDocumentsPackage implements ReactPackage {
    public List<NativeModule> createNativeModules(ReactApplicationContext context) {
        return Collections.singletonList(new SessionModule(context));
    }
    public List<ViewManager> createViewManagers(ReactApplicationContext context) {
        return Collections.emptyList();
    }
    static class SessionModule extends ReactContextBaseJavaModule {
        SessionModule(ReactApplicationContext context) { super(context); }
        public String getName() { return "CloudDocuments"; }
        @ReactMethod
        public void setCertificatePin(String address, String fingerprint, Promise promise) {
            new Thread(() -> {
                try { CloudTls.verifyAndSetPin(getReactApplicationContext(), address, fingerprint); promise.resolve(null); }
                catch (Exception error) { promise.reject("CLOUD_CERTIFICATE", "Сервер недоступен или сертификат не совпадает. Проверьте адрес и актуальность кода.", error); }
            }, "cloud-certificate-check").start();
        }
        @ReactMethod
        public void certificatePin(String address, Promise promise) {
            try { promise.resolve(CloudTls.pin(getReactApplicationContext(), address)); }
            catch (Exception error) { promise.reject("CLOUD_CERTIFICATE", "Не удалось проверить сертификат облака", error); }
        }
        @ReactMethod
        public void setSession(String json, Promise promise) {
            try {
                CloudSession.save(getReactApplicationContext(), json);
                getReactApplicationContext().getContentResolver().notifyChange(
                    DocumentsContract.buildRootsUri(getReactApplicationContext().getPackageName() + ".documents"), null);
                if (!CloudWriteQueue.isFlushing()
                    && CloudWriteQueue.status(getReactApplicationContext(), false).optInt("pending") > 0)
                    CloudWriteQueue.schedule(getReactApplicationContext());
                promise.resolve(null);
            } catch (Exception error) { promise.reject("DOCUMENT_SESSION", "Не удалось подключить облако к проводнику", error); }
        }
        @ReactMethod
        public void writeStatus(boolean recover, Promise promise) {
            try { promise.resolve(CloudWriteQueue.status(getReactApplicationContext(), recover).toString()); }
            catch (Exception error) { promise.reject("DOCUMENT_WRITES", "Не удалось проверить сохранённые файлы", error); }
        }
        @ReactMethod
        public void openDrive(Promise promise) {
            try {
                Context context = getReactApplicationContext();
                Uri root = DocumentsContract.buildRootUri(context.getPackageName() + ".documents", "cloud");
                android.content.Intent intent = new android.content.Intent(android.content.Intent.ACTION_VIEW)
                    .setDataAndType(root, "vnd.android.document/root").addFlags(android.content.Intent.FLAG_ACTIVITY_NEW_TASK);
                try { context.startActivity(intent); }
                catch (android.content.ActivityNotFoundException missing) {
                    intent.setAction("android.provider.action.BROWSE");
                    context.startActivity(intent);
                }
                promise.resolve(null);
            } catch (Exception error) {
                promise.reject("DOCUMENT_BROWSER", "Системный проводник не поддерживает открытие облака на этом телефоне", error);
            }
        }
    }
}

package com.cloudstorage.consumerqa;

import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.os.ParcelFileDescriptor;
import android.provider.DocumentsContract;
import android.widget.TextView;

/** Separate UID/process, no INTERNET permission, no cloud token. The user must
 * select a QA cloud directory through Android's own Storage Access Framework. */
public class WriterActivity extends Activity {
    private TextView status;
    public void onCreate(Bundle state) {
        super.onCreate(state);
        status = new TextView(this);
        status.setTextSize(20);
        status.setPadding(24, 60, 24, 24);
        status.setText("Выберите «Мои файлы» в тестовом облаке");
        setContentView(status);
        if (state == null) startActivityForResult(new Intent(Intent.ACTION_OPEN_DOCUMENT_TREE)
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_GRANT_WRITE_URI_PERMISSION
                | Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION), 1);
    }
    protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        if (request != 1 || result != RESULT_OK || data == null || data.getData() == null) {
            status.setText("Выбор отменён"); return;
        }
        Uri tree = data.getData();
        if (!"com.cloudstorage.mobile.documents".equals(tree.getAuthority())
            || !DocumentsContract.getTreeDocumentId(tree).endsWith(":")) {
            status.setText("Выберите «Мои файлы» в тестовом облаке, а не память устройства"); return;
        }
        int flags = data.getFlags() & (Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_GRANT_WRITE_URI_PERMISSION);
        getContentResolver().takePersistableUriPermission(tree, flags);
        status.setText("Записывается тестовый файл…");
        new Thread(() -> {
            try {
                Uri parent = DocumentsContract.buildDocumentUriUsingTree(tree, DocumentsContract.getTreeDocumentId(tree));
                String folder = "saf-cross-app-" + System.currentTimeMillis();
                Uri directory = DocumentsContract.createDocument(getContentResolver(), parent,
                    DocumentsContract.Document.MIME_TYPE_DIR, folder);
                Uri file = DocumentsContract.createDocument(getContentResolver(), directory, "application/octet-stream", "external-seek.bin");
                byte[] bytes = new byte[512 * 1024 + 31];
                for (int i = 0; i < bytes.length; i++) bytes[i] = (byte) (i * 17 + 19);
                try (ParcelFileDescriptor.AutoCloseOutputStream output = new ParcelFileDescriptor.AutoCloseOutputStream(
                        getContentResolver().openFileDescriptor(file, "rw"))) {
                    output.write(bytes);
                    output.getChannel().position(17);
                    output.write(new byte[]{1, 3, 5, 7});
                    output.getFD().sync();
                }
                android.util.Log.i("CloudConsumerQA", "CLOSED " + folder + "/external-seek.bin");
                runOnUiThread(() -> status.setText("Запись закрыта: " + folder + "/external-seek.bin"));
            } catch (Exception error) {
                android.util.Log.e("CloudConsumerQA", "Write failed", error);
                runOnUiThread(() -> status.setText("FAIL: " + error));
            } finally { getContentResolver().releasePersistableUriPermission(tree, flags); }
        }, "external-cloud-writer-qa").start();
    }
}

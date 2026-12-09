package com.cloudstorage.consumerqa;

import android.app.Instrumentation;
import android.content.Intent;
import android.graphics.Rect;
import android.os.Bundle;
import android.os.SystemClock;
import android.view.InputDevice;
import android.view.MotionEvent;
import android.view.accessibility.AccessibilityNodeInfo;

/** Real finger events: API 24 adb input uses TOOL_TYPE_UNKNOWN, which its
 * DocumentsUI deliberately ignores for directory cards. No provider bypass. */
public class ConsumerWriteTest extends Instrumentation {
    public void onCreate(Bundle args) { super.onCreate(args); start(); }
    private AccessibilityNodeInfo find(AccessibilityNodeInfo node, String text) {
        if (node == null) return null;
        if (text.contentEquals(node.getText() == null ? "" : node.getText())) return node;
        for (int i = 0; i < node.getChildCount(); i++) {
            AccessibilityNodeInfo result = find(node.getChild(i), text);
            if (result != null) return result;
        }
        return null;
    }
    private void tap(String text) throws Exception {
        AccessibilityNodeInfo target = null;
        for (int i = 0; i < 30 && target == null; i++) {
            target = find(getUiAutomation().getRootInActiveWindow(), text);
            if (target == null) Thread.sleep(200);
        }
        if (target == null) throw new AssertionError("Picker item absent: " + text);
        Rect bounds = new Rect(); target.getBoundsInScreen(bounds);
        if (bounds.isEmpty()) throw new AssertionError("Picker item invisible");
        MotionEvent.PointerProperties properties = new MotionEvent.PointerProperties();
        properties.id = 0; properties.toolType = MotionEvent.TOOL_TYPE_FINGER;
        MotionEvent.PointerCoords coordinates = new MotionEvent.PointerCoords();
        coordinates.x = bounds.centerX(); coordinates.y = bounds.centerY();
        coordinates.pressure = 1; coordinates.size = 1;
        long start = SystemClock.uptimeMillis();
        for (int action : new int[]{MotionEvent.ACTION_DOWN, MotionEvent.ACTION_UP}) {
            MotionEvent event = MotionEvent.obtain(start, SystemClock.uptimeMillis(), action, 1,
                new MotionEvent.PointerProperties[]{properties}, new MotionEvent.PointerCoords[]{coordinates},
                0, 0, 1, 1, 0, 0, InputDevice.SOURCE_TOUCHSCREEN, 0);
            try { if (!getUiAutomation().injectInputEvent(event, true)) throw new AssertionError("Tap rejected"); }
            finally { event.recycle(); }
            Thread.sleep(80);
        }
        Thread.sleep(400);
    }
    public void onStart() {
        Bundle result = new Bundle();
        try {
            getTargetContext().startActivity(new Intent(getTargetContext(), WriterActivity.class)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TASK));
            tap("Мои файлы");
            tap("SELECT");
            for (int i = 0; i < 150; i++) {
                AccessibilityNodeInfo root = getUiAutomation().getRootInActiveWindow();
                String text = collect(root);
                if (text.contains("FAIL:") || text.contains("а не память устройства")) throw new AssertionError(text);
                if (text.contains("Запись закрыта:")) {
                    result.putString("stream", "PASS: separate UID SAF writer closed seekable file\n" + text + "\n");
                    finish(0, result); return;
                }
                Thread.sleep(200);
            }
            throw new AssertionError("Writer did not finish");
        } catch (Throwable error) { result.putString("stream", "FAIL: " + error + "\n"); finish(1, result); }
    }
    private String collect(AccessibilityNodeInfo node) {
        if (node == null) return "";
        String text = node.getText() == null ? "" : node.getText().toString();
        for (int i = 0; i < node.getChildCount(); i++) text += "\n" + collect(node.getChild(i));
        return text;
    }
}

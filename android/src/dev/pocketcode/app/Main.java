package dev.pocketcode.app;
import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.webkit.*;

public class Main extends Activity {
    private WebView web;
    private ValueCallback<Uri[]> pick;
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        web = new WebView(this);
        web.getSettings().setJavaScriptEnabled(true);
        web.getSettings().setDomStorageEnabled(true);
        web.getSettings().setAllowUniversalAccessFromFileURLs(true);
        web.setWebViewClient(new WebViewClient() {
            public boolean shouldOverrideUrlLoading(WebView v, String url) {
                if (url.startsWith("https://")) startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url)));
                if (url.equals("app:mic")) try {
                    startActivityForResult(new Intent("android.speech.action.RECOGNIZE_SPEECH").putExtra("android.speech.extra.LANGUAGE_MODEL", "free_form"), 2);
                } catch (android.content.ActivityNotFoundException e) {
                    android.widget.Toast.makeText(Main.this, "No voice input app found", 0).show();
                }
                return true;
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            public boolean onShowFileChooser(WebView v, ValueCallback<Uri[]> cb, FileChooserParams p) {
                if (pick != null) pick.onReceiveValue(null);
                pick = cb;
                Intent i = new Intent(Intent.ACTION_GET_CONTENT).addCategory(Intent.CATEGORY_OPENABLE)
                        .setType("*/*").putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
                startActivityForResult(i, 1);
                return true;
            }
        });
        setContentView(web);
        getWindow().getDecorView().setFitsSystemWindows(true);
        boolean night = true;
        int bg = 0xff070707;
        getWindow().setStatusBarColor(bg);
        getWindow().setNavigationBarColor(bg);
        getWindow().getDecorView().setBackgroundColor(bg);
        web.setBackgroundColor(bg);
        if (!night) getWindow().getDecorView().setSystemUiVisibility(0x2010);
        web.loadUrl("file:///android_asset/index.html");
    }
    public void onBackPressed() {
        web.evaluateJavascript("back()", new ValueCallback<String>() {
            public void onReceiveValue(String handled) { if (!"true".equals(handled)) finish(); }
        });
    }
    protected void onActivityResult(int req, int res, Intent data) {
        if (req == 2) {
            java.util.ArrayList<String> said = data == null ? null : data.getStringArrayListExtra("android.speech.extra.RESULTS");
            if (said != null && !said.isEmpty()) web.evaluateJavascript("type(" + org.json.JSONObject.quote(said.get(0)) + ")", null);
            return;
        }
        if (pick == null) return;
        Uri[] out = null;
        if (res == RESULT_OK && data != null) {
            if (data.getClipData() != null) {
                out = new Uri[data.getClipData().getItemCount()];
                for (int i = 0; i < out.length; i++) out[i] = data.getClipData().getItemAt(i).getUri();
            } else if (data.getData() != null) out = new Uri[]{data.getData()};
        }
        pick.onReceiveValue(out);
        pick = null;
    }
}

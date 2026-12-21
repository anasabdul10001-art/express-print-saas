package de.nettodesk.app;

import android.net.Uri;

/**
 * Trusted Web Activity entry point: opens the live NettoDesk PWA
 * full-screen (no browser bar) once Digital Asset Links verification
 * (/.well-known/assetlinks.json on the site) succeeds.
 * Colors/splash are configured via meta-data in AndroidManifest.xml.
 */
public class LauncherActivity extends com.google.androidbrowserhelper.trusted.LauncherActivity {

    @Override
    protected Uri getLaunchingUrl() {
        return Uri.parse(getString(R.string.launch_url));
    }
}

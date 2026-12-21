# NettoDesk Android App (Google Play)

Native Android app (`de.nettodesk.app`, version 1.0.0) built as a
Trusted Web Activity (TWA) on top of the live NettoDesk PWA at
https://express-print-saas.onrender.com. It opens full-screen without a
browser bar once Digital Asset Links verification succeeds, and the
existing web-push notifications keep working inside the app
(notification delegation via `DelegationService`).

## Signing — read this first

- The **upload key** lives OUTSIDE this repo, on the owner's machine at
  `~/workspace/user/nettodesk-android/upload-keystore.jks` with its
  password in `keystore-password.txt` next to it (both mode 600).
  Never commit the keystore or password. Losing the upload key means
  asking Google to reset it; back it up somewhere safe.
- `frontend/.well-known/assetlinks.json` contains the SHA-256
  fingerprint of the upload certificate so Android can verify the
  domain. **After the first upload to Play**, Google re-signs the app
  with the Play App Signing key. Its fingerprint (Play Console →
  Testen und veröffentlichen → App-Integrität → App-Signatur) must be
  ADDED to `sha256_cert_fingerprints` in assetlinks.json and deployed,
  otherwise the Play-installed app will show a browser bar.

## Build

Local (JDK 17 + Android SDK 35):

```bash
cd android-app
export NETTODESK_KEYSTORE=~/workspace/user/nettodesk-android/upload-keystore.jks
export NETTODESK_KEYSTORE_PASSWORD=...   # from keystore-password.txt
export NETTODESK_KEY_PASSWORD=...
gradle assembleRelease bundleRelease
```

Outputs: `app/build/outputs/apk/release/app-release.apk` (test install)
and `app/build/outputs/bundle/release/app-release.aab` (Play upload).
A CI workflow text is prepared in `ci-workflow.yml` in this folder;
copy it to `.github/workflows/build-android.yml` to build in GitHub
Actions (needs the keystore + passwords as repository secrets
`ANDROID_KEYSTORE_BASE64`, `ANDROID_KEYSTORE_PASSWORD`,
`ANDROID_KEY_PASSWORD`).

## Play Store checklist (owner must do personally)

1. Create a Google Play developer account (one-time 25 USD) and verify
   identity: https://play.google.com/console/signup
2. Create the app "NettoDesk" (package `de.nettodesk.app` is fixed by
   the first upload — it can never change afterwards).
3. Upload `NettoDesk-1.0.0.aab`, enroll in Play App Signing.
4. Add Google's app-signing fingerprint to assetlinks.json (see above)
   and deploy the site.
5. Store listing: texts, icon and feature graphic are prepared in
   `~/workspace/your_files/nettodesk-play-store/`. Still needed:
   at least 2 phone screenshots from the installed app
   (dashboard, orders, messages — with demo data, no customer data).
6. Privacy policy URL: https://express-print-saas.onrender.com/privacy.html
7. Data Safety form: draft answers in the store-materials folder;
   review them against reality before submitting.
8. Content rating questionnaire, target audience (business, 18+),
   category "Business", contact email, then submit for review.
   Note: new personal developer accounts must run a closed test with
   at least 12 testers for 14 days before production release.

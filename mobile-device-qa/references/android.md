# Android physical-device QA

## Build and identify the candidate

- Confirm the authorized device, Android user or work profile, app variant, test environment, and acceptance steps. Use `adb devices -l` to identify the target and `adb -s "$QA_SERIAL"` for every device command. Device authorization is separate from app login. If ADB shows `unauthorized`, or the device requires a PIN, let the device owner handle that prompt. Keep serials private.
- Use the repository's Gradle wrapper and documented tasks for the required flavor and build type. Verify the test endpoint through the chosen build configuration or the app's environment indicator. A `debug` or `release` label alone tells you nothing about the endpoint. Record the source revision, whether the build includes local edits, the variant, and the package ID, version name, and version code. Resolve the produced APK from the current build output rather than selecting by filename or version alone.
- Run the test cases that match the change. A host-side Gradle test supplies regression evidence. A connected test can install app and runner packages, so check its setup and data handling before running it on the assigned device. A harness that replaces the candidate with another build supplies evidence for that other build.

Set `QA_BUILD_TASK`, `QA_UNIT_TEST_TASK`, and `QA_TEST_FILTER` from the project, and set `QA_APK` to the actual output path before inspecting it with Android SDK tools.

```sh
./gradlew "$QA_UNIT_TEST_TASK" --tests "$QA_TEST_FILTER"
./gradlew "$QA_BUILD_TASK"
apkanalyzer apk summary "$QA_APK"
apksigner verify --verbose --print-certs "$QA_APK"
shasum -a 256 "$QA_APK"
```

Use the approved test signer and confirm its certificate against the expected fingerprint or approved signing lineage. Keep signing keys and passwords in the project's approved signing mechanism. The SHA-256 digest identifies the APK bytes. The signer fingerprint identifies the signing certificate. Retain only signing details permitted for the report. `sha256sum` is another way to hash the file on Linux.

## Install and verify the running app

- If installation is authorized, verify the target package, signer compatibility, Android user, and version first. Use a dedicated test device or a test package ID if replacing the package would affect a personal or shared profile. APK versions are shared across profiles where the same package is installed, even if app data is separate. [Android work profiles](https://developer.android.com/work/guide)
- Use a normal in-place update (`adb install -r`) for a compatible single APK. It preserves app data during installation, but the app may migrate that data or expire the session on launch. Treat signature mismatch, a version downgrade requirement, or a different package ID as a decision point. Preserve the existing installation and report the discrepancy. Uninstalling or clearing app data requires separate authorization.
- Set `QA_ANDROID_USER` to the confirmed Android user ID and `QA_PACKAGE` to the verified candidate application ID. Read the paths reported by `pm path` after installation. For a single APK, set `QA_INSTALLED_BASE` to the returned `base.apk` path without the `package:` prefix, and compare the installed file with the candidate. Use `QA_PRIVATE_DIR` for an existing restricted local directory. If the device blocks reading the APK, record the available package/version evidence and mark the byte comparison unverified. When the build uses split APKs, follow the supported install flow and compare each installed split to its matching candidate split. A base APK check alone covers only the base.

```sh
adb -s "$QA_SERIAL" install --user "$QA_ANDROID_USER" -r "$QA_APK" &&
  adb -s "$QA_SERIAL" shell pm path --user "$QA_ANDROID_USER" "$QA_PACKAGE"
# Continue after confirming the installed base path from the preceding output.
adb -s "$QA_SERIAL" pull "$QA_INSTALLED_BASE" "$QA_PRIVATE_DIR/installed-base.apk" &&
  cmp "$QA_APK" "$QA_PRIVATE_DIR/installed-base.apk"
```

Launch the app from its normal entry point in the intended profile. Check that the foreground app belongs to the verified package, especially if two variants have the same launcher label. An install success message records installation only. The UI must reach the requested business screen before functional acceptance can begin.

## Session, business data, and UI evidence

- Reuse an authorized test session when available. If it is signed out and login is in scope, enter through the normal app login flow with an approved test account. Use the approved secret-entry mechanism or let the owner complete the credential or MFA prompt. Keep secrets out of shell arguments, automation source, clipboard history, UI dumps, screenshots, and reports. Never copy another session, read credential storage, or alter authentication state to bypass login. If login is blocked, record the blocker and execute independent checks.
- Use synthetic entries specific to the case, with an isolated test account or explicitly authorized test dataset. Perform any approved creation, verification, and cleanup through the app or the designated environment's business API. Keep the IDs of records you create for authorized cleanup. If the business interface cannot create, verify, or clean up the fixture, record the unverified step or remaining test data. Keep production data, personal content, and direct infrastructure access out of the run.
- Start at the visible user entry point, and check the state before and after each action. Use stable UI selectors such as resource IDs, accessibility descriptions, or localized labels. If the hierarchy omits a control or its rendering matters, inspect a screenshot and derive tap coordinates for the current resolution and orientation. Wait for the target condition within the acceptance window. Capture immediate and settled states if the issue involves a transition. Use local OCR only as a supplement, and inspect the image to confirm clipping, line breaks, and visibility.

```sh
adb -s "$QA_SERIAL" exec-out screencap -p > "$QA_PRIVATE_DIR/acceptance-state.png"
```

Check images and UI dumps before sharing. Crop or redact accounts, personal content, notifications, identifiers, and any other data outside the acceptance scope. Avoid capturing login inputs or protected screens. If Android blocks a capture, record that limitation and use permitted assertions.

For each case, record device model and Android version, app build, test environment, locale, session status, steps actually exercised, observed outcome, and safe evidence references. Distinguish a loading placeholder, a legitimate empty result, and an error. An empty category can demonstrate that its empty state renders after navigation. A populated fixture is needed to demonstrate that items load and render. Keep device evidence separate from emulator and host-side test results.

## Restore temporary changes

Capture the original values before any authorized app language, font size, rotation, or network setting change. Set only the values the case needs. Restore any altered values on success, failure, or interruption, then verify the original state. Leave the existing session and records in place unless changing them was part of the approved case. Report any restoration or cleanup that could not be verified.

## Android tool documentation

[Gradle command-line builds](https://developer.android.com/build/building-cmdline) · [ADB](https://developer.android.com/tools/adb) · [APK Analyzer](https://developer.android.com/tools/apkanalyzer) · [APK signing and signature verification](https://developer.android.com/tools/apksigner) · [UI Automator](https://developer.android.com/training/testing/other-components/ui-automator)

#!/usr/bin/env python3
"""Unit tests for mobile-device-qa helper scripts (android, ios, ohos, preflight_pkg)."""

from __future__ import annotations

import json
import plistlib
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import android_qa_helper
import ios_qa_helper
import ohos_qa_helper
import qa_preflight_pkg


class AndroidHelperTests(unittest.TestCase):
    def test_parse_ui_nodes_and_filter_suffix_id(self) -> None:
        xml = (
            'UI hierchary dumped to: /sdcard/qa_window_dump.xml\n'
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<hierarchy rotation="0">'
            '<node index="0" text="18712345678" resource-id="com.xteink.xtplushpaper.debug:id/etPhoneNumber" '
            'class="android.widget.EditText" package="com.xteink.xtplushpaper.debug" content-desc="" '
            'clickable="true" enabled="true" focused="true" password="false" bounds="[100,700][900,820]" />'
            '<node index="1" text="••••••••" resource-id="com.xteink.xtplushpaper.debug:id/etPassword" '
            'class="android.widget.EditText" package="com.xteink.xtplushpaper.debug" content-desc="密码" '
            'clickable="true" enabled="true" focused="false" password="true" bounds="[100,900][900,1020]" />'
            '</hierarchy>'
        )
        nodes = android_qa_helper.parse_ui_nodes(xml)
        self.assertEqual(len(nodes), 2)
        pwd_matches = android_qa_helper.filter_nodes(nodes, res_id="etPassword")
        self.assertEqual(len(pwd_matches), 1)
        self.assertEqual(pwd_matches[0]["center"], [500, 960])
        self.assertTrue(pwd_matches[0]["password"])
        summary = android_qa_helper._safe_node_summary(pwd_matches[0])
        self.assertEqual(summary["text"], "<REDACTED>")
        self.assertEqual(summary["text_len"], 8)

    def test_remote_input_shell_quoting_preserves_special_chars_and_percent_s(self) -> None:
        # Special chars that previously broke naked `adb shell input text`
        secret = "Aa!@#$%^&*()_+-=;%s end"
        cmd = android_qa_helper.build_remote_input_shell_cmd(secret)
        # Must split space into keyevent 62 and split literal `%s` so Android won't turn it into space
        self.assertIn("input keyevent 62", cmd)
        self.assertNotIn("%s", cmd)
        # Verify shlex-quoted parts safely survive POSIX /bin/sh roundtrip
        parts = [p.strip() for p in cmd.split(" && ")]
        reconstructed = []
        for p in parts:
            if p == "input keyevent 62":
                reconstructed.append(" ")
            else:
                self.assertTrue(p.startswith("input text "))
                arg = p[len("input text "):]
                out = subprocess.check_output(["/bin/sh", "-c", f"printf '%s' {arg}"], text=True)
                reconstructed.append(out)
        self.assertEqual("".join(reconstructed), secret)

    def test_classify_input_mismatch_detects_gboard_fullwidth_hijack(self) -> None:
        detail, hint = android_qa_helper.classify_input_mismatch(
            "http://192.168.10.151:18921/slow/book1.html",
            "htthttp：／／.19216.810.151：18921／slow／book.1",
        )
        self.assertIn("ime_fullwidth_hijack", detail)
        self.assertIsNotNone(hint)
        self.assertIn("ADBKeyBoard", hint or "")

        detail2, hint2 = android_qa_helper.classify_input_mismatch("abc", "ab")
        self.assertEqual(detail2, "text_mismatch(expected_len=3, observed_len=2)")
        self.assertIsNone(hint2)


class OhosHelperTests(unittest.TestCase):
    def test_flatten_and_filter_layout_json(self) -> None:
        tree = {
            "attributes": {"bounds": "[0,0][1084,2412]", "type": "root"},
            "children": [
                {
                    "attributes": {
                        "id": "btn_login",
                        "text": "登录",
                        "description": "登录按钮",
                        "type": "Button",
                        "clickable": "true",
                        "bounds": "[100,1200][984,1320]",
                    },
                    "children": [],
                }
            ],
        }
        nodes = ohos_qa_helper.flatten_layout(tree)
        self.assertEqual(len(nodes), 2)
        m = ohos_qa_helper.filter_nodes(nodes, text="登录")
        self.assertEqual(len(m), 1)
        self.assertEqual(m[0]["center"], [542, 1260])

    def test_parse_window_dump_ignores_all_focus_window_header(self) -> None:
        sample = (
            "WindowName                 DisplayId Pid   WinId Type\n"
            "SCBScenePanel              0         1234  45    1\n"
            "Focus window: 45\n"
            "All Focus window:\n"
            "  displayId: 0, focusWindow: 45\n"
        )
        focus, wid, wins = ohos_qa_helper.parse_window_dump(sample)
        self.assertEqual(focus, "Focus window: 45")
        self.assertEqual(wid, "45")
        self.assertEqual(len(wins), 1)

        sample_section_only = (
            "All Focus window:\n"
            "  displayId: 0, focusWindow: 78\n"
        )
        focus2, wid2, _ = ohos_qa_helper.parse_window_dump(sample_section_only)
        self.assertEqual(wid2, "78")
        self.assertIn("78", focus2 or "")


class IosHelperTests(unittest.TestCase):
    def test_write_runner_and_xctestrun_env_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = ios_qa_helper.write_runner_project(root / "runner", "TEAM123", "com.example.runner")
            pbx = (proj / "project.pbxproj").read_text(encoding="utf-8")
            self.assertIn('productType = "com.apple.product-type.bundle.ui-testing";', pbx)
            self.assertIn("USES_XCTRUNNER = YES;", pbx)
            self.assertIn("DEVELOPMENT_TEAM = TEAM123;", pbx)
            self.assertIn("PRODUCT_BUNDLE_IDENTIFIER = com.example.runner;", pbx)
            self.assertNotIn("TEST_TARGET_NAME", pbx)

            # Test .xctestrun v2 plist env injection with strict 0600 permissions
            orig = root / "sample.xctestrun"
            dst = root / ".injected.xctestrun"
            with orig.open("wb") as fh:
                plistlib.dump({
                    "FormatVersion": 2,
                    "TestConfigurations": [{"Name": "Default", "TestTargets": [{"BlueprintName": "DeviceQARunnerUITests"}]}],
                }, fh)
            ios_qa_helper._inject_env_into_xctestrun(orig, {"QA_PLAN_B64": "abc", "QA_SECRET_1": "s3cr3t"}, dst)
            self.assertEqual(dst.stat().st_mode & 0o777, 0o600)
            patched = plistlib.loads(dst.read_bytes())
            ev = patched["TestConfigurations"][0]["TestTargets"][0]["EnvironmentVariables"]
            self.assertEqual(ev["QA_PLAN_B64"], "abc")
            self.assertEqual(ev["QA_SECRET_1"], "s3cr3t")

    def test_find_cached_xctestrun_ignores_hidden_temp_and_cleans_stale_orphans(self) -> None:
        import os
        import time

        with tempfile.TemporaryDirectory() as tmp:
            runner = Path(tmp) / "runner"
            products = runner / "DerivedData" / "Build" / "Products"
            products.mkdir(parents=True)
            real = products / "DeviceQARunnerUITests_iphoneos26.5-arm64.xctestrun"
            real.write_text("real", encoding="utf-8")
            stale_tmp = products / ".qa-run-99c97493.xctestrun"
            stale_tmp.write_text("stale", encoding="utf-8")
            fresh_tmp = products / ".qa-run-live1234.xctestrun"
            fresh_tmp.write_text("fresh", encoding="utf-8")
            now = time.time()
            os.utime(real, (now - 7200, now - 7200))
            os.utime(stale_tmp, (now - 5000, now - 5000))
            os.utime(fresh_tmp, (now - 30, now - 30))

            # Must choose real .xctestrun even though temp files have newer mtimes
            self.assertEqual(ios_qa_helper.find_cached_xctestrun(runner), real)
            removed = ios_qa_helper.cleanup_stale_temp_xctestruns(products, max_age_seconds=3600)
            self.assertEqual(removed, 1)
            self.assertFalse(stale_tmp.exists())
            self.assertTrue(fresh_tmp.exists())
            self.assertTrue(real.exists())

    def test_normalize_and_validate_plan_aliases_and_fast_fail(self) -> None:
        plan = {
            "bundleId": "yxteink.xthelper",
            "steps": [
                {"action": "tap", "label": "dark"},
                {"action": "tap", "x": 0.5, "y": 0.8},
                {"action": "screenshot", "name": "ok"},
            ],
        }
        norm = ios_qa_helper.normalize_and_validate_plan(plan)
        self.assertEqual(norm["steps"][0]["action"], "tap_element")
        self.assertEqual(norm["steps"][1]["action"], "tap_norm")

        with self.assertRaises(ValueError):
            ios_qa_helper.normalize_and_validate_plan({"steps": [{"action": "bogus_op"}]})
        with self.assertRaises(ValueError):
            ios_qa_helper.normalize_and_validate_plan({"steps": [{"action": "tap_norm", "x": 1.5, "y": 0.2}]})
        with self.assertRaises(ValueError):
            ios_qa_helper.normalize_and_validate_plan({"steps": [{"action": "tap_element"}]})

    def test_select_existing_simulator_prefers_booted_and_matches_hint_without_creating(self) -> None:
        sims = [
            {"name": "iPad Pro", "udid": "u-ipad", "state": "Shutdown", "runtime": "iOS-26-5"},
            {"name": "iPhone 14", "udid": "u-14", "state": "Shutdown", "runtime": "iOS-16-4"},
            {"name": "iPhone 17 Pro", "udid": "u-17p", "state": "Shutdown", "runtime": "iOS-26-5"},
            {"name": "iPhone 17", "udid": "u-17", "state": "Booted", "runtime": "iOS-26-5"},
        ]
        chosen = ios_qa_helper.select_existing_simulator(sims, os_major="26", device_hint="iPhone 17")
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["udid"], "u-17")
        chosen_16 = ios_qa_helper.select_existing_simulator(sims, os_major="16")
        self.assertEqual(chosen_16["udid"], "u-14")

    def test_list_existing_android_avds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Pixel_4.ini").write_text("path=/fake/Pixel_4.avd\n", encoding="utf-8")
            (root / "Pixel_10_Pro_Fold.ini").write_text("path=/fake/Pixel_10_Pro_Fold.avd\n", encoding="utf-8")
            avds = android_qa_helper.list_existing_avds(root)
            self.assertEqual([a["name"] for a in avds], ["Pixel_10_Pro_Fold", "Pixel_4"])

    def test_build_test_without_building_cmd_pins_runner_derived_data(self) -> None:
        runner = Path("/tmp/fake-ios-runner")
        xct = runner / "DerivedData" / "Build" / "Products" / ".qa-run-deadbeef.xctestrun"
        xcres = Path("/tmp/out.xcresult")
        cmd = ios_qa_helper.build_test_without_building_cmd(
            xctestrun=xct,
            udid="00008140-TEST",
            runner_dir=runner,
            xcresult=xcres,
            only_test="DeviceQARunnerUITests/PlanDrivenQATests/testRunPlan",
        )
        self.assertIn("-derivedDataPath", cmd)
        dd_idx = cmd.index("-derivedDataPath")
        self.assertEqual(cmd[dd_idx + 1], str(runner / "DerivedData"))
        self.assertIn("-parallel-testing-enabled", cmd)

    def test_export_xcresult_skips_auto_screen_recording_videos_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_default = root / "out_default"
            out_with_vid = root / "out_with_vid"
            fake_xcresult = root / "run.xcresult"
            fake_xcresult.mkdir()

            def _fake_run(cmd, **_kwargs):
                if "summary" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout='{"passedTests":0,"failedTests":1}', stderr="")
                if "export" in cmd:
                    att_dir = Path(cmd[cmd.index("--output-path") + 1])
                    att_dir.mkdir(parents=True, exist_ok=True)
                    (att_dir / "shot_01.png").write_bytes(b"\x89PNG\r\n\x1a\n")
                    (att_dir / "rec_01.mp4").write_bytes(b"ftypmp42")
                    manifest = [{
                        "attachments": [
                            {"exportedFileName": "shot_01.png", "suggestedHumanReadableName": "01-home_0_11111111-1111-1111-1111-111111111111.png"},
                            {"exportedFileName": "rec_01.mp4", "suggestedHumanReadableName": "Screen Recording_2026-12-30.mp4"},
                        ]
                    }]
                    (att_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with mock.patch.object(ios_qa_helper.subprocess, "run", side_effect=_fake_run):
                r_def = ios_qa_helper._export_xcresult_named(fake_xcresult, out_default, export_videos=False)
                self.assertEqual([Path(p).name for p in r_def["exported_files"]], ["01-home.png"])
                self.assertEqual(r_def["skipped_videos"], ["Screen Recording_2026-12-30.mp4"])
                self.assertFalse((out_default / "Screen_Recording_2026-12-30.mp4").exists())

                r_vid = ios_qa_helper._export_xcresult_named(fake_xcresult, out_with_vid, export_videos=True)
                self.assertEqual(len(r_vid["exported_files"]), 2)
                self.assertEqual(r_vid["skipped_videos"], [])

    def test_preflight_ios_worktree_detects_missing_or_broken_flutter_plugin_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ios_dir = root / "xthelper_ios"
            fl_dir = root / "flutter_module"
            (ios_dir / "Pods").mkdir(parents=True)
            (ios_dir / "Podfile.lock").write_text("PODS:\n", encoding="utf-8")
            (ios_dir / "Pods" / "Manifest.lock").write_text("PODS:\n", encoding="utf-8")
            fl_dir.mkdir(parents=True)
            (fl_dir / "pubspec.yaml").write_text("name: flutter_module\n", encoding="utf-8")

            with mock.patch.object(ios_qa_helper, "discover_ios_devices", return_value={"connected_physical": [], "recommended_simulators": []}):
                # Missing .ios/Flutter and .ios/.symlinks/plugins must fail preflight cleanly
                res_missing = ios_qa_helper.preflight_ios_worktree(ios_dir)
                self.assertFalse(res_missing["ok"])
                self.assertFalse(res_missing["flutter_symlinks_ok"])
                self.assertTrue(any("Generated.xcconfig" in e for e in res_missing["errors"]))
                self.assertTrue(any(".symlinks/plugins" in e for e in res_missing["errors"]))

                # Broken plugin symlink must also fail preflight cleanly
                (fl_dir / ".ios" / "Flutter").mkdir(parents=True)
                (fl_dir / ".ios" / "Flutter" / "Generated.xcconfig").write_text("// ok\n", encoding="utf-8")
                (fl_dir / ".ios" / "Flutter" / "podhelper.rb").write_text("# ok\n", encoding="utf-8")
                plugins_dir = fl_dir / ".ios" / ".symlinks" / "plugins"
                plugins_dir.mkdir(parents=True)
                (plugins_dir / "sqflite_darwin").symlink_to(root / "does-not-exist")

                res_broken = ios_qa_helper.preflight_ios_worktree(ios_dir)
                self.assertFalse(res_broken["ok"])
                self.assertEqual(res_broken["broken_flutter_symlinks"], ["sqflite_darwin"])

                # Valid symlink passes preflight
                real_plugin = root / "pub-cache-sqflite"
                real_plugin.mkdir()
                (plugins_dir / "sqflite_darwin").unlink()
                (plugins_dir / "sqflite_darwin").symlink_to(real_plugin)
                res_ok = ios_qa_helper.preflight_ios_worktree(ios_dir)
                self.assertTrue(res_ok["ok"], res_ok)
                self.assertTrue(res_ok["flutter_symlinks_ok"])

    def test_preflight_ios_worktree_checks_and_fixes_gitignored_flutter_sdk_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_sdk = root / "flutter-sdk-real"
            fake_sdk.mkdir()
            ref_dir = root / "ref_ios"
            (ref_dir / "Pods" / "Pods.xcodeproj").mkdir(parents=True)
            (ref_dir / "Podfile.lock").write_text("PODS:\n", encoding="utf-8")
            (ref_dir / "Pods" / "Manifest.lock").write_text("PODS:\n", encoding="utf-8")
            (ref_dir / "Pods" / "Pods.xcodeproj" / "project.pbxproj").write_text(
                'FRAMEWORK_SEARCH_PATHS = "$(PODS_ROOT)/../.flutter-sdk/bin/cache/artifacts/engine/ios/Flutter.xcframework";\n',
                encoding="utf-8",
            )
            (ref_dir / ".flutter-sdk").symlink_to(fake_sdk)

            wt_root = root / "wt"
            ios_dir = wt_root / "xthelper_ios"
            fl_dir = wt_root / "flutter_module"
            (ios_dir / "Pods" / "Pods.xcodeproj").mkdir(parents=True)
            (ios_dir / "Podfile.lock").write_text("PODS:\n", encoding="utf-8")
            (ios_dir / "Pods" / "Manifest.lock").write_text("PODS:\n", encoding="utf-8")
            (ios_dir / "Pods" / "Pods.xcodeproj" / "project.pbxproj").write_text(
                'FRAMEWORK_SEARCH_PATHS = "$(PODS_ROOT)/../.flutter-sdk/bin/cache/artifacts/engine/ios/Flutter.xcframework";\n',
                encoding="utf-8",
            )
            (fl_dir / ".ios" / "Flutter").mkdir(parents=True)
            (fl_dir / "pubspec.yaml").write_text("name: flutter_module\n", encoding="utf-8")
            (fl_dir / ".ios" / "Flutter" / "Generated.xcconfig").write_text("// ok\n", encoding="utf-8")
            (fl_dir / ".ios" / "Flutter" / "podhelper.rb").write_text("# ok\n", encoding="utf-8")
            (fl_dir / ".ios" / ".symlinks" / "plugins").mkdir(parents=True)

            with mock.patch.object(ios_qa_helper, "discover_ios_devices", return_value={"connected_physical": [], "recommended_simulators": []}):
                # Without --fix-pods, missing .flutter-sdk must fail fast before xcodebuild
                res_fail = ios_qa_helper.preflight_ios_worktree(ios_dir, reference_dir=ref_dir, fix_pods=False)
                self.assertFalse(res_fail["ok"])
                self.assertFalse(res_fail["flutter_sdk_ok"])
                self.assertTrue(any(".flutter-sdk" in e for e in res_fail["errors"]))

                # With --fix-pods, preflight recreates .flutter-sdk symlink pointing to resolved SDK target
                res_fixed = ios_qa_helper.preflight_ios_worktree(ios_dir, reference_dir=ref_dir, fix_pods=True)
                self.assertTrue(res_fixed["ok"], res_fixed)
                self.assertTrue(res_fixed["flutter_sdk_ok"])
                self.assertTrue((ios_dir / ".flutter-sdk").is_symlink())
                self.assertEqual((ios_dir / ".flutter-sdk").resolve(), fake_sdk.resolve())
                self.assertTrue(any(".flutter-sdk" in a for a in res_fixed["actions"]))


class PreflightPkgTests(unittest.TestCase):
    def test_ohos_preflight_blocks_unsigned_and_accepts_signed_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unsigned = root / "entry-default-unsigned.hap"
            with zipfile.ZipFile(unsigned, "w") as zf:
                zf.writestr("module.json", json.dumps({"app": {"bundleName": "com.xteink.hm", "versionName": "2.8.2", "versionCode": 100}}))
            res_bad = qa_preflight_pkg.check_ohos_hap(unsigned)
            self.assertFalse(res_bad["ok"])
            self.assertTrue(any("Unsigned HAP" in e for e in res_bad["errors"]))

            signed = root / "entry-default-signed.hap"
            with zipfile.ZipFile(signed, "w") as zf:
                zf.writestr("module.json", json.dumps({"app": {"bundleName": "com.xteink.hm", "versionName": "2.8.2", "versionCode": 100}}))
            with signed.open("ab") as fh:
                fh.write(b"OpenHarmony-test-sig")
            res_ok = qa_preflight_pkg.check_ohos_hap(signed, expected_bundle_name="com.xteink.hm")
            self.assertTrue(res_ok["ok"], res_ok)
            self.assertEqual(res_ok["bundle_name"], "com.xteink.hm")

            res_wrong = qa_preflight_pkg.check_ohos_hap(signed, expected_bundle_name="com.other.app")
            self.assertFalse(res_wrong["ok"])

    def test_ios_preflight_supports_ipa_archive_with_auto_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ipa_path = root / "candidate.ipa"
            plist_bytes = plistlib.dumps({
                "CFBundleIdentifier": "yxteink.xthelper",
                "CFBundleExecutable": "xthelper",
                "CFBundleShortVersionString": "2.8.2",
                "CFBundleVersion": "101",
            })
            profile_plist = plistlib.dumps({
                "Name": "Dev Profile",
                "ExpirationDate": "2027-10-08",
                "ProvisionedDevices": ["00008140-VALID"],
            })
            with zipfile.ZipFile(ipa_path, "w") as zf:
                zf.writestr("Payload/xthelper.app/Info.plist", plist_bytes)
                zf.writestr("Payload/xthelper.app/xthelper", b"\xcf\xfa\xed\xfeBINARY")
                zf.writestr("Payload/xthelper.app/embedded.mobileprovision", b"FAKE_CMS")

            def _fake_run(cmd, **_kwargs):
                if cmd[0] == "codesign":
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if cmd[0] == "security":
                    return subprocess.CompletedProcess(cmd, 0, stdout=profile_plist, stderr=b"")
                return subprocess.run(cmd, **_kwargs)

            with mock.patch.object(qa_preflight_pkg.shutil, "which", return_value=None), \
                 mock.patch.object(qa_preflight_pkg.subprocess, "run", side_effect=_fake_run):
                res = qa_preflight_pkg.check_ios_app(
                    ipa_path,
                    expected_bundle_id="yxteink.xthelper",
                    device_udid="00008140-VALID",
                )
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["source_type"], "ipa")
                self.assertEqual(res["app_name"], "xthelper.app")
                self.assertEqual(res["bundle_id"], "yxteink.xthelper")
                self.assertTrue(res["ipa_sha256"])
                self.assertTrue(res["executable_sha256"])

                res_bad_udid = qa_preflight_pkg.check_ios_app(
                    ipa_path,
                    expected_bundle_id="yxteink.xthelper",
                    device_udid="00008140-OTHER",
                )
                self.assertFalse(res_bad_udid["ok"])
                self.assertTrue(any("NOT provisioned" in e for e in res_bad_udid["errors"]))

    def test_android_preflight_discovers_sdk_build_tools_and_warns_new_package_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            apk_path = root / "app-debug.apk"
            with zipfile.ZipFile(apk_path, "w") as zf:
                zf.writestr("AndroidManifest.xml", b"dummy")
            sdk = root / "sdk"
            bt36 = sdk / "build-tools" / "36.0.0"
            pt = sdk / "platform-tools"
            bt36.mkdir(parents=True)
            pt.mkdir(parents=True)
            for tool in (bt36 / "apksigner", bt36 / "aapt2", pt / "adb"):
                tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                tool.chmod(0o755)

            def _fake_run(cmd, **_kwargs):
                exe = Path(cmd[0]).name
                if exe == "apksigner":
                    return subprocess.CompletedProcess(cmd, 0, stdout="Verifies\n", stderr="")
                if exe == "aapt2":
                    out = "package: name='com.liushuo.flowcard.redesign' versionCode='5' versionName='1.1.3'\n"
                    return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
                if exe == "adb":
                    return subprocess.CompletedProcess(cmd, 0, stdout="package:com.liushuo.flowcard\n", stderr="")
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unexpected")

            with mock.patch.object(qa_preflight_pkg.shutil, "which", return_value=None), \
                 mock.patch.object(qa_preflight_pkg.subprocess, "run", side_effect=_fake_run):
                res = qa_preflight_pkg.check_android_apk(
                    apk_path,
                    serial="TESTSERIAL",
                    sdk_root=sdk,
                )
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["signature_verified"])
            self.assertEqual(res["package_name"], "com.liushuo.flowcard.redesign")
            self.assertEqual(res["version_name"], "1.1.3")
            self.assertEqual(res["version_code"], "5")
            self.assertEqual(res["device_installed_related"], ["com.liushuo.flowcard"])
            self.assertTrue(any("ColorOS" in w for w in res["warnings"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)

#!/usr/bin/env python3
"""Permanent signed iOS DeviceQARunner manager & worktree preflight helper (`mobile-device-qa`).

Eliminates the #1 iOS QA pain points:
1. Never hand-craft ephemeral `.pbxproj` files per run -> maintains ONE reusable,
   pre-signed `DeviceQARunner.xcodeproj` + cached `.xctestrun` under
   `~/.local/state/mobile-device-qa/ios-runner/`.
2. JSON plan-driven execution (`test-without-building`) -> 90% of iOS QA flows
   (launch, wait, tap element/normalized coords, swipe, safe Keychain text input,
   screenshot, UI tree dump, assert, restore) run in seconds without writing Swift
   or recompiling!
3. Automatic worktree preflight (`preflight-worktree`) -> detects missing `Pods/`
   or broken `../flutter_module` links BEFORE `xcodebuild` fails, and can fast-clone
   matching `Pods/` from a warm reference checkout when `Podfile.lock` matches.
4. Clean evidence export -> extracts human-named PNG/TXT attachments from `.xcresult`
   using `manifest.json` and removes bloated raw `.xcresult` by default.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4

DEFAULT_RUNNER_DIR = Path.home() / ".local" / "state" / "mobile-device-qa" / "ios-runner"
DEFAULT_TEAM_ID = "54VHD66W5J"
DEFAULT_RUNNER_BUNDLE_ID = "yxteink.deviceqa.runner"
DEFAULT_TARGET_APP_ID = "yxteink.xthelper"
DEFAULT_SCHEME = "DeviceQARunnerUITests"


PLAN_DRIVEN_SWIFT = r'''import XCTest

private struct QAPlan: Decodable {
    let bundleId: String?
    let launchArguments: [String]?
    let steps: [QAStep]
}

private struct QAStep: Decodable {
    let action: String
    let bundleId: String?
    let launchArguments: [String]?
    let timeout: Double?
    let seconds: Double?
    let identifier: String?
    let label: String?
    let labelContains: String?
    let elementType: String?
    let index: Int?
    let x: Double?
    let y: Double?
    let x1: Double?
    let y1: Double?
    let x2: Double?
    let y2: Double?
    let duration: Double?
    let text: String?
    let secretRef: String?
    let clearFirst: Bool?
    let name: String?
    let optional: Bool?
}

final class PlanDrivenQATests: XCTestCase {
    override func setUpWithError() throws {
        continueAfterFailure = false
    }

    @MainActor
    func testRunPlan() throws {
        let env = ProcessInfo.processInfo.environment
        guard let b64 = env["QA_PLAN_B64"], !b64.isEmpty,
              let data = Data(base64Encoded: b64) else {
            XCTFail("Missing or invalid QA_PLAN_B64 environment variable.")
            return
        }
        let plan = try JSONDecoder().decode(QAPlan.self, from: data)
        var activeBundleId = plan.bundleId ?? "yxteink.xthelper"
        var app = XCUIApplication(bundleIdentifier: activeBundleId)

        for (idx, step) in plan.steps.enumerated() {
            let stepTag = "step-\(idx + 1)-\(step.action)"
            let timeout = step.timeout ?? 10.0

            switch step.action {
            case "launch":
                if let bid = step.bundleId, !bid.isEmpty {
                    activeBundleId = bid
                    app = XCUIApplication(bundleIdentifier: activeBundleId)
                }
                if let args = step.launchArguments ?? plan.launchArguments {
                    app.launchArguments = args
                }
                app.launch()

            case "activate":
                if let bid = step.bundleId, !bid.isEmpty {
                    activeBundleId = bid
                    app = XCUIApplication(bundleIdentifier: activeBundleId)
                }
                app.activate()

            case "terminate":
                app.terminate()

            case "wait":
                Thread.sleep(forTimeInterval: step.seconds ?? 1.0)

            case "screenshot":
                let shot = XCUIScreen.main.screenshot()
                keep(XCTAttachment(screenshot: shot), named: step.name ?? stepTag)

            case "dump_tree":
                keep(XCTAttachment(string: app.debugDescription), named: step.name ?? "\(stepTag)-tree")

            case "tap":
                if let nx = step.x, let ny = step.y,
                   step.identifier == nil, step.label == nil, step.labelContains == nil, step.elementType == nil {
                    let coord = app.coordinate(withNormalizedOffset: CGVector(dx: nx, dy: ny))
                    coord.tap()
                } else {
                    let el = resolveElement(in: app, step: step)
                    if !el.waitForExistence(timeout: timeout) {
                        keep(XCTAttachment(screenshot: XCUIScreen.main.screenshot()), named: "\(stepTag)-missing")
                        if step.optional != true {
                            XCTFail("\(stepTag): element not found for tap")
                            return
                        }
                        continue
                    }
                    if el.isHittable {
                        el.tap()
                    } else {
                        el.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5)).tap()
                    }
                }

            case "tap_norm":
                guard let nx = step.x, let ny = step.y else {
                    XCTFail("\(stepTag): tap_norm requires x and y in [0,1]")
                    return
                }
                let coord = app.coordinate(withNormalizedOffset: CGVector(dx: nx, dy: ny))
                coord.tap()

            case "swipe_norm":
                guard let x1 = step.x1, let y1 = step.y1, let x2 = step.x2, let y2 = step.y2 else {
                    XCTFail("\(stepTag): swipe_norm requires x1, y1, x2, y2")
                    return
                }
                let start = app.coordinate(withNormalizedOffset: CGVector(dx: x1, dy: y1))
                let end = app.coordinate(withNormalizedOffset: CGVector(dx: x2, dy: y2))
                start.press(forDuration: step.duration ?? 0.05, thenDragTo: end)

            case "wait_element", "assert_exists":
                let el = resolveElement(in: app, step: step)
                if !el.waitForExistence(timeout: timeout) {
                    keep(XCTAttachment(screenshot: XCUIScreen.main.screenshot()), named: "\(stepTag)-missing")
                    if step.optional != true {
                        XCTFail("\(stepTag): element not found within \(timeout)s")
                        return
                    }
                }

            case "assert_not_exists":
                let el = resolveElement(in: app, step: step)
                if el.waitForExistence(timeout: timeout) {
                    keep(XCTAttachment(screenshot: XCUIScreen.main.screenshot()), named: "\(stepTag)-unexpected")
                    XCTFail("\(stepTag): element unexpectedly exists")
                    return
                }

            case "tap_element":
                let el = resolveElement(in: app, step: step)
                if !el.waitForExistence(timeout: timeout) {
                    keep(XCTAttachment(screenshot: XCUIScreen.main.screenshot()), named: "\(stepTag)-missing")
                    if step.optional != true {
                        XCTFail("\(stepTag): element not found for tap")
                        return
                    }
                    continue
                }
                if el.isHittable {
                    el.tap()
                } else {
                    el.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5)).tap()
                }

            case "type_text":
                let resolvedText: String
                if let ref = step.secretRef, !ref.isEmpty {
                    guard let secret = env[ref], !secret.isEmpty else {
                        XCTFail("\(stepTag): missing secret env var \(ref)")
                        return
                    }
                    resolvedText = secret
                } else if let plain = step.text {
                    resolvedText = plain
                } else {
                    XCTFail("\(stepTag): type_text requires text or secretRef")
                    return
                }

                let hasSel = (step.identifier != nil || step.label != nil || step.labelContains != nil || step.elementType != nil)
                if hasSel {
                    let el = resolveElement(in: app, step: step)
                    guard el.waitForExistence(timeout: timeout) else {
                        keep(XCTAttachment(screenshot: XCUIScreen.main.screenshot()), named: "\(stepTag)-missing")
                        XCTFail("\(stepTag): input element not found")
                        return
                    }
                    el.tap()
                    if step.clearFirst ?? true {
                        if let existing = el.value as? String, !existing.isEmpty {
                            let delStr = String(repeating: XCUIKeyboardKey.delete.rawValue, count: min(existing.count + 4, 64))
                            el.typeText(delStr)
                        }
                    }
                    el.typeText(resolvedText)
                } else {
                    app.typeText(resolvedText)
                }

            default:
                XCTFail("\(stepTag): unsupported action '\(step.action)'")
                return
            }
        }
    }

    @MainActor
    private func resolveElement(in app: XCUIApplication, step: QAStep) -> XCUIElement {
        let query: XCUIElementQuery
        switch (step.elementType ?? "any").lowercased() {
        case "button":
            query = app.buttons
        case "statictext", "text":
            query = app.staticTexts
        case "textfield":
            query = app.textFields
        case "securetextfield":
            query = app.secureTextFields
        case "tab", "tabbarbutton":
            query = app.tabBars.buttons
        default:
            query = app.descendants(matching: .any)
        }

        let filtered: XCUIElementQuery
        if let ident = step.identifier, !ident.isEmpty {
            filtered = query.matching(identifier: ident)
        } else if let lbl = step.label, !lbl.isEmpty {
            filtered = query.matching(NSPredicate(format: "label == %@", lbl))
        } else if let sub = step.labelContains, !sub.isEmpty {
            filtered = query.matching(NSPredicate(format: "label CONTAINS %@", sub))
        } else {
            filtered = query
        }
        return filtered.element(boundBy: step.index ?? 0)
    }

    private func keep(_ attachment: XCTAttachment, named name: String) {
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }
}
'''

CUSTOM_SWIFT = r'''import XCTest

/// Optional slot for complex custom XCUITest methods (edit only this file, never `.pbxproj`).
final class CustomQATests: XCTestCase {
    @MainActor
    func testPing() throws {
        let app = XCUIApplication(bundleIdentifier: "yxteink.xthelper")
        app.activate()
        let shot = XCUIScreen.main.screenshot()
        let att = XCTAttachment(screenshot: shot)
        att.name = "ping"
        att.lifetime = .keepAlways
        add(att)
    }
}
'''


def _render_pbxproj(team_id: str, bundle_id: str) -> str:
    return f'''// !$*UTF8*$!
{{
	archiveVersion = 1;
	classes = {{
	}};
	objectVersion = 56;
	objects = {{

/* Begin PBXBuildFile section */
		AA0000010000000000000001 /* PlanDrivenQATests.swift in Sources */ = {{isa = PBXBuildFile; fileRef = BB0000010000000000000001 /* PlanDrivenQATests.swift */; }};
		AA0000010000000000000002 /* CustomQATests.swift in Sources */ = {{isa = PBXBuildFile; fileRef = BB0000010000000000000002 /* CustomQATests.swift */; }};
/* End PBXBuildFile section */

/* Begin PBXFileReference section */
		BB0000010000000000000001 /* PlanDrivenQATests.swift */ = {{isa = PBXFileReference; lastKnownFileType = sourcecode.swift; path = PlanDrivenQATests.swift; sourceTree = "<group>"; }};
		BB0000010000000000000002 /* CustomQATests.swift */ = {{isa = PBXFileReference; lastKnownFileType = sourcecode.swift; path = CustomQATests.swift; sourceTree = "<group>"; }};
		BB0000010000000000000003 /* DeviceQARunnerUITests.xctest */ = {{isa = PBXFileReference; explicitFileType = wrapper.cfbundle; includeInIndex = 0; path = DeviceQARunnerUITests.xctest; sourceTree = BUILT_PRODUCTS_DIR; }};
/* End PBXFileReference section */

/* Begin PBXFrameworksBuildPhase section */
		CC0000010000000000000001 /* Frameworks */ = {{
			isa = PBXFrameworksBuildPhase;
			buildActionMask = 2147483647;
			files = (
			);
			runOnlyForDeploymentPostprocessing = 0;
		}};
/* End PBXFrameworksBuildPhase section */

/* Begin PBXGroup section */
		DD0000010000000000000001 = {{
			isa = PBXGroup;
			children = (
				DD0000010000000000000002 /* DeviceQARunnerUITests */,
				DD0000010000000000000003 /* Products */,
			);
			sourceTree = "<group>";
		}};
		DD0000010000000000000002 /* DeviceQARunnerUITests */ = {{
			isa = PBXGroup;
			children = (
				BB0000010000000000000001 /* PlanDrivenQATests.swift */,
				BB0000010000000000000002 /* CustomQATests.swift */,
			);
			path = DeviceQARunnerUITests;
			sourceTree = "<group>";
		}};
		DD0000010000000000000003 /* Products */ = {{
			isa = PBXGroup;
			children = (
				BB0000010000000000000003 /* DeviceQARunnerUITests.xctest */,
			);
			name = Products;
			sourceTree = "<group>";
		}};
/* End PBXGroup section */

/* Begin PBXNativeTarget section */
		EE0000010000000000000001 /* DeviceQARunnerUITests */ = {{
			isa = PBXNativeTarget;
			buildConfigurationList = FF0000010000000000000002 /* Build configuration list for PBXNativeTarget "DeviceQARunnerUITests" */;
			buildPhases = (
				110000010000000000000001 /* Sources */,
				CC0000010000000000000001 /* Frameworks */,
				220000010000000000000001 /* Resources */,
			);
			buildRules = (
			);
			dependencies = (
			);
			name = DeviceQARunnerUITests;
			productName = DeviceQARunnerUITests;
			productReference = BB0000010000000000000003 /* DeviceQARunnerUITests.xctest */;
			productType = "com.apple.product-type.bundle.ui-testing";
		}};
/* End PBXNativeTarget section */

/* Begin PBXProject section */
		330000010000000000000001 /* Project object */ = {{
			isa = PBXProject;
			attributes = {{
				BuildIndependentTargetsInParallel = 1;
				LastSwiftUpdateCheck = 1600;
				LastUpgradeCheck = 1600;
				TargetAttributes = {{
					EE0000010000000000000001 = {{
						CreatedOnToolsVersion = 16.0;
						DevelopmentTeam = {team_id};
						ProvisioningStyle = Automatic;
					}};
				}};
			}};
			buildConfigurationList = FF0000010000000000000001 /* Build configuration list for PBXProject "DeviceQARunner" */;
			compatibilityVersion = "Xcode 14.0";
			developmentRegion = en;
			hasScannedForEncodings = 0;
			knownRegions = (
				en,
				Base,
			);
			mainGroup = DD0000010000000000000001;
			productRefGroup = DD0000010000000000000003 /* Products */;
			projectDirPath = "";
			projectRoot = "";
			targets = (
				EE0000010000000000000001 /* DeviceQARunnerUITests */,
			);
		}};
/* End PBXProject section */

/* Begin PBXResourcesBuildPhase section */
		220000010000000000000001 /* Resources */ = {{
			isa = PBXResourcesBuildPhase;
			buildActionMask = 2147483647;
			files = (
			);
			runOnlyForDeploymentPostprocessing = 0;
		}};
/* End PBXResourcesBuildPhase section */

/* Begin PBXSourcesBuildPhase section */
		110000010000000000000001 /* Sources */ = {{
			isa = PBXSourcesBuildPhase;
			buildActionMask = 2147483647;
			files = (
				AA0000010000000000000001 /* PlanDrivenQATests.swift in Sources */,
				AA0000010000000000000002 /* CustomQATests.swift in Sources */,
			);
			runOnlyForDeploymentPostprocessing = 0;
		}};
/* End PBXSourcesBuildPhase section */

/* Begin XCBuildConfiguration section */
		440000010000000000000001 /* Debug */ = {{
			isa = XCBuildConfiguration;
			buildSettings = {{
				ALWAYS_SEARCH_USER_PATHS = NO;
				CLANG_ENABLE_MODULES = YES;
				IPHONEOS_DEPLOYMENT_TARGET = 15.0;
				SDKROOT = iphoneos;
				SWIFT_OPTIMIZATION_LEVEL = "-Onone";
				SWIFT_VERSION = 5.0;
			}};
			name = Debug;
		}};
		440000010000000000000002 /* Release */ = {{
			isa = XCBuildConfiguration;
			buildSettings = {{
				ALWAYS_SEARCH_USER_PATHS = NO;
				CLANG_ENABLE_MODULES = YES;
				IPHONEOS_DEPLOYMENT_TARGET = 15.0;
				SDKROOT = iphoneos;
				SWIFT_VERSION = 5.0;
			}};
			name = Release;
		}};
		440000010000000000000003 /* Debug */ = {{
			isa = XCBuildConfiguration;
			buildSettings = {{
				CODE_SIGN_STYLE = Automatic;
				CURRENT_PROJECT_VERSION = 1;
				DEVELOPMENT_TEAM = {team_id};
				GENERATE_INFOPLIST_FILE = YES;
				IPHONEOS_DEPLOYMENT_TARGET = 15.0;
				MARKETING_VERSION = 1.0;
				PRODUCT_BUNDLE_IDENTIFIER = {bundle_id};
				PRODUCT_NAME = "$(TARGET_NAME)";
				SWIFT_EMIT_LOC_STRINGS = NO;
				SWIFT_VERSION = 5.0;
				TARGETED_DEVICE_FAMILY = "1,2";
				USES_XCTRUNNER = YES;
			}};
			name = Debug;
		}};
		440000010000000000000004 /* Release */ = {{
			isa = XCBuildConfiguration;
			buildSettings = {{
				CODE_SIGN_STYLE = Automatic;
				CURRENT_PROJECT_VERSION = 1;
				DEVELOPMENT_TEAM = {team_id};
				GENERATE_INFOPLIST_FILE = YES;
				IPHONEOS_DEPLOYMENT_TARGET = 15.0;
				MARKETING_VERSION = 1.0;
				PRODUCT_BUNDLE_IDENTIFIER = {bundle_id};
				PRODUCT_NAME = "$(TARGET_NAME)";
				SWIFT_EMIT_LOC_STRINGS = NO;
				SWIFT_VERSION = 5.0;
				TARGETED_DEVICE_FAMILY = "1,2";
				USES_XCTRUNNER = YES;
			}};
			name = Release;
		}};
/* End XCBuildConfiguration section */

/* Begin XCConfigurationList section */
		FF0000010000000000000001 /* Build configuration list for PBXProject "DeviceQARunner" */ = {{
			isa = XCConfigurationList;
			buildConfigurations = (
				440000010000000000000001 /* Debug */,
				440000010000000000000002 /* Release */,
			);
			defaultConfigurationIsVisible = 0;
			defaultConfigurationName = Debug;
		}};
		FF0000010000000000000002 /* Build configuration list for PBXNativeTarget "DeviceQARunnerUITests" */ = {{
			isa = XCConfigurationList;
			buildConfigurations = (
				440000010000000000000003 /* Debug */,
				440000010000000000000004 /* Release */,
			);
			defaultConfigurationIsVisible = 0;
			defaultConfigurationName = Debug;
		}};
/* End XCConfigurationList section */
	}};
	rootObject = 330000010000000000000001 /* Project object */;
}}
'''


def _render_scheme() -> str:
    return '''<?xml version="1.0" encoding="UTF-8"?>
<Scheme
   LastUpgradeVersion = "1600"
   version = "1.7">
   <BuildAction
      parallelizeBuildables = "YES"
      buildImplicitDependencies = "YES">
      <BuildActionEntries>
         <BuildActionEntry
            buildForTesting = "YES"
            buildForRunning = "NO"
            buildForProfiling = "NO"
            buildForArchiving = "NO"
            buildForAnalyzing = "NO">
            <BuildableReference
               BuildableIdentifier = "primary"
               BlueprintIdentifier = "EE0000010000000000000001"
               BuildableName = "DeviceQARunnerUITests.xctest"
               BlueprintName = "DeviceQARunnerUITests"
               ReferencedContainer = "container:DeviceQARunner.xcodeproj">
            </BuildableReference>
         </BuildActionEntry>
      </BuildActionEntries>
   </BuildAction>
   <TestAction
      buildConfiguration = "Debug"
      selectedDebuggerIdentifier = "Xcode.DebuggerFoundation.Debugger.LLDB"
      selectedLauncherIdentifier = "Xcode.DebuggerFoundation.Launcher.LLDB"
      shouldUseLaunchSchemeArgsEnv = "YES">
      <Testables>
         <TestableReference
            skipped = "NO">
            <BuildableReference
               BuildableIdentifier = "primary"
               BlueprintIdentifier = "EE0000010000000000000001"
               BuildableName = "DeviceQARunnerUITests.xctest"
               BlueprintName = "DeviceQARunnerUITests"
               ReferencedContainer = "container:DeviceQARunner.xcodeproj">
            </BuildableReference>
         </TestableReference>
      </Testables>
   </TestAction>
   <LaunchAction
      buildConfiguration = "Debug"
      selectedDebuggerIdentifier = "Xcode.DebuggerFoundation.Debugger.LLDB"
      selectedLauncherIdentifier = "Xcode.DebuggerFoundation.Launcher.LLDB"
      launchStyle = "0"
      useCustomWorkingDirectory = "NO"
      ignoresPersistentStateOnLaunch = "NO"
      debugDocumentVersioning = "YES"
      allowLocationSimulation = "YES">
   </LaunchAction>
</Scheme>
'''


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def discover_ios_devices() -> Dict[str, Any]:
    """Pair `xcrun devicectl` CoreDevice IDs with `xcrun xctrace` Xcode UDIDs and list simulators."""
    connected_core: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp:
        jpath = Path(tmp) / "devices.json"
        r = subprocess.run(["xcrun", "devicectl", "list", "devices", "--json-output", str(jpath)], capture_output=True, text=True, timeout=15)
        if r.returncode == 0 and jpath.is_file():
            try:
                data = json.loads(jpath.read_text(encoding="utf-8"))
                for dev in ((data.get("result") or {}).get("devices") or []):
                    conn = dev.get("connectionProperties") or {}
                    dp = dev.get("deviceProperties") or {}
                    hp = dev.get("hardwareProperties") or {}
                    if conn.get("tunnelState") == "connected" or conn.get("pairingState") == "paired":
                        state = "connected" if conn.get("tunnelState") == "connected" else "unavailable"
                        if state == "connected":
                            connected_core.append({
                                "name": dp.get("name"),
                                "core_id": dev.get("identifier"),
                                "udid": hp.get("udid"),
                                "os_version": dp.get("osVersionNumber"),
                                "model": hp.get("marketingName") or hp.get("productType"),
                                "transport": conn.get("transportType"),
                            })
            except Exception:
                pass

    # Discover available iOS simulators (never recommend generic "Any iOS Simulator Device" for tests)
    simulators: List[Dict[str, str]] = []
    sim_res = subprocess.run(["xcrun", "simctl", "list", "devices", "available", "--json"], capture_output=True, text=True, timeout=10)
    if sim_res.returncode == 0:
        try:
            sdata = json.loads(sim_res.stdout)
            for runtime, dlist in (sdata.get("devices") or {}).items():
                if "iOS" not in runtime:
                    continue
                for d in dlist:
                    if d.get("isAvailable"):
                        simulators.append({
                            "name": d.get("name", ""),
                            "udid": d.get("udid", ""),
                            "state": d.get("state", ""),
                            "runtime": runtime.split(".")[-1],
                        })
        except Exception:
            pass
    simulators.sort(key=lambda x: (0 if x["state"] == "Booted" else 1, 0 if "iPhone" in x["name"] else 1, x["name"]))
    return {"connected_physical": connected_core, "recommended_simulators": simulators[:8]}


def preflight_ios_worktree(
    project_dir: Path,
    *,
    reference_dir: Optional[Path] = None,
    fix_pods: bool = False,
) -> Dict[str, Any]:
    project_dir = project_dir.expanduser().resolve()
    errors: List[str] = []
    warnings: List[str] = []
    actions: List[str] = []

    if not project_dir.is_dir():
        return {"ok": False, "errors": [f"iOS project dir not found: {project_dir}"]}

    flutter_mod = project_dir.parent / "flutter_module"
    flutter_ok = flutter_mod.exists() and (flutter_mod / "pubspec.yaml").is_file()
    if not flutter_ok:
        errors.append(
            f"Missing sibling ../flutter_module at {flutter_mod}; Flutter headers/plugins will fail to compile. "
            "Use Orca new-child worktree under ~/orca/workspaces/xthelper_ios/ or combo_workspace.py."
        )

    podfile_lock = project_dir / "Podfile.lock"
    pods_dir = project_dir / "Pods"
    manifest_lock = pods_dir / "Manifest.lock"
    pods_synced = (
        pods_dir.is_dir()
        and podfile_lock.is_file()
        and manifest_lock.is_file()
        and _sha256_file(podfile_lock) == _sha256_file(manifest_lock)
    )

    if not pods_synced and podfile_lock.is_file():
        if fix_pods:
            ref = (reference_dir or Path("/Users/hello/source/copy_entry/xthelper_ios")).expanduser().resolve()
            ref_pods = ref / "Pods"
            ref_lock = ref / "Podfile.lock"
            if ref_pods.is_dir() and ref_lock.is_file() and _sha256_file(ref_lock) == _sha256_file(podfile_lock):
                if pods_dir.exists():
                    shutil.rmtree(pods_dir)
                subprocess.run(["cp", "-a", str(ref_pods), str(pods_dir)], check=True, timeout=120)
                actions.append(f"Fast-copied matching Pods/ from {ref_pods} (Podfile.lock SHA-256 identical).")
                pods_synced = True
            else:
                pod_bin = shutil.which("pod")
                if not pod_bin:
                    errors.append("Pods/ missing or out of sync, and `pod` binary not found on PATH.")
                else:
                    r = subprocess.run([pod_bin, "install", "--no-repo-update"], cwd=str(project_dir), capture_output=True, text=True, timeout=300)
                    if r.returncode == 0:
                        actions.append("Ran `pod install --no-repo-update` successfully.")
                        pods_synced = True
                    else:
                        errors.append(f"`pod install --no-repo-update` failed: {(r.stderr or r.stdout)[-300:]}")
        else:
            errors.append(
                f"Pods/ is missing or out of sync with Podfile.lock in {project_dir}. "
                "Re-run with `--fix-pods` to fast-copy matching Pods/ or run pod install."
            )

    # Check gitignored `.flutter-sdk` symlink referenced by Pods/Pods.xcodeproj FRAMEWORK_SEARCH_PATHS
    ref = (reference_dir or Path("/Users/hello/source/copy_entry/xthelper_ios")).expanduser().resolve()
    sdk_link = project_dir / ".flutter-sdk"
    ref_sdk = ref / ".flutter-sdk"
    pods_refs_flutter_sdk = False
    for probe in (project_dir / "Pods" / "Pods.xcodeproj" / "project.pbxproj", project_dir / "Podfile"):
        if probe.is_file():
            try:
                if ".flutter-sdk" in probe.read_text(encoding="utf-8", errors="ignore"):
                    pods_refs_flutter_sdk = True
                    break
            except OSError:
                pass
    needs_flutter_sdk = (
        pods_refs_flutter_sdk
        or sdk_link.is_symlink()
        or (reference_dir is not None and (ref_sdk.exists() or ref_sdk.is_symlink()))
    )
    flutter_sdk_ok = True
    if needs_flutter_sdk:
        if not (sdk_link.exists() and sdk_link.is_dir()):
            ref_target: Optional[Path] = None
            if ref_sdk.exists() or ref_sdk.is_symlink():
                try:
                    resolved = ref_sdk.resolve()
                    if resolved.is_dir():
                        ref_target = resolved
                except OSError:
                    ref_target = None
            if fix_pods and ref_target is not None:
                if sdk_link.is_symlink():
                    sdk_link.unlink(missing_ok=True)
                if not sdk_link.exists():
                    sdk_link.symlink_to(ref_target)
                    actions.append(f"Created gitignored .flutter-sdk symlink -> {ref_target} (from {ref_sdk}).")
            flutter_sdk_ok = sdk_link.exists() and sdk_link.is_dir()
            if not flutter_sdk_ok:
                errors.append(
                    f"Missing or broken .flutter-sdk symlink at {sdk_link} "
                    "(referenced by Pods FRAMEWORK_SEARCH_PATHS for Flutter.xcframework). "
                    "Re-run with `--fix-pods` (with valid reference dir) or symlink `.flutter-sdk` to the local Flutter SDK."
                )

    # Check Flutter .ios/Flutter & .ios/.symlinks/plugins artifacts if flutter_module exists
    flutter_symlinks_ok = True
    broken_flutter_symlinks: List[str] = []
    if flutter_ok:
        ios_flutter_dir = flutter_mod / ".ios" / "Flutter"
        gen_xcconfig = ios_flutter_dir / "Generated.xcconfig"
        podhelper = ios_flutter_dir / "podhelper.rb"
        symlinks_plugins = flutter_mod / ".ios" / ".symlinks" / "plugins"
        if not ios_flutter_dir.is_dir() or not gen_xcconfig.is_file() or not podhelper.is_file():
            flutter_symlinks_ok = False
            errors.append(
                f"Missing generated Flutter iOS config under {ios_flutter_dir} "
                f"(Generated.xcconfig/podhelper.rb). Run `flutter pub get` in {flutter_mod} before xcodebuild."
            )
        if not symlinks_plugins.is_dir():
            flutter_symlinks_ok = False
            errors.append(
                f"Missing Flutter iOS plugin symlinks dir at {symlinks_plugins} "
                f"(causes Pods targets like sqflite_darwin to fail with 'Flutter/Flutter.h' or header not found). "
                f"Run `flutter pub get` in {flutter_mod} before xcodebuild."
            )
        else:
            for entry in sorted(symlinks_plugins.iterdir()):
                if entry.is_symlink() and not entry.exists():
                    broken_flutter_symlinks.append(entry.name)
            if broken_flutter_symlinks:
                flutter_symlinks_ok = False
                errors.append(
                    f"Broken Flutter plugin symlink(s) under {symlinks_plugins}: {', '.join(broken_flutter_symlinks[:8])}. "
                    f"Run `flutter pub get` in {flutter_mod} to regenerate .ios/.symlinks/plugins."
                )

    devs = discover_ios_devices()
    return {
        "ok": not errors,
        "project_dir": str(project_dir),
        "flutter_module_ok": flutter_ok,
        "flutter_sdk_ok": flutter_sdk_ok,
        "flutter_symlinks_ok": flutter_symlinks_ok,
        "broken_flutter_symlinks": broken_flutter_symlinks,
        "pods_synced": pods_synced,
        "actions": actions,
        "errors": errors,
        "warnings": warnings,
        "connected_physical": devs["connected_physical"],
        "recommended_simulator": devs["recommended_simulators"][0] if devs["recommended_simulators"] else None,
    }


def write_runner_project(runner_dir: Path, team_id: str, bundle_id: str, overwrite_custom: bool = False) -> Path:
    runner_dir = runner_dir.expanduser().resolve()
    src_dir = runner_dir / "DeviceQARunnerUITests"
    xcodeproj = runner_dir / "DeviceQARunner.xcodeproj"
    schemes_dir = xcodeproj / "xcshareddata" / "xcschemes"
    src_dir.mkdir(parents=True, exist_ok=True)
    schemes_dir.mkdir(parents=True, exist_ok=True)

    (src_dir / "PlanDrivenQATests.swift").write_text(PLAN_DRIVEN_SWIFT, encoding="utf-8")
    custom_file = src_dir / "CustomQATests.swift"
    if overwrite_custom or not custom_file.is_file():
        custom_file.write_text(CUSTOM_SWIFT, encoding="utf-8")
    (xcodeproj / "project.pbxproj").write_text(_render_pbxproj(team_id, bundle_id), encoding="utf-8")
    (schemes_dir / f"{DEFAULT_SCHEME}.xcscheme").write_text(_render_scheme(), encoding="utf-8")
    return xcodeproj


SUPPORTED_PLAN_ACTIONS = {
    "launch",
    "activate",
    "terminate",
    "wait",
    "screenshot",
    "dump_tree",
    "tap_norm",
    "swipe_norm",
    "wait_element",
    "assert_exists",
    "assert_not_exists",
    "tap_element",
    "type_text",
}
_SELECTOR_KEYS = ("identifier", "label", "labelContains", "elementType")


def normalize_and_validate_plan(plan_obj: Any) -> Dict[str, Any]:
    """Validate QA plan JSON before invoking xcodebuild and normalize common aliases like `tap`."""
    if not isinstance(plan_obj, dict):
        raise ValueError("Plan JSON must be an object with a `steps` array.")
    raw_steps = plan_obj.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError("Plan JSON `steps` must be a non-empty array.")

    norm_steps: List[Dict[str, Any]] = []
    for idx, raw_step in enumerate(raw_steps, start=1):
        if not isinstance(raw_step, dict):
            raise ValueError(f"Step #{idx} must be a JSON object.")
        step = dict(raw_step)
        action = step.get("action")
        if not isinstance(action, str) or not action.strip():
            raise ValueError(f"Step #{idx} missing string `action`.")
        action = action.strip()

        has_selector = any(step.get(k) not in (None, "") for k in _SELECTOR_KEYS)
        if action == "tap":
            if step.get("x") is not None and step.get("y") is not None and not has_selector:
                action = "tap_norm"
            elif has_selector:
                action = "tap_element"
            else:
                raise ValueError(
                    f"Step #{idx} (`tap`): provide either normalized `x`/`y` or an element selector ({', '.join(_SELECTOR_KEYS)})."
                )
            step["action"] = action

        if action not in SUPPORTED_PLAN_ACTIONS:
            allowed = ", ".join(sorted(SUPPORTED_PLAN_ACTIONS))
            raise ValueError(f"Step #{idx}: unsupported action {action!r}. Supported actions: {allowed}.")

        if action == "tap_norm":
            for coord_k in ("x", "y"):
                val = step.get(coord_k)
                if not isinstance(val, (int, float)) or isinstance(val, bool) or not (0.0 <= float(val) <= 1.0):
                    raise ValueError(f"Step #{idx} (`tap_norm`): `{coord_k}` must be a number in [0, 1].")
        elif action == "swipe_norm":
            for coord_k in ("x1", "y1", "x2", "y2"):
                val = step.get(coord_k)
                if not isinstance(val, (int, float)) or isinstance(val, bool) or not (0.0 <= float(val) <= 1.0):
                    raise ValueError(f"Step #{idx} (`swipe_norm`): `{coord_k}` must be a number in [0, 1].")
        elif action in {"tap_element", "wait_element", "assert_exists", "assert_not_exists"}:
            if not has_selector:
                raise ValueError(
                    f"Step #{idx} (`{action}`): requires at least one selector ({', '.join(_SELECTOR_KEYS)})."
                )
        elif action == "type_text":
            if step.get("text") is None and not step.get("secretRef"):
                raise ValueError(f"Step #{idx} (`type_text`): requires `text` or `secretRef`.")

        norm_steps.append(step)

    normalized = dict(plan_obj)
    normalized["steps"] = norm_steps
    return normalized


def find_cached_xctestrun(runner_dir: Path) -> Optional[Path]:
    products = runner_dir / "DerivedData" / "Build" / "Products"
    if not products.is_dir():
        return None
    matches = sorted(
        (
            p for p in products.glob("*.xctestrun")
            if p.is_file() and not p.name.startswith(".") and ".qa-run-" not in p.name
        ),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return matches[0] if matches else None


def cleanup_stale_temp_xctestruns(products_dir: Path, *, max_age_seconds: float = 3600.0) -> int:
    """Remove orphaned `.qa-run-*.xctestrun` temp plists older than `max_age_seconds`."""
    if not products_dir.is_dir():
        return 0
    import time as _time

    cutoff = _time.time() - max(0.0, max_age_seconds)
    removed = 0
    for p in products_dir.glob(".qa-run-*.xctestrun"):
        try:
            if p.is_file() and p.stat().st_mtime <= cutoff:
                p.unlink(missing_ok=True)
                removed += 1
        except OSError:
            pass
    return removed


def build_runner_for_testing(runner_dir: Path, udid: str) -> Tuple[bool, Optional[Path], str]:
    xcodeproj = runner_dir / "DeviceQARunner.xcodeproj"
    derived = runner_dir / "DerivedData"
    log_path = runner_dir / "runner-build.log"
    cmd = [
        "xcodebuild",
        "-project", str(xcodeproj),
        "-scheme", DEFAULT_SCHEME,
        "-configuration", "Debug",
        "-destination", f"platform=iOS,id={udid}",
        "-derivedDataPath", str(derived),
        "-allowProvisioningUpdates",
        "build-for-testing",
    ]
    res = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
    log_path.write_text(res.stdout + "\n" + res.stderr, encoding="utf-8")
    if res.returncode != 0:
        tail = "\n".join((res.stdout + "\n" + res.stderr).splitlines()[-35:])
        return False, None, tail
    xct = find_cached_xctestrun(runner_dir)
    if not xct:
        return False, None, "build-for-testing exited 0 but no .xctestrun produced."
    return True, xct, str(log_path)


def _inject_env_into_xctestrun(orig_xctestrun: Path, env_vars: Dict[str, str], dst_path: Path) -> None:
    with orig_xctestrun.open("rb") as fh:
        pl = plistlib.load(fh)

    def _patch_target(target_dict: Dict[str, Any]) -> None:
        ev = target_dict.get("EnvironmentVariables")
        if not isinstance(ev, dict):
            ev = {}
            target_dict["EnvironmentVariables"] = ev
        for k, v in env_vars.items():
            ev[k] = v

    # Format v2 (Xcode 13+): TestConfigurations -> TestTargets
    if isinstance(pl.get("TestConfigurations"), list):
        for cfg in pl["TestConfigurations"]:
            for t in (cfg.get("TestTargets") or []):
                if isinstance(t, dict):
                    _patch_target(t)
    # Format v1 fallback: top-level target dicts
    for k, v in pl.items():
        if isinstance(v, dict) and ("TestBundlePath" in v or "TestHostPath" in v):
            _patch_target(v)

    with os.fdopen(os.open(dst_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as fh:
        plistlib.dump(pl, fh)


VIDEO_ATTACHMENT_EXTENSIONS = {".mp4", ".mov", ".m4v"}


def build_test_without_building_cmd(
    *,
    xctestrun: Path,
    udid: str,
    runner_dir: Path,
    xcresult: Path,
    only_test: str,
) -> List[str]:
    """Build `xcodebuild test-without-building` pinned to the permanent runner DerivedData.

    Omitting `-derivedDataPath` causes Xcode to hash each ephemeral `.qa-run-<uuid>.xctestrun`
    filename into a brand-new `~/Library/Developer/Xcode/DerivedData/DeviceQARunner-<hash>`
    folder on every invocation.
    """
    return [
        "xcodebuild", "test-without-building",
        "-xctestrun", str(xctestrun),
        "-destination", f"platform=iOS,id={udid}",
        "-derivedDataPath", str(runner_dir / "DerivedData"),
        "-parallel-testing-enabled", "NO",
        "-resultBundlePath", str(xcresult),
        f"-only-testing:{only_test}",
    ]


def _export_xcresult_named(
    xcresult_path: Path,
    out_dir: Path,
    *,
    export_videos: bool = False,
) -> Dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    summary_path = out_dir / "device-test-summary.json"
    sres = subprocess.run(
        ["xcrun", "xcresulttool", "get", "test-results", "summary", "--path", str(xcresult_path)],
        capture_output=True, text=True, timeout=30,
    )
    summary_obj: Dict[str, Any] = {}
    if sres.returncode == 0 and sres.stdout.strip():
        summary_path.write_text(sres.stdout, encoding="utf-8")
        try:
            summary_obj = json.loads(sres.stdout)
        except Exception:
            pass

    exported_files: List[str] = []
    skipped_videos: List[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        raw_att = Path(tmp) / "attachments"
        eres = subprocess.run(
            ["xcrun", "xcresulttool", "export", "attachments", "--path", str(xcresult_path), "--output-path", str(raw_att)],
            capture_output=True, text=True, timeout=60,
        )
        manifest = raw_att / "manifest.json"
        if eres.returncode == 0 and manifest.is_file():
            try:
                mdata = json.loads(manifest.read_text(encoding="utf-8"))
                used_names: Dict[str, int] = {}
                for entry in (mdata if isinstance(mdata, list) else []):
                    for att in (entry.get("attachments") or []):
                        exp_name = att.get("exportedFileName")
                        suggested = att.get("suggestedHumanReadableName") or exp_name or "attachment"
                        if not exp_name or not (raw_att / exp_name).is_file():
                            continue
                        ext = (Path(exp_name).suffix or Path(suggested).suffix or ".bin").lower()
                        if not export_videos and ext in VIDEO_ATTACHMENT_EXTENSIONS:
                            skipped_videos.append(suggested)
                            continue
                        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(suggested).stem).strip("_") or "shot"
                        # Strip xcode auto-suffixes like `_0_<UUID>`
                        stem = re.sub(r"_\d+_[0-9A-Fa-f-]{36}$", "", stem)
                        cnt = used_names.get(stem, 0)
                        used_names[stem] = cnt + 1
                        final_name = f"{stem}{ext}" if cnt == 0 else f"{stem}_{cnt}{ext}"
                        shutil.copy2(raw_att / exp_name, out_dir / final_name)
                        exported_files.append(str(out_dir / final_name))
            except Exception:
                pass
    return {"summary": summary_obj, "exported_files": exported_files, "skipped_videos": skipped_videos}


def _read_keychain_spec(spec: str) -> str:
    if ":" not in spec:
        raise ValueError("Keychain spec must be '<service>:<account>'.")
    svc, acct = spec.split(":", 1)
    r = subprocess.run(["security", "find-generic-password", "-s", svc, "-a", acct, "-w"], capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        raise RuntimeError(f"Keychain lookup failed for {svc}:{acct}")
    return r.stdout.rstrip("\r\n")


def _resolve_target_device(explicit_udid: Optional[str], explicit_core_id: Optional[str]) -> Tuple[str, Optional[str]]:
    if explicit_udid:
        return explicit_udid.strip(), explicit_core_id
    devs = discover_ios_devices()["connected_physical"]
    if len(devs) == 1 and devs[0].get("udid"):
        return str(devs[0]["udid"]), explicit_core_id or devs[0].get("core_id")
    if not devs:
        raise RuntimeError("No connected physical iPhone found via `xcrun devicectl list devices`.")
    raise RuntimeError(f"Multiple connected iPhones found; pass --udid explicitly: {[d.get('udid') for d in devs]}")


def select_existing_simulator(
    simulators: List[Dict[str, str]],
    *,
    device_hint: Optional[str] = None,
    os_major: Optional[str] = None,
) -> Optional[Dict[str, str]]:
    """Pick an existing available iOS simulator for reuse (NEVER create a duplicate simulator)."""
    candidates = list(simulators)
    if os_major:
        major_token = f"iOS-{os_major.strip()}-"
        by_os = [s for s in candidates if major_token in s.get("runtime", "")]
        if by_os:
            candidates = by_os
    if device_hint:
        hint_low = device_hint.strip().lower()
        exact = [s for s in candidates if s.get("name", "").lower() == hint_low]
        sub = [s for s in candidates if hint_low in s.get("name", "").lower()]
        if exact:
            candidates = exact
        elif sub:
            candidates = sub
    if not candidates:
        return None
    # Prefer already-Booted -> iPhone over iPad -> newer runtime -> stable name
    candidates.sort(key=lambda x: (
        0 if x.get("state") == "Booted" else 1,
        0 if "iphone" in x.get("name", "").lower() else 1,
        x.get("name", ""),
    ))
    return candidates[0]


def _dir_size_mb(path: Path) -> float:
    if not path.is_dir():
        return 0.0
    total = 0
    for root, _, files in os.walk(path, followlinks=False):
        for fn in files:
            try:
                total += (Path(root) / fn).lstat().st_size
            except OSError:
                pass
    return round(total / (1024 * 1024), 2)


def cmd_sim_reuse(args: argparse.Namespace) -> int:
    devs = discover_ios_devices()
    sims = devs["recommended_simulators"]
    # discover_ios_devices slices to 8; fetch full available list for accurate matching
    sim_res = subprocess.run(
        ["xcrun", "simctl", "list", "devices", "available", "--json"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
    )
    all_sims: List[Dict[str, str]] = []
    if sim_res.returncode == 0:
        try:
            sdata = json.loads(sim_res.stdout)
            for runtime, dlist in (sdata.get("devices") or {}).items():
                if "iOS" not in runtime:
                    continue
                for d in dlist:
                    if d.get("isAvailable"):
                        all_sims.append({
                            "name": d.get("name", ""),
                            "udid": d.get("udid", ""),
                            "state": d.get("state", ""),
                            "runtime": runtime.split(".")[-1],
                        })
        except Exception:
            all_sims = sims
    else:
        all_sims = sims

    chosen = select_existing_simulator(all_sims, device_hint=args.device_hint, os_major=args.os_major)
    if not chosen:
        print(json.dumps({"event": "ios_sim_reuse", "ok": False, "error": "no_existing_simulator_found"}, ensure_ascii=False))
        return 1
    run_id = args.run_id or "shared"
    canonical_dd = f"/tmp/rd-scratch/{run_id}/ios-dd"
    print(json.dumps({
        "event": "ios_sim_reuse",
        "ok": True,
        "simulator": chosen,
        "destination": f"platform=iOS Simulator,id={chosen['udid']}",
        "canonical_derived_data": canonical_dd,
        "recommended_xcodebuild_flags": [
            "-destination", f"platform=iOS Simulator,id={chosen['udid']}",
            "-derivedDataPath", canonical_dd,
            "-parallel-testing-enabled", "NO",
            "-maximum-concurrent-test-simulator-destinations", "1",
        ],
        "policy": "Reuse this existing simulator; NEVER call `xcrun simctl create` and NEVER omit `-parallel-testing-enabled NO -maximum-concurrent-test-simulator-destinations 1`.",
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_sim_clean(args: argparse.Namespace) -> int:
    actions: List[str] = []
    if args.udid and args.uninstall_bundle:
        r = subprocess.run(
            ["xcrun", "simctl", "uninstall", args.udid, args.uninstall_bundle],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
        )
        actions.append(f"uninstall {args.uninstall_bundle} on {args.udid}: rc={r.returncode}")
    if args.udid and args.shutdown:
        r = subprocess.run(
            ["xcrun", "simctl", "shutdown", args.udid],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
        )
        actions.append(f"shutdown {args.udid}: rc={r.returncode}")
    if args.delete_unavailable:
        r = subprocess.run(
            ["xcrun", "simctl", "delete", "unavailable"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
        )
        actions.append(f"delete unavailable simulators: rc={r.returncode}")

    xctest_dir = Path.home() / "Library" / "Developer" / "XCTestDevices"
    xctest_mb = _dir_size_mb(xctest_dir)
    if args.clean_xctest_clones and xctest_dir.is_dir():
        removed = 0
        for child in list(xctest_dir.iterdir()):
            if child.name.startswith("."):
                continue
            try:
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
        actions.append(f"removed {removed} XCTestDevices clone entries (was {xctest_mb} MB)")
        xctest_mb = _dir_size_mb(xctest_dir)

    print(json.dumps({
        "event": "ios_sim_clean",
        "ok": True,
        "actions": actions,
        "xctest_devices_mb": xctest_mb,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_devices(_args: argparse.Namespace) -> int:
    print(json.dumps({"event": "ios_devices", **discover_ios_devices()}, ensure_ascii=False, indent=2))
    return 0


def cmd_preflight_worktree(args: argparse.Namespace) -> int:
    res = preflight_ios_worktree(
        Path(args.project_dir),
        reference_dir=Path(args.reference_dir) if args.reference_dir else None,
        fix_pods=args.fix_pods,
    )
    print(json.dumps({"event": "ios_preflight_worktree", **res}, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_init_runner(args: argparse.Namespace) -> int:
    runner_dir = Path(args.runner_dir).expanduser().resolve()
    xcodeproj = write_runner_project(runner_dir, args.team, args.runner_bundle_id, overwrite_custom=args.reset_custom)
    if args.no_build:
        print(json.dumps({"event": "ios_init_runner", "ok": True, "runner_dir": str(runner_dir), "xcodeproj": str(xcodeproj), "built": False}, ensure_ascii=False, indent=2))
        return 0
    udid, core_id = _resolve_target_device(args.udid, None)
    ok, xct, detail = build_runner_for_testing(runner_dir, udid)
    print(json.dumps({
        "event": "ios_init_runner",
        "ok": ok,
        "runner_dir": str(runner_dir),
        "xcodeproj": str(xcodeproj),
        "udid": udid,
        "core_id": core_id,
        "xctestrun": str(xct) if xct else None,
        "detail": detail,
    }, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def cmd_run(args: argparse.Namespace) -> int:
    runner_dir = Path(args.runner_dir).expanduser().resolve()
    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    udid, core_id = _resolve_target_device(args.udid, args.core_id)

    xct = find_cached_xctestrun(runner_dir)
    if args.rebuild or not xct or not (runner_dir / "DeviceQARunner.xcodeproj").is_dir():
        if not (runner_dir / "DeviceQARunner.xcodeproj").is_dir():
            write_runner_project(runner_dir, args.team, args.runner_bundle_id)
        ok_b, xct, b_detail = build_runner_for_testing(runner_dir, udid)
        if not ok_b or not xct:
            print(json.dumps({"event": "ios_run", "ok": False, "error": "runner_build_failed", "detail": b_detail}, ensure_ascii=False, indent=2))
            return 1

    env_vars: Dict[str, str] = {}
    if args.plan:
        plan_bytes = Path(args.plan).expanduser().read_bytes()
        # Validate and normalize JSON before invoking xcodebuild (0ms fast-fail before holding device)
        plan_obj = normalize_and_validate_plan(json.loads(plan_bytes.decode("utf-8")))
        norm_bytes = json.dumps(plan_obj, ensure_ascii=False).encode("utf-8")
        env_vars["QA_PLAN_B64"] = base64.b64encode(norm_bytes).decode("ascii")
        only_test = f"{DEFAULT_SCHEME}/PlanDrivenQATests/testRunPlan"
    elif args.only_testing:
        only_test = args.only_testing
    else:
        raise ValueError("Pass either --plan <plan.json> or --only-testing <TestTarget/Class/method>.")

    if args.secret1_keychain:
        env_vars["QA_SECRET_1"] = _read_keychain_spec(args.secret1_keychain)
    if args.secret2_keychain:
        env_vars["QA_SECRET_2"] = _read_keychain_spec(args.secret2_keychain)

    cleanup_stale_temp_xctestruns(xct.parent)
    run_id = uuid4().hex[:8]
    # Keep ephemeral .xctestrun inside xct.parent so `__TESTROOT__` resolves to Build/Products!
    temp_xct = xct.parent / f".qa-run-{run_id}.xctestrun"
    xcresult_dir = Path(args.xcresult_dir).expanduser().resolve() if args.xcresult_dir else None
    keep_xcresult = bool(args.keep_xcresult or xcresult_dir is not None)
    warnings: List[str] = []
    if xcresult_dir is not None:
        xcresult_dir.mkdir(parents=True, exist_ok=True)
    elif args.keep_xcresult and "evidence" in out_dir.parts:
        warnings.append(
            "Raw .xcresult saved inside evidence/; prefer --xcresult-dir /tmp/rd-scratch/<run_id>/xcresult to avoid bloating evidence/."
        )
    try:
        _inject_env_into_xctestrun(xct, env_vars, temp_xct)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            if xcresult_dir is not None:
                xcresult = xcresult_dir / f"ios-qa-{run_id}.xcresult"
            elif args.keep_xcresult:
                xcresult = out_dir / f"ios-qa-{run_id}.xcresult"
            else:
                xcresult = tmp_dir / f"ios-qa-{run_id}.xcresult"
            log_path = out_dir / "ios-runner-exec.log"

            cmd = build_test_without_building_cmd(
                xctestrun=temp_xct,
                udid=udid,
                runner_dir=runner_dir,
                xcresult=xcresult,
                only_test=only_test,
            )
            res = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=args.timeout)
            log_path.write_text(res.stdout + "\n" + res.stderr, encoding="utf-8")

            exported = (
                _export_xcresult_named(xcresult, out_dir, export_videos=args.export_videos)
                if xcresult.exists()
                else {"summary": {}, "exported_files": [], "skipped_videos": []}
            )

            restore_rc = None
            if args.restore_relaunch and core_id:
                r_launch = subprocess.run(
                    ["xcrun", "devicectl", "device", "process", "launch", "--device", core_id, "--terminate-existing", args.bundle_id],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
                )
                restore_rc = r_launch.returncode
    finally:
        temp_xct.unlink(missing_ok=True)

    summary = exported.get("summary") or {}
    passed = summary.get("passedTests", 0)
    failed = summary.get("failedTests", 0)
    ok = (res.returncode == 0) and (failed == 0) and (passed > 0)
    print(json.dumps({
        "event": "ios_run",
        "ok": ok,
        "exit_code": res.returncode,
        "udid": udid,
        "only_testing": only_test,
        "passed_tests": passed,
        "failed_tests": failed,
        "exported_files": exported.get("exported_files") or [],
        "skipped_videos": exported.get("skipped_videos") or [],
        "restore_relaunch_rc": restore_rc,
        "log_path": str(log_path),
        "xcresult_kept": str(xcresult) if keep_xcresult else None,
        "warnings": warnings,
    }, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Permanent iOS DeviceQARunner & worktree preflight helper.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("devices", help="List connected physical iPhones (CoreDevice ID + UDID) and simulators.")

    p_sim_reuse = sub.add_parser("sim-reuse", help="Pick an existing iOS simulator & anti-clone flags (never creates new VMs).")
    p_sim_reuse.add_argument("--device-hint", default=None, help="Preferred simulator name substring (e.g. 'iPhone 17').")
    p_sim_reuse.add_argument("--os-major", default=None, help="Preferred iOS major version (e.g. 26 or 16).")
    p_sim_reuse.add_argument("--run-id", default=None, help="Delivery run_id to compute single canonical DerivedData path.")

    p_sim_clean = sub.add_parser("sim-clean", help="Clean test app/shutdown reused simulator & audit XCTestDevices clones.")
    p_sim_clean.add_argument("--udid", default=None, help="Reused simulator UDID.")
    p_sim_clean.add_argument("--uninstall-bundle", default=None, help="Optional bundle ID to uninstall after QA.")
    p_sim_clean.add_argument("--shutdown", action="store_true", help="Shutdown the simulator after cleaning.")
    p_sim_clean.add_argument("--delete-unavailable", action="store_true", help="Run `xcrun simctl delete unavailable`.")
    p_sim_clean.add_argument("--clean-xctest-clones", action="store_true", help="Delete stray simulator clones in ~/Library/Developer/XCTestDevices.")

    p_pre = sub.add_parser("preflight-worktree", help="Check/fix Pods/ and ../flutter_module in an iOS worktree.")
    p_pre.add_argument("--project-dir", required=True)
    p_pre.add_argument("--reference-dir", default="/Users/hello/source/copy_entry/xthelper_ios")
    p_pre.add_argument("--fix-pods", action="store_true", help="Copy matching Pods/ from reference dir or run pod install.")

    p_init = sub.add_parser("init-runner", help="Create/refresh & pre-build the permanent signed DeviceQARunner.")
    p_init.add_argument("--runner-dir", default=str(DEFAULT_RUNNER_DIR))
    p_init.add_argument("--team", default=DEFAULT_TEAM_ID)
    p_init.add_argument("--runner-bundle-id", default=DEFAULT_RUNNER_BUNDLE_ID)
    p_init.add_argument("--udid", default=None)
    p_init.add_argument("--no-build", action="store_true")
    p_init.add_argument("--reset-custom", action="store_true")

    p_run = sub.add_parser("run", help="Run a JSON QA plan (or custom XCUITest) via cached test-without-building.")
    p_run.add_argument("--runner-dir", default=str(DEFAULT_RUNNER_DIR))
    p_run.add_argument("--team", default=DEFAULT_TEAM_ID)
    p_run.add_argument("--runner-bundle-id", default=DEFAULT_RUNNER_BUNDLE_ID)
    p_run.add_argument("--bundle-id", default=DEFAULT_TARGET_APP_ID, help="Target app bundle ID for --restore-relaunch.")
    p_run.add_argument("--plan", default=None, help="Path to JSON QA action plan.")
    p_run.add_argument("--only-testing", default=None, help="Custom test identifier (e.g. DeviceQARunnerUITests/CustomQATests/testPing).")
    p_run.add_argument("--out-dir", required=True, help="Output directory for named PNG/TXT attachments and summary JSON.")
    p_run.add_argument("--udid", default=None)
    p_run.add_argument("--core-id", default=None)
    p_run.add_argument("--secret1-keychain", default=None, help="Optional '<service>:<account>' injected as QA_SECRET_1.")
    p_run.add_argument("--secret2-keychain", default=None, help="Optional '<service>:<account>' injected as QA_SECRET_2.")
    p_run.add_argument("--rebuild", action="store_true", help="Force rebuild-for-testing before running.")
    p_run.add_argument("--keep-xcresult", action="store_true", help="Keep raw .xcresult bundle (deleted by default).")
    p_run.add_argument("--export-videos", action="store_true", help="Also export Xcode auto-recorded failure videos (.mp4/.mov); skipped by default to prevent evidence/ bloat.")
    p_run.add_argument("--xcresult-dir", default=None, help="Optional scratch directory for raw .xcresult (avoids placing .xcresult inside evidence/).")
    p_run.add_argument("--restore-relaunch", action="store_true", help="Relaunch target app normally after test finishes.")
    p_run.add_argument("--timeout", type=int, default=240)

    args = parser.parse_args(argv)
    try:
        if args.cmd == "devices":
            return cmd_devices(args)
        if args.cmd == "sim-reuse":
            return cmd_sim_reuse(args)
        if args.cmd == "sim-clean":
            return cmd_sim_clean(args)
        if args.cmd == "preflight-worktree":
            return cmd_preflight_worktree(args)
        if args.cmd == "init-runner":
            return cmd_init_runner(args)
        if args.cmd == "run":
            return cmd_run(args)
    except Exception as exc:
        print(json.dumps({"event": f"ios_{args.cmd}", "ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

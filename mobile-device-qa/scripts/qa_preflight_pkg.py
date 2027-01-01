#!/usr/bin/env python3
"""Pre-lock package preflight gate (`mobile-device-qa`).

Run BEFORE `device_lock.py acquire` to stop wasting physical device lock time on
missing, unsigned, corrupted, or wrong-package-name artifacts across Android, iOS,
and HarmonyOS.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_version_tuple(name: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", name)
    return tuple(int(n) for n in nums) if nums else (0,)


def _resolve_android_tool(name: str, sdk_root: Optional[Path] = None) -> Optional[str]:
    """Locate Android SDK tools even when non-interactive shells omit build-tools/platform-tools."""
    direct = shutil.which(name)
    if direct:
        return direct

    roots: List[Path] = []
    if sdk_root is not None:
        roots.append(sdk_root)
    for env_key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        env_val = os.environ.get(env_key)
        if env_val:
            roots.append(Path(env_val))
    home = Path.home()
    roots.extend([home / "Library/Android/sdk", home / "Android/Sdk"])

    seen = set()
    for root in roots:
        resolved = root.expanduser()
        if resolved in seen or not resolved.is_dir():
            continue
        seen.add(resolved)

        candidates: List[Path] = [
            resolved / "platform-tools" / name,
            resolved / "cmdline-tools" / "latest" / "bin" / name,
        ]
        build_tools = resolved / "build-tools"
        if build_tools.is_dir():
            versions = sorted(
                (p for p in build_tools.iterdir() if p.is_dir()),
                key=lambda p: _parse_version_tuple(p.name),
                reverse=True,
            )
            candidates.extend(p / name for p in versions)

        for cand in candidates:
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        if sdk_root is not None and resolved == sdk_root.expanduser():
            break
    return None


def _derive_package_family_prefix(pkg_name: str) -> str:
    """Derive a generic package prefix (e.g. com.liushuo.flowcard.redesign -> com.liushuo.flowcard)."""
    parts = [p for p in pkg_name.split(".") if p]
    if len(parts) >= 3:
        return ".".join(parts[:3])
    if len(parts) >= 2:
        return ".".join(parts[:2])
    return pkg_name


def check_android_apk(
    pkg_path: Path,
    *,
    expected_package: Optional[str] = None,
    serial: Optional[str] = None,
    sdk_root: Optional[Path] = None,
) -> Dict[str, Any]:
    errors: List[str] = []
    warnings: List[str] = []
    info: Dict[str, Any] = {"platform": "android", "path": str(pkg_path)}

    if not pkg_path.is_file():
        return {"ok": False, "errors": [f"APK not found: {pkg_path}"], **info}
    if "unsigned" in pkg_path.name.lower():
        errors.append(f"APK filename indicates unsigned artifact: {pkg_path.name}")
    info["size_mb"] = round(pkg_path.stat().st_size / (1024 * 1024), 2)
    info["sha256"] = _sha256_file(pkg_path)

    # Signature check via apksigner if available (PATH or Android SDK), else ZIP META-INF presence
    apksigner = _resolve_android_tool("apksigner", sdk_root=sdk_root)
    if apksigner:
        sig = subprocess.run([apksigner, "verify", "--verbose", str(pkg_path)], capture_output=True, text=True, timeout=30)
        info["signature_verified"] = sig.returncode == 0
        if sig.returncode != 0:
            errors.append(f"apksigner verify failed: {(sig.stderr or sig.stdout).strip()[:200]}")
    else:
        try:
            with zipfile.ZipFile(pkg_path) as zf:
                names = zf.namelist()
            has_sig = any(n.startswith("META-INF/") and n.endswith((".RSA", ".DSA", ".EC")) for n in names)
            info["signature_verified"] = has_sig
            if not has_sig:
                warnings.append("apksigner not found on PATH or Android SDK and no v1 META-INF signature found (verify v2/v3 signing).")
        except zipfile.BadZipFile:
            errors.append("Corrupted APK zip archive.")

    # Extract package id & version via apkanalyzer or aapt2 if installed
    pkg_name = version_name = version_code = None
    apkanalyzer = _resolve_android_tool("apkanalyzer", sdk_root=sdk_root)
    aapt2 = _resolve_android_tool("aapt2", sdk_root=sdk_root)
    if apkanalyzer:
        s = subprocess.run([apkanalyzer, "apk", "summary", str(pkg_path)], capture_output=True, text=True, timeout=20)
        if s.returncode == 0 and s.stdout.strip():
            parts = s.stdout.strip().split("\t")
            if len(parts) >= 3:
                pkg_name, version_code, version_name = parts[0], parts[1], parts[2]
    elif aapt2:
        s = subprocess.run([aapt2, "dump", "badging", str(pkg_path)], capture_output=True, text=True, timeout=20)
        m = re.search(r"package: name='([^']+)' versionCode='([^']*)' versionName='([^']*)'", s.stdout)
        if m:
            pkg_name, version_code, version_name = m.group(1), m.group(2), m.group(3)
    info.update({"package_name": pkg_name, "version_name": version_name, "version_code": version_code})

    if expected_package and pkg_name and pkg_name != expected_package:
        errors.append(f"Package mismatch: APK is {pkg_name!r}, expected {expected_package!r}.")

    # Check if connected Android device already has a related variant installed (session preservation & ROM install-prompt guard)
    adb = _resolve_android_tool("adb", sdk_root=sdk_root)
    if serial and pkg_name and adb:
        family_prefix = _derive_package_family_prefix(pkg_name)
        pm = subprocess.run([adb, "-s", serial, "shell", f"pm list packages {family_prefix}"], capture_output=True, text=True, timeout=10)
        installed = [ln.replace("package:", "").strip() for ln in pm.stdout.splitlines() if ln.startswith("package:")]
        info["device_installed_related"] = installed
        if "xteink" in family_prefix:
            info["device_installed_xteink"] = installed
        if installed and pkg_name not in installed:
            warnings.append(
                f"Target package {pkg_name!r} is NOT yet installed on {serial} (existing: {installed}); "
                "fresh install loses existing session and may trigger an interactive OEM (e.g. ColorOS) install-confirmation prompt when unattended — prefer in-place `install -r` with the same package & signing cert."
            )

    return {"ok": not errors, "errors": errors, "warnings": warnings, **info}


def _inspect_ios_app_bundle(
    app_dir: Path,
    *,
    info: Dict[str, Any],
    errors: List[str],
    warnings: List[str],
    expected_bundle_id: Optional[str] = None,
    device_udid: Optional[str] = None,
) -> Dict[str, Any]:
    plist_path = app_dir / "Info.plist"
    if not plist_path.is_file():
        errors.append(f"Missing Info.plist inside {app_dir.name}")
        return {"ok": False, "errors": errors, "warnings": warnings, **info}

    with plist_path.open("rb") as fh:
        pl = plistlib.load(fh)
    bundle_id = pl.get("CFBundleIdentifier")
    exe_name = pl.get("CFBundleExecutable")
    info["app_name"] = app_dir.name
    info["bundle_id"] = bundle_id
    info["version_name"] = pl.get("CFBundleShortVersionString")
    info["version_code"] = pl.get("CFBundleVersion")

    if expected_bundle_id and bundle_id != expected_bundle_id:
        errors.append(f"Bundle ID mismatch: .app is {bundle_id!r}, expected {expected_bundle_id!r}.")

    if exe_name and (app_dir / exe_name).is_file():
        info["executable_sha256"] = _sha256_file(app_dir / exe_name)
    else:
        errors.append(f"Missing CFBundleExecutable {exe_name!r} in .app bundle.")

    cs = subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app_dir)], capture_output=True, text=True, timeout=30)
    info["codesign_verified"] = cs.returncode == 0
    if cs.returncode != 0:
        errors.append(f"codesign verify failed: {(cs.stderr or cs.stdout).strip()[:200]}")

    prof = app_dir / "embedded.mobileprovision"
    if not prof.is_file():
        errors.append("Missing embedded.mobileprovision (cannot install onto physical iPhone).")
    else:
        cms = subprocess.run(["security", "cms", "-D", "-i", str(prof)], capture_output=True, timeout=10)
        if cms.returncode == 0:
            try:
                ppl = plistlib.loads(cms.stdout)
                devs = ppl.get("ProvisionedDevices") or []
                info["profile_name"] = ppl.get("Name")
                info["profile_expires"] = str(ppl.get("ExpirationDate"))[:19]
                if device_udid and devs and device_udid not in devs:
                    errors.append(f"Target iPhone UDID {device_udid} is NOT provisioned in embedded.mobileprovision.")
            except Exception as exc:
                warnings.append(f"Could not parse embedded.mobileprovision: {exc}")

    return {"ok": not errors, "errors": errors, "warnings": warnings, **info}


def check_ios_app(
    pkg_path: Path,
    *,
    expected_bundle_id: Optional[str] = None,
    device_udid: Optional[str] = None,
) -> Dict[str, Any]:
    errors: List[str] = []
    warnings: List[str] = []
    info: Dict[str, Any] = {"platform": "ios", "path": str(pkg_path)}

    if not pkg_path.exists():
        return {"ok": False, "errors": [f"iOS artifact not found: {pkg_path}"], **info}

    # Support both signed `.app` bundle directories and `.ipa` archives (auto-cleaned temp extraction).
    if pkg_path.is_file() and pkg_path.suffix.lower() == ".ipa":
        info["source_type"] = "ipa"
        info["size_mb"] = round(pkg_path.stat().st_size / (1024 * 1024), 2)
        info["ipa_sha256"] = _sha256_file(pkg_path)
        with tempfile.TemporaryDirectory(prefix="qa-preflight-ipa-") as tmp:
            tmp_dir = Path(tmp)
            ditto = shutil.which("ditto")
            extracted = False
            if ditto:
                res = subprocess.run([ditto, "-x", "-k", str(pkg_path), str(tmp_dir)], capture_output=True, text=True, timeout=60)
                if res.returncode == 0:
                    extracted = True
                else:
                    warnings.append(f"ditto extraction failed ({(res.stderr or res.stdout).strip()[:120]}); falling back to zipfile.")
            if not extracted:
                try:
                    with zipfile.ZipFile(pkg_path) as zf:
                        zf.extractall(tmp_dir)
                except zipfile.BadZipFile:
                    return {"ok": False, "errors": [f"Corrupted IPA zip archive: {pkg_path}"], "warnings": warnings, **info}
            payload_dir = tmp_dir / "Payload"
            apps = sorted(p for p in payload_dir.glob("*.app") if p.is_dir()) if payload_dir.is_dir() else []
            if not apps:
                return {"ok": False, "errors": [f"No Payload/*.app found inside IPA: {pkg_path}"], "warnings": warnings, **info}
            return _inspect_ios_app_bundle(
                apps[0],
                info=info,
                errors=errors,
                warnings=warnings,
                expected_bundle_id=expected_bundle_id,
                device_udid=device_udid,
            )

    if not pkg_path.is_dir() or pkg_path.suffix.lower() != ".app":
        return {"ok": False, "errors": [f"Expected signed .app bundle directory or .ipa archive, got: {pkg_path}"], **info}

    info["source_type"] = "app"
    return _inspect_ios_app_bundle(
        pkg_path,
        info=info,
        errors=errors,
        warnings=warnings,
        expected_bundle_id=expected_bundle_id,
        device_udid=device_udid,
    )


def check_ohos_hap(
    pkg_path: Path,
    *,
    expected_bundle_name: Optional[str] = None,
) -> Dict[str, Any]:
    errors: List[str] = []
    warnings: List[str] = []
    info: Dict[str, Any] = {"platform": "ohos", "path": str(pkg_path)}

    if not pkg_path.is_file():
        return {"ok": False, "errors": [f"HAP not found: {pkg_path}"], **info}
    if "unsigned" in pkg_path.name.lower():
        errors.append(f"Unsigned HAP cannot be installed on physical HarmonyOS device: {pkg_path.name}")
    info["size_mb"] = round(pkg_path.stat().st_size / (1024 * 1024), 2)
    info["sha256"] = _sha256_file(pkg_path)

    # Read module.json inside HAP zip
    bundle_name = version_name = version_code = None
    try:
        with zipfile.ZipFile(pkg_path) as zf:
            if "module.json" in zf.namelist():
                mj = json.loads(zf.read("module.json").decode("utf-8", errors="replace"))
                app = mj.get("app") if isinstance(mj.get("app"), dict) else {}
                bundle_name = app.get("bundleName")
                version_name = app.get("versionName")
                version_code = app.get("versionCode")
            else:
                warnings.append("module.json not found in HAP zip.")
    except zipfile.BadZipFile:
        errors.append("Corrupted HAP zip archive.")

    # Verify HAP binary has HarmonyOS v2/v3 signing block (appended after EOCD or via magic header)
    # Signed HarmonyOS HAP contains the PKCS7 / "hap sign block" signature structure or is verified by hap_sign_tool.
    raw_tail = b""
    try:
        size = pkg_path.stat().st_size
        with pkg_path.open("rb") as fh:
            fh.seek(max(0, size - min(size, 262144)))
            raw_tail = fh.read()
    except OSError:
        pass
    has_sig_marker = (b"OpenHarmony" in raw_tail or b"Huawei" in raw_tail or b"XTEINK" in raw_tail or b"hap-sign" in raw_tail)
    info["bundle_name"] = bundle_name
    info["version_name"] = version_name
    info["version_code"] = version_code
    info["signed_marker_detected"] = has_sig_marker
    if not has_sig_marker and "signed" not in pkg_path.name.lower():
        errors.append("HAP does not appear to contain a HarmonyOS signature block (missing signed marker & filename not signed).")

    if expected_bundle_name and bundle_name and bundle_name != expected_bundle_name:
        errors.append(f"Bundle mismatch: HAP is {bundle_name!r}, expected {expected_bundle_name!r}.")

    return {"ok": not errors, "errors": errors, "warnings": warnings, **info}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Pre-lock candidate package preflight gate (Android / iOS / HarmonyOS).")
    parser.add_argument("--platform", required=True, choices=("android", "ios", "ohos"))
    parser.add_argument("--pkg", required=True, help="Path to candidate .apk, .app, .ipa, or .hap.")
    parser.add_argument("--expected-id", default=None, help="Expected packageName / CFBundleIdentifier / bundleName.")
    parser.add_argument("--serial", default=None, help="Optional Android serial for existing-package login-session check.")
    parser.add_argument("--udid", default=None, help="Optional iOS device UDID to verify against embedded.mobileprovision.")
    args = parser.parse_args(argv)

    pkg_path = Path(args.pkg).expanduser().resolve()
    if args.platform == "android":
        res = check_android_apk(pkg_path, expected_package=args.expected_id, serial=args.serial)
    elif args.platform == "ios":
        res = check_ios_app(pkg_path, expected_bundle_id=args.expected_id, device_udid=args.udid)
    else:
        res = check_ohos_hap(pkg_path, expected_bundle_name=args.expected_id)

    print(json.dumps({"event": "qa_preflight_pkg", **res}, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())

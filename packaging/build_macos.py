"""构建 SwiftUI / AppKit 版和随包素材服务。"""

import argparse
import platform
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

from build_native import ROOT
from build_winui import build_service


def build(output, *, require_media=False):
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise SystemExit("请在 Apple Silicon Mac 上构建原生应用。")
    sdk = subprocess.check_output(["xcrun", "--sdk", "macosx", "--show-sdk-version"], text=True).strip()
    if int(sdk.split(".", 1)[0]) < 26:
        raise SystemExit("请选用带 macOS 26 SDK 或更新版本的 Xcode。")
    package = ROOT / "desktop/macos"
    scratch = ROOT / ".build/macos-swiftui"
    command = ["swift", "build", "--package-path", str(package), "--scratch-path", str(scratch),
               "--configuration", "release", "--arch", "arm64"]
    subprocess.run(command, check=True)
    path = Path(subprocess.check_output([*command, "--show-bin-path"], text=True).strip())
    artifact = output.resolve() / "MaterialCenter.app"
    contents = artifact / "Contents"
    executable = contents / "MacOS/MaterialCenter"
    resources = contents / "Resources"
    executable.parent.mkdir(parents=True, exist_ok=True)
    resources.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path / "MaterialCenter", executable)
    shutil.copy2(ROOT / "assets/AppIcon.icns", resources / "AppIcon.icns")
    for name in ("LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.md"):
        shutil.copy2(ROOT / name, resources / name)
    helper = contents / "Helpers/MaterialCenter.Service.app"
    build_service(helper, "mac-arm64", require_media=require_media)
    automation_description = "素材中心使用本机 Adobe 应用生成画板和页面预览。"
    helper_plist = helper / "Contents/Info.plist"
    helper_info = plistlib.loads(helper_plist.read_bytes())
    helper_info["NSAppleEventsUsageDescription"] = automation_description
    helper_plist.write_bytes(plistlib.dumps(helper_info))
    for binary in (executable, helper / "Contents/MacOS/MaterialCenter.Service"):
        if subprocess.check_output(["lipo", "-archs", binary], text=True).strip() != "arm64":
            raise SystemExit(f"预期 Apple Silicon arm64 程序。{binary.name}")
    linked = subprocess.check_output(["vtool", "-show-build", executable], text=True)
    match = re.search(r"^\s*sdk\s+(\d+)", linked, re.MULTILINE)
    if not match or int(match.group(1)) < 26:
        raise SystemExit("应用主程序未链接 macOS 26 SDK 或更新版本。")
    with (contents / "Info.plist").open("wb") as plist:
        plistlib.dump({
            "CFBundleDevelopmentRegion": "zh_CN",
            "CFBundleDisplayName": "素材中心",
            "CFBundleName": "MaterialCenter",
            "CFBundleExecutable": "MaterialCenter",
            "CFBundleIdentifier": "local.sucaiyu.swiftui",
            "CFBundlePackageType": "APPL",
            "CFBundleShortVersionString": "1.0",
            "CFBundleVersion": "1",
            "CFBundleIconFile": "AppIcon",
            "LSMinimumSystemVersion": "14.0",
            "NSHighResolutionCapable": True,
            "NSAppleEventsUsageDescription": automation_description,
            "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True, "NSExceptionDomains": {
                "127.0.0.1": {"NSExceptionAllowsInsecureHTTPLoads": True}
            }},
        }, plist)
    subprocess.run(["codesign", "--force", "--deep", "--sign", "-", artifact], check=True)
    subprocess.run(["codesign", "--verify", "--deep", "--strict", artifact], check=True)
    print(artifact)
    return artifact


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path, default=ROOT / "releases/native/mac-swiftui-arm64")
    parser.add_argument("--require-media", action="store_true")
    options = parser.parse_args()
    build(options.output_dir, require_media=options.require_media)

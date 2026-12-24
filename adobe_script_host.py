"""通过本机 Adobe 应用运行受控的预览脚本。"""

import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys

from media_support import run


MAC_APPLICATIONS = {
    "Illustrator.Application": ("Adobe Illustrator", "com.adobe.illustrator", "do javascript jsxSource"),
    "InDesign.Application": ("Adobe InDesign", "com.adobe.InDesign", "do script jsxSource language javascript"),
}


def mac_application_installed(program_id, directories):
    name, bundle_id, _ = MAC_APPLICATIONS[program_id]
    for directory in directories:
        # Creative Cloud 通常把应用放在包含版本年份的同名目录中。
        for pattern in (f"{name}*.app", f"{name}*/{name}*.app"):
            for bundle in directory.glob(pattern):
                try:
                    with (bundle / "Contents" / "Info.plist").open("rb") as info:
                        identifier = plistlib.load(info).get("CFBundleIdentifier", "")
                    if identifier.casefold() == bundle_id.casefold():
                        return True
                except (OSError, ValueError, AttributeError):
                    continue
    return False


def find_script_host(program_id):
    if sys.platform == "darwin":
        host = Path("/usr/bin/osascript")
        directories = (Path("/Applications"), Path.home() / "Applications")
        return host if host.is_file() and mac_application_installed(program_id, directories) else None
    if os.name != "nt":
        return None
    import winreg

    try:
        if not winreg.QueryValue(winreg.HKEY_CLASSES_ROOT, program_id + r"\CLSID"):
            return None
    except OSError:
        return None
    host = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "cscript.exe"
    return host if host.is_file() else None


def run_preview_script(host, program_id, entry, source, stage, script, cancelled, app_name):
    stage = stage.resolve()
    jsx = stage / "preview.jsx"
    jsx.write_text(f"var previewInput = {json.dumps(source.as_posix())};\n"
                   f"var previewFolder = {json.dumps(stage.as_posix())};\n" + script, encoding="utf-8")
    if sys.platform == "darwin":
        _, bundle_id, command = MAC_APPLICATIONS[program_id]
        # 路径通过参数传入，保留空格、引号及 Unicode 文件名。
        apple_script = f'''on run argv
    set jsxSource to read (POSIX file (item 1 of argv)) as «class utf8»
    with timeout of 180 seconds
        tell application id "{bundle_id}"
            {command}
        end tell
    end timeout
end run'''
        arguments = [str(host), "-e", apple_script, str(jsx)]
    else:
        vbs = stage / "preview.vbs"
        vbs.write_text(
            f'Dim app, fs, script, payload\nSet app = CreateObject("{program_id}")\n'
            'Set fs = CreateObject("Scripting.FileSystemObject")\n'
            'script = fs.GetAbsolutePathName(WScript.Arguments(0))\n'
            'payload = "var previewScript=File(""" & Replace(script, Chr(92), "/") & """);$.evalFile(previewScript);"\n'
            f'app.{entry}\n',
            encoding="utf-8",
        )
        arguments = [str(host), "//nologo", str(vbs), str(jsx)]

    def check_script_cancellation():
        if cancelled and cancelled():
            (stage / "cancelled").touch()
            return True
        return False

    try:
        return run(arguments, timeout=180, cancelled=check_script_cancellation)
    except subprocess.TimeoutExpired as error:
        (stage / "cancelled").touch()
        raise TimeoutError(f"{app_name} 在 3 分钟内未完成预览") from error


def preview_script_error(process, stage):
    report = stage / "error.txt"
    if report.is_file():
        return report.read_text(encoding="utf-8-sig").strip()
    detail = process.stderr.decode("mbcs" if os.name == "nt" else "utf-8", errors="replace").strip()
    if sys.platform == "darwin" and "(-1743)" in detail:
        return "请在「系统设置 → 隐私与安全性 → 自动化」中允许素材中心控制 Adobe 应用"
    return detail

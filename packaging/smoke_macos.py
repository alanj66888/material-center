"""在 Apple Silicon 装包后验证 SwiftUI 应用的实际入口。"""

import argparse
import json
import subprocess
import tempfile
from pathlib import Path

from PIL import Image

from build_native import ROOT


def search_fixtures(sample):
    for name in (
        "样本甲/项目甲/澄碧湖现场.txt", "样本甲/项目甲/子目录/澄碧湖夜间航拍镜头.txt",
        "样本甲/归档/澄碧湖 航拍镜头.txt", "样本乙/澄碧湖 航拍镜头访谈.txt", "样本乙/其他现场.txt",
    ):
        file = sample / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("搜索素材样本", encoding="utf-8")


def preview_fixtures(sample):
    sample.mkdir(parents=True)
    for position in range(324):
        (sample / f"排片-{position:03}.txt").write_text("预览素材样本", encoding="utf-8")


def playback_fixtures(sample):
    sample.mkdir(parents=True)
    for name, color in (("镜头-01.mp4", "red"), ("镜头-02.mp4", "blue")):
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", f"color={color}:s=160x90:r=24:d=3",
             "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(sample / name)],
            check=True, timeout=20,
        )


def smoke(executable, report_file=None):
    executable = executable.resolve()
    if not executable.is_file():
        raise SystemExit(f"未找到 Mac 应用的可执行文件。{executable}")
    with tempfile.TemporaryDirectory(prefix="materialcenter-swiftui-") as temporary:
        folder = Path(temporary).resolve()
        samples = folder / "素材"
        nested = samples / "子目录"
        nested.mkdir(parents=True)
        for file, color in ((samples / "根目录.png", "red"), (nested / "风景.png", "green"), (nested / "项目.png", "blue")):
            Image.new("RGB", (300, 180), color).save(file)
        search_fixtures(folder / "搜索测试")
        preview_fixtures(folder / "预览翻页")
        playback_fixtures(folder / "预览播放")
        report = folder / "result.json"
        try:
            subprocess.run(
                [str(executable), "--data-dir", str(folder / "index"), "--smoke-samples", str(samples),
                 "--smoke-result", str(report)],
                timeout=80, check=True,
            )
        finally:
            if report_file is not None and report.is_file():
                report_file.parent.mkdir(parents=True, exist_ok=True)
                report_file.write_text(report.read_text(encoding="utf-8"), encoding="utf-8")
        if not report.is_file():
            raise SystemExit("Mac 应用退出时没有生成测试结果。")
        result = json.loads(report.read_text(encoding="utf-8"))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result.get("ok"):
            raise SystemExit("SwiftUI 素材库冒烟测试失败。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    targets = parser.add_mutually_exclusive_group()
    targets.add_argument("--app", type=Path, default=ROOT / "releases/native/mac-swiftui-arm64/MaterialCenter.app")
    targets.add_argument("--executable", type=Path, help="直接验证用 Swift Package Manager 构建的程序")
    parser.add_argument("--report", type=Path, help="将原生冒烟报告保存到指定位置")
    options = parser.parse_args()
    smoke(options.executable or options.app / "Contents/MacOS/MaterialCenter", options.report)

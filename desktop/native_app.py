"""Windows 与 Apple Silicon macOS 原生桌面入口。"""

import argparse
import os
import sys
from pathlib import Path

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import wx

from desktop.native_backend import data_directory
from desktop.native_window import LibraryWindow


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--smoke-result", type=Path)
    options = parser.parse_args()
    if options.smoke_result and not options.data_dir:
        parser.error("冒烟测试必须指定独立的 --data-dir")
    app = wx.App(False)
    app.SetAppDisplayName("素材中心")
    app.SetAppearance(wx.App.Appearance.System)
    window = LibraryWindow(
        (options.data_dir or data_directory()).resolve(),
        watch_sources=not options.smoke_result or any(os.environ.get(key) for key in (
            "SUCAIYU_SMOKE_SOURCE_WATCH", "SUCAIYU_SMOKE_SMART_FOLDERS",
        )),
        warm_thumbnails=not options.smoke_result or bool(os.environ.get("SUCAIYU_SMOKE_THUMBNAIL_CACHE")),
    )
    window.Show()
    if options.smoke_result:
        from desktop.native_smoke import install

        install(window, options.smoke_result)
    app.MainLoop()


if __name__ == "__main__":
    main()

"""读取 InDesign IDML 页面的离线预览。"""

import io
import json
from pathlib import Path
import subprocess
import tempfile

from design_previews import DesignPreviewUnavailable
from runtime_support import native_preview_tool


def run_idml(path, command, *arguments, checkpoint=None):
    from media_support import MediaCancelled, run

    binary = native_preview_tool("idml", "materialcenter-idml-preview")
    if binary is None:
        raise DesignPreviewUnavailable("此版本缺少 IDML 排版预览组件")

    def cancelled():
        try:
            checkpoint()
        except MediaCancelled:
            return True
        return False

    try:
        process = run([str(binary), command, str(path), *map(str, arguments)], timeout=45,
                      cancelled=cancelled if checkpoint else None)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise DesignPreviewUnavailable("暂时无法读取 IDML 页面") from error
    if process.returncode:
        raise DesignPreviewUnavailable("此 IDML 工程无法离线绘制，可用 Adobe InDesign 生成页面")
    return process.stdout


def idml_details(path):
    try:
        details = json.loads(run_idml(path, "pages"))
    except ValueError:
        return {"preview_page_count": 0, "idml_layout": False}
    return {**details, "idml_layout": True}


def idml_image(path, page, extent, checkpoint=None, *, linked_assets=None):
    from PIL import Image

    if linked_assets and linked_assets["files"]:
        # 通过本机清单传递已验证的索引路径，避免将大量链接放进命令行。
        with tempfile.TemporaryDirectory(prefix="material-idml-links-") as stage:
            manifest = Path(stage) / "links.json"
            manifest.write_text(json.dumps({
                "root": linked_assets["root"],
                "files": {uri: version[:3] for uri, version in linked_assets["files"].items()},
            }, ensure_ascii=False), encoding="utf-8")
            payload = run_idml(path, "render", page, extent, manifest, checkpoint=checkpoint)
    else:
        payload = run_idml(path, "render", page, extent, checkpoint=checkpoint)
    try:
        with Image.open(io.BytesIO(payload), formats=["PNG"]) as image:
            return image.copy()
    except OSError as error:
        raise DesignPreviewUnavailable("IDML 页面预览图无法读取") from error

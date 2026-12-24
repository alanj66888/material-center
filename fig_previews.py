"""按需读取 Figma 本地副本的页面和画板。"""

import io
import json
import subprocess

from design_previews import DesignPreviewUnavailable, archived_preview
from runtime_support import native_preview_tool


def fig_decoder():
    if binary := native_preview_tool("fig", "materialcenter-fig-preview"):
        return binary
    raise DesignPreviewUnavailable("此版本缺少 Figma 画板解码器")


def run_fig(command, path, *arguments, checkpoint=None):
    from media_support import MediaCancelled, run

    def cancelled():
        try:
            checkpoint()
        except MediaCancelled:
            return True
        return False

    try:
        result = run([str(fig_decoder()), command, str(path), *map(str, arguments)], timeout=45,
                     cancelled=cancelled if checkpoint else None)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise DesignPreviewUnavailable("暂时无法读取 Figma 画板") from error
    if result.returncode:
        raise DesignPreviewUnavailable("Figma 页面无法读取或超出预览范围")
    return result.stdout


def fig_details(path):
    result = {"artboard_catalogue": [], "preview_page_count": 0}
    try:
        with archived_preview(path, "fig") as cover:
            result.update(preview_width=cover.width, preview_height=cover.height)
    except (OSError, ValueError):
        pass
    try:
        boards = json.loads(run_fig("boards", path))
    except ValueError:
        return result
    return {**result, "artboard_catalogue": boards, "preview_page_count": len(boards)}


def fig_image(path, index, extent, checkpoint=None):
    from PIL import Image

    if index is None:
        # 网格和详情有保存的封面时，直接读取图片，不解析画布和图层。
        try:
            return archived_preview(path, "fig")
        except (OSError, ValueError):
            index = 0
    payload = run_fig("render", path, index, extent, checkpoint=checkpoint)
    try:
        with Image.open(io.BytesIO(payload), formats=["PNG"]) as image:
            return image.copy()
    except OSError as error:
        raise DesignPreviewUnavailable("Figma 预览图无法读取") from error

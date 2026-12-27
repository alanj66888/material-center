"""只读绘制 CAD 模型空间及命名图纸布局。"""

import math
from functools import lru_cache
import os
from pathlib import Path
import shutil
import sys


CAD_DRAWINGS = frozenset({"dxf", "dwg"})
MAX_DRAWING_BYTES = 32 * 1024**2
MAX_DRAWN_ENTITIES = 200_000


def dwg_converter():
    name = "dwg2dxf.exe" if os.name == "nt" else "dwg2dxf"
    target = "win-x64" if os.name == "nt" else "mac-arm64"
    root = Path(__file__).resolve().parent
    base = Path(getattr(sys, "_MEIPASS", root))
    vendor = Path(os.environ.get("SUCAIYU_MEDIA_LIBS", str(base / "vendor" / target)))
    candidates = (os.environ.get("SUCAIYU_DWG2DXF"), vendor / "libredwg" / name,
                  root / ".build/dwg-decoder" / target / name, shutil.which(name))
    for candidate in candidates:
        if candidate and (path := Path(candidate)).is_file():
            return path.resolve()
    raise ValueError("本机缺少 DWG 预览转换器")


def convert_dwg(path, output, run, cancelled):
    if path.stat().st_size > MAX_DRAWING_BYTES:
        raise ValueError("DWG 超出内置预览的文件大小上限")
    # 保留原版并使用文本 DXF，可兼顾旧版本和较新的块引用数据。
    result = run([str(dwg_converter()), "-o", str(output), str(path)], timeout=30,
                 cancelled=cancelled, capture_output=False)
    if result.returncode or not output.is_file():
        raise ValueError("此 DWG 图纸无法转换为二维预览")
    length = output.stat().st_size
    if length > MAX_DRAWING_BYTES:
        raise ValueError("转换后的图纸超出内置预览的文件大小上限")
    with output.open("rb") as converted:
        converted.seek(max(0, length - 24))
        tail = converted.read().rstrip().splitlines()
    # 转换器有时返回成功却没有写完文件，只把完整输出放入缓存。
    if len(tail) < 2 or tail[-2].strip() != b"0" or tail[-1] != b"EOF":
        raise ValueError("此 DWG 图纸无法转换为完整的二维预览")


def _drawing(path):
    import ezdxf

    if path.stat().st_size > MAX_DRAWING_BYTES:
        raise ValueError("DXF 超出内置预览的文件大小上限")
    try:
        document = ezdxf.readfile(path)
    except ezdxf.DXFError as error:
        raise ValueError("无法读取此 DXF 图纸") from error
    names = [name for name in document.layout_names_in_taborder() if len(document.layout(name))]
    return document, names or [document.modelspace().name]


def _details(names):
    return {"page_count": len(names), "artboard_catalogue": [
        {"name": "模型空间" if name == "Model" else name} for name in names
    ]}


def dxf_details(path):
    _, names = _drawing(path)
    return _details(names)


def dxf_image(path, page, extent, cancelled):
    from PIL import Image
    from ezdxf.addons.drawing import Frontend, RenderContext, layout, svg
    from ezdxf.addons.drawing.config import BackgroundPolicy, Configuration, ImagePolicy
    from ezdxf.entities import Leader, MText, Text
    from ezdxf.fonts import fonts
    from ezdxf.math import BoundingBox2d
    from svg_artboards import rasterize_svg

    document, names = _drawing(path)
    if not 0 <= page < len(names):
        raise ValueError("DXF 图纸布局编号超出范围")

    @lru_cache(maxsize=24)
    def coverage(filename):
        try:
            return fonts.font_manager.get_ttf_font(filename).getBestCmap() or {}
        except (fonts.FontNotFoundError, OSError):
            return {}

    class PreviewContext(RenderContext):
        def resolve_font(self, entity):
            face = super().resolve_font(entity)
            if isinstance(entity, MText):
                text = entity.text
            elif isinstance(entity, Text):
                text = entity.dxf.text
            else:
                return face
            characters = {ord(char) for char in text if char >= "\u3000" and not char.isspace()}
            if not characters or characters <= coverage(face.filename if face else "").keys():
                return face

            # 老图纸常用仅有西文的 Standard 样式，为缺字的标注选择系统东亚字体。
            families = ("Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC")
            if document.encoding == "cp950":
                families = ("Microsoft JhengHei", "PingFang TC", "Noto Sans CJK TC", *families)
            elif any(0x3040 <= char <= 0x30FF for char in characters):
                families = ("Meiryo", "Hiragino Sans", "Noto Sans CJK JP", *families)
            elif any(0xAC00 <= char <= 0xD7A3 for char in characters):
                families = ("Malgun Gothic", "Apple SD Gothic Neo", "Noto Sans CJK KR", *families)
            for family in families:
                fallback = fonts.find_best_match(family=family)
                if fallback and characters <= coverage(fallback.filename).keys():
                    return fallback
            return face

    class PreviewFrontend(Frontend):
        entity_count = 0

        def draw_entity(self, entity, properties):
            self.entity_count += 1
            if self.entity_count > MAX_DRAWN_ENTITIES:
                raise ValueError("此 DXF 布局超出内置预览的几何上限")
            if cancelled is not None and self.entity_count % 64 == 1:
                cancelled()
            # 一些老图纸保留只有一个点的引线，没有可画的线段。
            if isinstance(entity, Leader) and len(entity.vertices) < 2:
                return
            return super().draw_entity(entity, properties)

    backend = svg.SVGBackend()
    # 以白底区分打印线色，外链图片保留占位范围，避免隐式读取图纸之外的文件。
    config = Configuration(background_policy=BackgroundPolicy.WHITE, image_policy=ImagePolicy.RECT)
    try:
        PreviewFrontend(PreviewContext(document), backend, config=config).draw_layout(document.layout(names[page]))
    except (ArithmeticError, RecursionError) as error:
        raise ValueError("无法绘制此 DXF 布局的几何") from error
    if cancelled is not None:
        cancelled()
    bounds = backend.player().bbox()
    metadata = _details(names)
    if not bounds.has_data:
        return Image.new("RGB", (extent, extent * 3 // 4), "white"), metadata

    center, size = bounds.center, bounds.size
    longest = max(size.x, size.y)
    if not all(map(math.isfinite, (*center, *size))) or longest > 1e20:
        raise ValueError("DXF 布局的绘图范围无效")
    # 为水平线、竖线和单点保留有限的视口，避免 SVG 输出退化为空。
    minimum = longest / 32 if longest else 1
    width, height = max(size.x, minimum), max(size.y, minimum)
    if width > size.x or height > size.y:
        bounds = BoundingBox2d(((center.x - width / 2, center.y - height / 2),
                                (center.x + width / 2, center.y + height / 2)))
    pixels_per_unit = extent / max(width, height)
    px_width, px_height = max(1, round(width * pixels_per_unit)), max(1, round(height * pixels_per_unit))
    page_width, page_height = px_width * 25.4 / 96, px_height * 25.4 / 96
    inset = min(page_width, page_height) * 0.035
    paper = layout.Page(page_width, page_height, margins=layout.Margins.all(inset))
    root = backend.get_xml_root_element(paper, render_box=bounds)
    root.set("width", str(px_width))
    root.set("height", str(px_height))
    return rasterize_svg(root), metadata

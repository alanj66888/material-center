"""设计工程转为 SVG 后共用的预览绘制。"""

import io
import math
import xml.etree.ElementTree as ET


def number(value, default=0):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return result if math.isfinite(result) and abs(result) <= 10_000_000 else default


def svg_node(parent, tag, **attributes):
    return ET.SubElement(parent, tag, {key.replace("_", "-"): str(value) for key, value in attributes.items()})


def rasterize_svg(root):
    import resvg_py
    from PIL import Image

    data = resvg_py.svg_to_bytes(svg_string=ET.tostring(root, encoding="unicode"), resources_dir=None, dpi=96)
    with Image.open(io.BytesIO(data)) as result:
        return result.convert("RGBA")

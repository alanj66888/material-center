import io
import json
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

from media_support import MediaSupport


def _frame(width, height, x=0, y=0):
    return dict(x=x, y=y, width=width, height=height)


def _rect(width, height, color, **frame):
    fill = {"color": dict(zip(("red", "green", "blue", "alpha"), (*color, 1)))}
    return {"_class": "rectangle", "frame": _frame(width, height, **frame), "style": {"fills": [fill]}}


def test_sketch_artboards_keep_archive_cover_and_cache_each_selected_board(tmp_path):
    path = tmp_path / "设计稿.sketch"
    members = {"page1": {"name": "流程", "artboards": {"intro": {"name": "首页"}}},
               "page2": {"name": "组件", "artboards": {"elements": {"name": "按钮"}}}}
    pages = {
        "page1": {"layers": [{"_class": "artboard", "do_objectID": "intro", "frame": _frame(32, 20, x=400),
                              "layers": [_rect(24, 12, (1, 0, 0), x=4, y=4)]}]},
        "page2": {"layers": [{"_class": "artboard", "do_objectID": "elements", "frame": _frame(18, 30, y=-20),
                              "layers": [_rect(10, 20, (0, 0, 1), x=4, y=5)]}]},
    }
    with ZipFile(path, "w") as archive:
        archive.writestr("meta.json", json.dumps({"pagesAndArtboards": members}))
        for name, page in pages.items():
            archive.writestr(f"pages/{name}.json", json.dumps(page))
        with Image.new("RGB", (60, 12), "green") as cover, io.BytesIO() as buffer:
            cover.save(buffer, "PNG")
            archive.writestr("previews/preview.png", buffer.getvalue())
    stat = path.stat()
    row = dict(path=str(path), ext="sketch", kind="project", size=stat.st_size, modified=stat.st_mtime)
    media = MediaSupport(tmp_path / "索引")
    with patch("sketch_previews.sketch_board_image", side_effect=AssertionError("封面或索引触发画板渲染")):
        metadata = media.metadata(row)
        assert metadata["sketch_artboards"] == [{"name": "首页", "page": "流程"}, {"name": "按钮", "page": "组件"}]
        assert metadata["preview_width"] == 60
        for grid in (False, True):
            with Image.open(media.poster(row, grid=grid)) as cover:
                assert cover.size == (60, 12)
    first = media.poster(row, document_page=0)
    second = media.poster(row, document_page=1)
    with Image.open(first) as board:
        assert board.size == (32, 20) and board.getpixel((16, 10))[0] > 240
    with Image.open(second) as board:
        assert board.size == (18, 30) and board.getpixel((9, 15))[2] > 230
    path.rename(path.with_suffix(".offline"))
    assert media.poster(row, document_page=0) == first
    assert media.poster(row, document_page=1) == second

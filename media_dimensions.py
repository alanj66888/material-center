"""画面尺寸筛选与版本化索引写入。"""

import re


SHAPES = {"landscape": "横版", "portrait": "竖版", "square": "方形"}
DIMENSION_FIELDS = ("min_width", "max_width", "min_height", "max_height")
MAX_PIXELS = 2**31 - 1


def parse_dimension(raw):
    if raw == "" or raw is None:
        return None
    if not re.fullmatch(r"[0-9]{1,10}", str(raw)) or not 1 <= int(raw) <= MAX_PIXELS:
        raise ValueError("请输入有效的像素尺寸，最小为 1。")
    return int(raw)


def validate_dimensions(shape, dimensions):
    if shape and shape not in SHAPES:
        raise ValueError("请选择有效的画面形状。")
    for minimum, maximum in zip(dimensions[::2], dimensions[1::2]):
        if minimum is not None and maximum is not None and minimum > maximum:
            raise ValueError("宽度或高度的最小值不能超过最大值。")


def save_dimensions(connection, entries):
    connection.executemany(
        """INSERT OR IGNORE INTO file_dimensions(file_id,width,height)
           SELECT id,?,? FROM files WHERE id=? AND missing=0 AND kind=?
           AND size IS ? AND modified IS ? AND COALESCE(preview_identity,path)=?""",
        ((width, height, row["id"], row["kind"], row["size"], row["modified"],
          row["preview_identity"] or row["path"]) for row, width, height in entries),
    )

"""从本机封面提取用于筛选的代表色系。"""

from collections import Counter
from colorsys import rgb_to_hsv


COLOR_FAMILIES = {
    "red": ("红", "#dc464a"),
    "orange": ("橙", "#f28a2b"),
    "yellow": ("黄", "#eac944"),
    "green": ("绿", "#43a363"),
    "cyan": ("青", "#42adb7"),
    "blue": ("蓝", "#457ede"),
    "purple": ("紫", "#895ac7"),
    "pink": ("粉", "#e576aa"),
    "brown": ("棕", "#946341"),
    "white": ("白", "#f7f7f7"),
    "gray": ("灰", "#969ba1"),
    "black": ("黑", "#272a2d"),
}


def parse_colors(text):
    colors = tuple(sorted(set(text.split(",")) - {""}))
    if any(color not in COLOR_FAMILIES for color in colors):
        raise ValueError("请选择有效的素材色系")
    return colors


def color_family(red, green, blue):
    peak = max(red, green, blue)
    if peak < 42:
        return "black"
    if peak - min(red, green, blue) < peak * 0.19:
        return "white" if peak >= 216 else "gray"
    hue, _, _ = rgb_to_hsv(red, green, blue)
    angle = hue * 360
    if 13 <= angle < 48 and peak < 156:
        return "brown"
    for upper, family in (
        (14, "red"), (43, "orange"), (68, "yellow"), (167, "green"),
        (202, "cyan"), (260, "blue"), (296, "purple"), (347, "pink"), (360, "red"),
    ):
        if angle < upper:
            return family
    return "red"


def poster_colors(path):
    from PIL import Image

    with Image.open(path) as image:
        image.thumbnail((40, 40), Image.Resampling.BOX)
        pixels = image.convert("RGB").tobytes()
    counts = Counter(map(color_family, pixels[0::3], pixels[1::3], pixels[2::3]))
    minimum = len(pixels) / 3 * 0.16
    # 优先保留主体的大块颜色，忽略少量噪点或压缩边缘。
    ranked = counts.most_common(3)
    return tuple(family for rank, (family, count) in enumerate(ranked) if rank == 0 or count >= minimum)


def save_colors(connection, entries):
    for row, colors in entries:
        # 在提交时核对封面版本，避免后台任务把旧色系写给刚替换的素材。
        inserted = connection.execute(
            """INSERT OR IGNORE INTO file_color_analysis(file_id)
               SELECT id FROM files WHERE id=? AND missing=0 AND kind=?
               AND size IS ? AND modified IS ? AND COALESCE(preview_identity,path)=?""",
            (row["id"], row["kind"], row["size"], row["modified"], row["preview_identity"] or row["path"]),
        ).rowcount
        if inserted:
            connection.executemany(
                "INSERT INTO file_colors(file_id,family) VALUES(?,?)",
                ((row["id"], family) for family in colors),
            )

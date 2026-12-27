"""从 Final Cut Pro 的 XML 交换文件读取项目、故事线和源素材引用。"""

from collections import defaultdict
from fractions import Fraction
from functools import lru_cache
import re
from urllib.parse import unquote, urlsplit

from design_previews import PREVIEW_BYTES, parse_project_xml


TIME = re.compile(r"([+-]?\d{1,19})(?:/(\d{1,10}))?s")
BARE_DOCTYPE = re.compile(rb"<!DOCTYPE[ \t\r\n]+fcpxml[ \t\r\n]*>")
STANDARD_FORMAT = re.compile(r"FFVideoFormat(720|1080|2160)p(\d+)")
STORY = frozenset({
    "asset-clip", "clip", "ref-clip", "mc-clip", "sync-clip", "audio", "video", "title",
    "caption", "gap", "transition", "spine", "audition",
})
ITEM_LABELS = {"gap": "空隙", "transition": "转场", "title": "标题", "caption": "字幕",
               "audio": "音频", "video": "视频", "mc-clip": "多机位片段"}


def _time(value, fallback=Fraction(0)):
    match = TIME.fullmatch(value or "")
    if match:
        denominator = int(match[2] or 1)
        if denominator:
            return Fraction(int(match[1]), denominator)
    return fallback


def _seconds(value):
    return round(float(value), 7)


def _number(value, default=0):
    try:
        return int(value)
    except (ValueError, TypeError):
        return default


def _url(value):
    if not value:
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return value[:2048]
    if parts.scheme.lower() != "file":
        return value[:2048]
    host = "//" + parts.netloc if parts.netloc and parts.netloc != "localhost" else ""
    return (host + unquote(parts.path))[:2048]


def _asset_path(asset):
    if asset is None or asset.tag != "asset":
        return None
    original = asset.find("media-rep[@kind='original-media']")
    alternate = asset.find("media-rep")
    representation = original if original is not None else alternate
    return _url(asset.get("src") or (representation.get("src") if representation is not None else None))


@lru_cache(maxsize=1)
def _read_project(path, revision):
    with path.open("rb") as source:
        payload = source.read(PREVIEW_BYTES + 1)
    if len(payload) > PREVIEW_BYTES:
        raise ValueError("Final Cut Pro XML 超过可浏览大小")
    # Apple 导出的文件含不带子集的固定声明。外部 DTD 与实体仍由通用解析器拒绝。
    root = parse_project_xml(BARE_DOCTYPE.sub(b"", payload, count=1))
    if root.tag != "fcpxml":
        raise ValueError("无法识别 Final Cut Pro XML 工程")
    return FinalCutProject(root)


def _project(path):
    if path.suffix.lower() == ".fcpxmld":
        path = path / "Info.fcpxml"
    status = path.stat()
    return _read_project(path, (status.st_size, status.st_mtime_ns))


def inspect_project(path, sequence, checkpoint):
    checkpoint()
    project = _project(path)
    if sequence is None:
        checkpoint()
        return project.catalogue()
    if not 0 <= sequence < len(project.sequences):
        raise ValueError("此工程中没有对应的序列")
    return project.timeline(sequence, checkpoint)


def project_summary(path):
    project = _project(path)
    sources = list(dict.fromkeys(path for resource in project.resources.values() if (path := _asset_path(resource))))
    return {
        "composition_count": len(project.sequences),
        "composition_names": [entry["name"] for entry in project.catalogue()[:24]],
        "source_count": len(sources), "project_sources": sources[:24],
    }


class FinalCutProject:
    def __init__(self, root):
        self.resources = {node.attrib["id"]: node for node in root.findall("resources/*") if "id" in node.attrib}
        self.sequences = [(element.get("name") or "未命名项目", sequence, sequence, None)
                          for element in root.iter("project") if (sequence := element.find("sequence")) is not None]
        self.compounds = {}
        self.angles = {}
        for reference, media in self.resources.items():
            if media.tag != "media":
                continue
            if (sequence := media.find("sequence")) is not None:
                self.compounds[reference] = len(self.sequences)
                self.sequences.append((media.get("name") or "复合片段", sequence, sequence, "复合片段"))
            if (multicam := media.find("multicam")) is not None:
                for angle in multicam.findall("mc-angle"):
                    self.angles[(reference, angle.get("angleID"))] = len(self.sequences)
                    name = f'{media.get("name") or "多机位"} / {angle.get("name") or "机位"}'
                    self.sequences.append((name, angle, multicam, "机位"))

    def catalogue(self):
        return [{"id": index, "name": name[:240], "category": category}
                for index, (name, _, _, category) in enumerate(self.sequences)]

    def timeline(self, index, checkpoint):
        name, sequence, settings, _ = self.sequences[index]
        format = self.resources.get(settings.get("format"))
        frame = width = height = None
        if format is not None:
            frame = _time(format.get("frameDuration"))
            width = _number(format.get("width")) or None
            height = _number(format.get("height")) or None
            if standard := STANDARD_FORMAT.fullmatch(format.get("name", "")):
                standard_height, standard_rate = map(int, standard.groups())
                width = width or standard_height * 16 // 9
                height = height or standard_height
                rates = {2398: Fraction(24000, 1001), 2997: Fraction(30000, 1001), 5994: Fraction(60000, 1001)}
                frame = frame or 1 / rates.get(standard_rate, Fraction(max(1, standard_rate)))
        origin = _time(settings.get("tcStart"))
        tracks = defaultdict(list)
        markers = []
        spine = sequence.find("spine")
        story = spine if spine is not None else sequence
        self.story(story, -origin, origin, 0, origin, tracks, markers, checkpoint, 0)
        lanes = [{
            "label": "主故事线" if lane == 0 else f"连接 {lane:+}",
            "label_kind": "storyline", "number": lane, "locked": False, "muted": False,
            "items": sorted(items, key=lambda item: (item["start"], item["end"])),
        } for lane, items in sorted(tracks.items(), reverse=True)]
        return {
            "id": index, "name": name[:240], "tracks": lanes,
            "duration": _seconds(_time(sequence.get("duration"))) or
                max((item["end"] for track in lanes for item in track["items"]), default=0),
            "width": width, "height": height,
            "frame_rate": _seconds(1 / frame) if frame and frame > 0 else None,
            "timecode_start": _seconds(origin),
            "markers": sorted(markers, key=lambda marker: marker["time"]),
        }

    def story(self, parent, origin, cursor, lane, timecode, tracks, markers, checkpoint, depth):
        if depth >= 64:
            raise ValueError("Final Cut Pro 故事线嵌套层数过多")
        for child in parent:
            tag = child.tag
            if tag not in STORY:
                continue
            if getattr(parent, "tag", None) in {"clip", "sync-clip"} and tag in {"video", "audio"} and not child.get("lane"):
                continue
            checkpoint()
            relative = _number(child.get("lane"))
            position = _time(child.get("offset"), cursor if relative == 0 else Fraction(0))
            start = origin + position
            local = _time(child.get("start"))
            duration = _time(child.get("duration"))
            if tag in {"spine", "audition"}:
                # 次故事线有独立原点，候选片段只取当前使用的第一个。
                container = child if tag == "spine" else tuple(child)[:1]
                length = self.story(container, start - local, local, lane + relative, timecode,
                                    tracks, markers, checkpoint, depth + 1)
                duration = duration or max(Fraction(0), length - local)
            else:
                if duration > 0:
                    tracks[lane + relative].append(self.item(child, start, local, duration))
                    for marker in child.findall("marker") + child.findall("chapter-marker"):
                        marker_start = _time(marker.get("start"))
                        time = marker_start - local
                        if not 0 <= time < duration:
                            # 一些 Final Cut 标题将标记存成序列时间码。
                            time = marker_start - timecode - start
                        if 0 <= time < duration and marker.get("value") and child.find("timeMap") is None:
                            label = {"0": "待办", "1": "已完成"}.get(marker.get("completed"))
                            if marker.tag == "chapter-marker":
                                label = "章节"
                            note = marker.get("note")
                            markers.append({"time": _seconds(start + time), "name": marker.get("value")[:240],
                                            "type_name": label, "note": note[:512] if note else None})
                self.story(child, start - local, local, lane + relative, timecode,
                           tracks, markers, checkpoint, depth + 1)
            if relative == 0 and tag != "transition":
                cursor = max(cursor, position + duration)
        return cursor

    def item(self, element, start, local, duration):
        reference = element.get("ref")
        asset = self.resources.get(reference)
        if asset is None:
            for component in element:
                if component.tag in {"video", "audio"} and (asset := self.resources.get(component.get("ref"))) is not None:
                    break
        name = element.get("name") or (asset.get("name") if asset is not None else None)
        tag = element.tag
        retimed = element.find("timeMap") is not None
        sourced = not retimed and tag not in {"gap", "title", "caption", "transition"}
        role = element.get("audioRole") or element.get("videoRole") or element.get("role")
        nested = self.compounds.get(reference)
        if tag == "mc-clip":
            source = next((node for node in element.findall("mc-source") if node.get("srcEnable") in {"all", "video"}), None)
            if source is not None:
                nested = self.angles.get((reference, source.get("angleID")))
        return {
            "kind": tag, "type_name": ITEM_LABELS.get(tag), "name": (name or ITEM_LABELS.get(tag) or "片段")[:240],
            "start": _seconds(start), "end": _seconds(start + duration), "path": _asset_path(asset),
            "sequence": nested,
            "source_in": _seconds(local) if sourced else None,
            "source_out": _seconds(local + duration) if sourced else None,
            "role": role[:160] if role else None, "retimed": retimed,
            "muted": element.get("enabled") == "0",
        }

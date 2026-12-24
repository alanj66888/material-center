"""从 Premiere 工程对象引用读取序列时间线。"""

from functools import lru_cache
import gzip
import math
from pathlib import Path
import shutil
from uuid import UUID
import xml.etree.ElementTree as ET

from design_previews import read_project_xml


TICKS_PER_SECOND = 254_016_000_000
TRACK_GROUPS = {"VideoTrackGroup": "V", "AudioTrackGroup": "A", "DataTrackGroup": "CC"}


def _integer(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _seconds(value):
    ticks = _integer(value)
    if ticks is not None and -2**63 < ticks < 2**63 - 1:
        return round(ticks / TICKS_PER_SECOND, 7)
    return None


def _flag(element, path):
    return element.findtext(path, "").lower() in {"true", "1"}


@lru_cache(maxsize=1)
def _read_project(path, revision):
    root = read_project_xml(path)
    for element in root.iter():
        element.tag = element.tag.rsplit("}", 1)[-1]
    if root.tag != "PremiereData":
        raise ValueError("无法识别 Premiere Pro 工程")
    return PremiereProject(root)


def _project(path):
    stat = path.stat()
    return _read_project(path, (stat.st_mtime_ns, stat.st_size))


def project_summary(path):
    project = _project(path)
    sources = tuple(dict.fromkeys(
        node.text[:1024] for node in project.root.iter()
        if node.tag in {"FilePath", "ActualMediaFilePath"} and node.text
    ))
    return {
        "composition_count": len(project.sequences),
        "composition_names": [project.name(index)[:160] for index in range(min(24, len(project.sequences)))],
        "source_count": len(sources), "project_sources": list(sources[:24]),
    }


def inspect_project(path, sequence, checkpoint):
    checkpoint()
    project = _project(path)
    checkpoint()
    if sequence is None:
        return [{"id": index, "name": project.name(index)} for index in range(len(project.sequences))]
    if not 0 <= sequence < len(project.sequences):
        raise ValueError("此工程中没有对应的序列")
    return project.timeline(sequence, checkpoint)


def render_target(path, sequence, offset, checkpoint):
    project = _project(path)
    if not 0 <= sequence < len(project.sequences):
        raise ValueError("此工程中没有对应的序列")
    try:
        identifier = str(UUID(project.sequences[sequence].get("ObjectUID", "")))
    except ValueError as error:
        raise ValueError("所选序列没有可供 Premiere Pro 导入的标识") from error
    timeline = project.timeline(sequence, checkpoint)
    ticks = timeline["frame_ticks"]
    if offset is None:
        if timeline["duration"] <= 0:
            raise ValueError("所选序列没有可播放的内容")
        return identifier, ticks, 0, round(timeline["duration"] * TICKS_PER_SECOND)
    if not ticks or not 0 <= offset < round(timeline["duration"] * TICKS_PER_SECOND / ticks):
        raise ValueError("所选帧超出序列范围")
    return identifier, ticks, offset * ticks, (offset + 1) * ticks


def stage_render_project(source, destination, checkpoint):
    # 只复制工程描述。相对链接按原工程所在位置重建，源素材仍留在 NAS。
    root = read_project_xml(source)
    changed = False
    for media in root.findall("Media"):
        checkpoint()
        relative = media.findtext("RelativePath")
        if not relative:
            continue
        linked = source.parent / relative.replace("\\", "/")
        if not linked.is_file():
            continue
        paths = [node for name in ("FilePath", "ActualMediaFilePath") for node in media.findall(name)]
        primary = next((Path(node.text) for node in paths if node.text), None)
        if primary is not None and primary.is_absolute() and primary.is_file():
            continue
        if not paths:
            paths.append(ET.SubElement(media, "FilePath"))
        for node in paths:
            node.text = str(linked.resolve())
        changed = True
    if changed:
        destination.write_bytes(gzip.compress(ET.tostring(root, encoding="utf-8", xml_declaration=True), compresslevel=4))
    else:
        shutil.copyfile(source, destination)


class PremiereProject:
    def __init__(self, root):
        self.root = root
        self.by_id = {node.attrib["ObjectID"]: node for node in root if "ObjectID" in node.attrib}
        self.by_uid = {node.attrib["ObjectUID"]: node for node in root if "ObjectUID" in node.attrib}
        self.sequences = root.findall("Sequence")
        self.sequence_ids = {node: index for index, node in enumerate(self.sequences)}

    def name(self, index):
        return (self.sequences[index].findtext("Name") or f"序列 {index + 1}")[:240]

    def resolve(self, node, path):
        reference = node.find(path)
        if reference is not None:
            if identifier := reference.get("ObjectURef"):
                return self.by_uid.get(identifier)
            if identifier := reference.get("ObjectRef"):
                return self.by_id.get(identifier)
            return reference
        return None

    def clip(self, item):
        subclip = self.resolve(item, "SubClip")
        name = subclip.findtext("Name") if subclip is not None else None
        clip = self.resolve(subclip, "Clip") if subclip is not None else None
        body = clip.find("Clip") if clip is not None else None
        source = self.resolve(body, "Source") if body is not None else None
        path, nested = None, None
        if source is not None:
            media = self.resolve(source, "MediaSource/Media")
            nested = self.sequence_ids.get(self.resolve(source, "SequenceSource/Sequence"))
            if media is not None:
                path = media.findtext("ActualMediaFilePath") or media.findtext("FilePath") or media.findtext("RelativePath")
                name = name or media.findtext("Title")
        if nested is not None:
            name = name or self.name(nested)
        speed = None
        if body is not None:
            try:
                value = float(body.findtext("PlaybackSpeed", "1"))
                speed = value if math.isfinite(value) and abs(value) < 100_000 and value != 1 else None
            except ValueError:
                pass
        return {
            "name": (name or "未命名片段")[:240], "path": path[:2048] if path else None, "sequence": nested,
            "source_in": _seconds(body.findtext("InPoint", "0")) if body is not None else None,
            "source_out": _seconds(body.findtext("OutPoint")) if body is not None else None,
            "muted": _flag(item, "IsMuted"), "speed": speed, "kind": "clip",
        }

    def items(self, track, checkpoint):
        result = []
        for container, inner in (("ClipItems", "ClipTrackItem"), ("TransitionItems", "TransitionTrackItem")):
            for reference in track.findall(f"{container}/TrackItems/TrackItem"):
                checkpoint()
                # 对象表的引用与轨道项顺序独立，按时间码显示片段和转场。
                node = self.resolve(reference, ".")
                item = node.find(inner) if node is not None else None
                time = item.find("TrackItem") if item is not None else None
                if time is None:
                    continue
                start = _seconds(time.findtext("Start", "0"))
                end = _seconds(time.findtext("End"))
                if start is None or end is None or end < start:
                    continue
                info = self.clip(item) if inner == "ClipTrackItem" else {
                    "name": (item.findtext("DisplayName") or item.findtext("MatchName") or "转场")[:240],
                    "kind": "transition",
                }
                result.append({**info, "start": start, "end": end})
        return sorted(result, key=lambda item: (item["start"], item["kind"], item["end"]))

    def timeline(self, index, checkpoint):
        sequence = self.sequences[index]
        tracks = []
        width = height = fps = frame_ticks = None
        for group in sequence.findall("TrackGroups/TrackGroup"):
            checkpoint()
            target = self.resolve(group, "Second")
            kind = TRACK_GROUPS.get(target.tag) if target is not None else None
            if kind is None:
                continue
            if kind == "V":
                frame_ticks = _integer(target.findtext("TrackGroup/FrameRate"))
                if frame_ticks is not None and 0 < frame_ticks <= TICKS_PER_SECOND * 60:
                    fps = round(TICKS_PER_SECOND / frame_ticks, 6)
                else:
                    frame_ticks = None
                rectangle = [_integer(part) for part in target.findtext("FrameRect", "").split(",")]
                if len(rectangle) == 4 and all(value is not None for value in rectangle):
                    width = max(0, rectangle[2] - rectangle[0]) or None
                    height = max(0, rectangle[3] - rectangle[1]) or None
            for position, reference in enumerate(target.findall("TrackGroup/Tracks/Track")):
                checkpoint()
                track = self.resolve(reference, ".")
                if track is None:
                    continue
                track_number = _integer(reference.get("Index"))
                number = (track_number if track_number is not None and track_number >= 0 else position) + 1
                body = track.find("ClipTrack")
                if body is None:
                    continue
                tracks.append({
                    "label": f"{kind}{number}", "kind": kind, "number": number,
                    "locked": _flag(body, "Track/IsLocked"), "muted": _flag(body, "Track/IsMuted"),
                    "items": self.items(body, checkpoint),
                })
        duration = max((item["end"] for track in tracks for item in track["items"]), default=0)
        tracks.sort(key=lambda track: ({"V": 0, "A": 1, "CC": 2}[track["kind"]],
                                       -track["number"] if track["kind"] == "V" else track["number"]))
        return {
            "id": index, "name": self.name(index), "tracks": tracks, "duration": duration,
            "width": width, "height": height, "frame_rate": fps, "frame_ticks": frame_ticks,
            "timecode_start": _seconds(sequence.findtext("Node/Properties/MZ.ZeroPoint", "0")),
        }

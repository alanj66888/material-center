"""读取 After Effects 合成及时间线；原工程只读。"""

from functools import lru_cache
from io import BytesIO
import json
import math
from pathlib import Path
import struct
from threading import Lock

from design_previews import PREVIEW_BYTES, parse_project_xml


_LOCK = Lock()
_NESTED_CHUNKS = {"tdsn", "pdnm", "fnam"}


def _fourcc(tag):
    if not 1 <= len(tag) <= 4 or not tag.isascii():
        raise ValueError("无效的 After Effects 数据块")
    return tag.ljust(4).encode("ascii")


def _tag(node):
    return node.tag.rsplit("}", 1)[-1]


def _write_chunk(output, name, body):
    output.write(struct.pack(">4sI", name, len(body)))
    output.write(body)
    if len(body) % 2:
        output.write(b"\0")


def _write_xml_chunk(output, node, depth=0):
    if depth >= 64:
        raise ValueError("After Effects 工程层次过深")
    tag = _tag(node)
    if tag == "string":
        _write_chunk(output, b"Utf8", (node.text or "").encode("utf-8"))
    elif tag == "fileReference":
        alias = dict(node.attrib)
        for name in ("ascendcount_base", "ascendcount_target"):
            if name in alias:
                alias[name] = int(alias[name])
        platform = alias.get("platform", "")
        if platform:
            alias["platform"] = {"Win": 1, "Mac": 2}.get(platform, platform)
            if isinstance(alias["platform"], str) and alias["platform"].isdecimal():
                alias["platform"] = int(alias["platform"])
        alias["target_is_folder"] = alias.get("target_is_folder") in {"1", "true", "True"}
        _write_chunk(output, b"alas", json.dumps(alias, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    elif tag in {"numS", "ppSn"} and "bdata" not in node.attrib:
        text = next((child.text for child in node if _tag(child) == "string"), None) or "0"
        value = struct.pack(">I", int(text) % 2**32) if tag == "numS" else struct.pack(">d", float(text))
        _write_chunk(output, _fourcc(tag), value)
    elif len(tag) <= 4:
        marker = _fourcc(tag)
        if "bdata" in node.attrib:
            data = bytes.fromhex(node.attrib["bdata"])
            _write_chunk(output, b"LIST" if tag == "btdk" else marker, marker + data if tag == "btdk" else data)
        else:
            # 四字符列表和嵌套数据项在 XML 中保留子节点，复用同一个二进制读取器。
            start = output.tell()
            if tag in _NESTED_CHUNKS:
                output.write(marker + bytes(4))
            else:
                output.write(b"LIST" + bytes(4) + marker)
            for child in node:
                _write_xml_chunk(output, child, depth + 1)
            end = output.tell()
            output.seek(start + 4)
            output.write(struct.pack(">I", end - start - 8))
            output.seek(end)


def _aepx_binary(payload):
    root = parse_project_xml(payload)
    if _tag(root) != "AfterEffectsProject":
        raise ValueError("无法识别此 After Effects XML 工程")
    output = BytesIO()
    output.write(b"RIFX" + bytes(4) + b"Egg!")
    xmp = ""
    for node in root:
        if _tag(node) == "ProjectXMPMetadata":
            xmp = node.text or ""
        else:
            _write_xml_chunk(output, node)
    chunk_end = output.tell()
    output.seek(4)
    output.write(struct.pack(">I", chunk_end - 8))
    output.seek(chunk_end)
    output.write(xmp.encode("utf-8"))
    output.seek(0)
    return output


@lru_cache(maxsize=1)
def _read_project(path, version):
    from py_aep.binary.chunk import read_aep
    from py_aep.binary.utils import ChunkNotFoundError
    from py_aep.parsers.project import parse_project

    with Path(path).open("rb") as source:
        payload = source.read(PREVIEW_BYTES + 1)
    if len(payload) > PREVIEW_BYTES:
        raise ValueError("After Effects 工程超过可浏览大小，请打开原工程")
    try:
        if payload.startswith(b"RIFX"):
            source = BytesIO(payload)
        else:
            source = _aepx_binary(payload)
        tree, xmp = read_aep(source, defer_list_types=frozenset({"Layr"}))
        return parse_project(tree, xmp, str(path))
    except (AssertionError, AttributeError, ChunkNotFoundError, EOFError, IndexError, KeyError,
            RecursionError, TypeError, ValueError, struct.error) as error:
        raise ValueError("无法读取此版本的 After Effects 工程时间线") from error


def _project(path):
    stat = path.stat()
    if stat.st_size > PREVIEW_BYTES:
        raise ValueError("After Effects 工程超过可浏览大小，请打开原工程")
    return _read_project(path, (stat.st_mtime_ns, stat.st_size))


def project_summary(path):
    from py_aep import FootageItem

    with _LOCK:
        project = _project(path)
        compositions = project.compositions
        footage = [item for item in project.items.values() if isinstance(item, FootageItem) and item.file]
        return {
            "composition_count": len(compositions),
            "composition_names": [item.name[:160] for item in compositions[:24]],
            "project_sources": [str(item.file)[:1024] for item in footage[:24]],
            "source_count": len(footage),
        }


def _seconds(value):
    return round(value, 6) if math.isfinite(value) else None


def _composition_details(comp):
    names = []
    seen = set()
    folder = comp.parent_folder
    while folder is not None and folder.parent_folder is not None and folder.id not in seen:
        seen.add(folder.id)
        names.append(folder.name[:160])
        folder = folder.parent_folder
    return {
        "id": comp.id, "name": comp.name[:160], "folder": " / ".join(reversed(names)),
        "width": comp.width, "height": comp.height, "duration": _seconds(comp.duration),
        "frame_rate": _seconds(comp.frame_rate), "display_start": _seconds(comp.display_start_time),
    }


def _timeline_layer(number, layer):
    from py_aep import CompItem, FootageItem, SolidSource

    source = getattr(layer, "source", None)
    nested = isinstance(source, CompItem)
    kind = type(layer).__name__.removesuffix("Layer").lower()
    if layer.null_layer:
        kind = "null"
    elif layer.adjustment_layer:
        kind = "adjustment"
    elif nested:
        kind = "composition"
    elif isinstance(source, FootageItem):
        kind = "solid" if isinstance(source.main_source, SolidSource) else "footage"
    path = source.file if isinstance(source, FootageItem) else None
    return {
        "id": layer.id, "number": number, "name": layer.name[:240], "kind": kind, "enabled": layer.enabled,
        "in_point": _seconds(layer.in_point), "out_point": _seconds(layer.out_point),
        "source_composition": source.id if nested else None,
        "source_path": str(path)[:2048] if path else None,
    }


def inspect_project(path, composition, checkpoint):
    from py_aep import CompItem, MarkerValue

    with _LOCK:
        checkpoint()
        project = _project(path)
        if composition is None:
            result = []
            for item in project.compositions:
                checkpoint()
                result.append(_composition_details(item))
            return result
        comp = project.items.get(composition)
        if not isinstance(comp, CompItem):
            raise ValueError("此工程中没有对应的合成")
        layers = []
        for number, layer in enumerate(comp.layers, 1):
            checkpoint()
            layers.append(_timeline_layer(number, layer))
        markers = []
        marker = comp.marker_property
        if marker is not None:
            for frame in marker.keyframes:
                checkpoint()
                value = frame.value
                if isinstance(value, MarkerValue):
                    markers.append({"time": _seconds(frame.time), "name": value.comment[:240]})
        return {**_composition_details(comp), "layers": layers, "markers": markers}


def _render_selection(path, composition, offset):
    from py_aep import CompItem, PostRenderAction, RQItemStatus

    with _LOCK:
        project = _project(path)
        comp = project.items.get(composition)
        if not isinstance(comp, CompItem) or comp.frame_rate <= 0:
            raise ValueError("所选合成或帧超出工程范围")
        count = max(1, round(comp.duration * comp.frame_rate))
        if offset is not None and not 0 <= offset < count:
            raise ValueError("所选合成或帧超出工程范围")
        queued = [(index, item) for index, item in enumerate(project.render_queue.items, 1) if item.comp.id == comp.id]
        active = next(((index, item) for index, item in queued if item.status == RQItemStatus.QUEUED), None)
        selected = [active] if active else queued
        for _, item in selected:
            modules = item.output_modules
            # 已入队的合成可能有多份输出或替换素材等后处理。单帧预览只使用单输出项。
            if len(modules) != 1 or modules[0].post_render_action != PostRenderAction.NONE:
                raise ValueError("该合成的渲染队列含多个输出或后处理，请在 After Effects 中生成预览")
        if active:
            selector = ["-rqindex", str(active[0])]
        elif not comp.name or comp.name.startswith("-") or sum(
            other.name.casefold() == comp.name.casefold() for other in project.compositions
        ) != 1:
            raise ValueError("无法按名称唯一选择合成。可在 After Effects 中将所需合成加入渲染队列后再生成预览")
        else:
            selector = ["-comp", comp.name]
        start = int(comp.display_start_frame)
        if offset is None:
            return selector, start, start + count - 1, comp.frame_rate
        return selector, start + offset


def render_target(path, composition, offset):
    return _render_selection(path, composition, offset)


def render_span(path, composition):
    return _render_selection(path, composition, None)

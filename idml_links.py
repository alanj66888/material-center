"""按索引解析 IDML 链接和预览所用的素材版本。"""

from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile


LINK_LIMIT = 1024
XML_LIMIT = 32 * 1024**2
XML_TOTAL_LIMIT = 128 * 1024**2
PLACED_ITEMS = {"Image", "PDF", "EPS", "EPSImage", "ImportedPage", "PICT", "SVG", "WMF"}
WINDOWS_DRIVE = re.compile(r"^/?[A-Za-z]:/")


def unpack_link_location(uri):
    if not uri or len(uri) > 4096:
        return None
    # 保留 XML 内的原始 URI 作为渲染键，仅在索引查找时解析路径。
    normalized = uri.replace("\\", "/")
    try:
        if WINDOWS_DRIVE.match(normalized):
            value, host = normalized, ""
        else:
            parts = urlsplit(normalized)
            if parts.scheme not in {"", "file"} or parts.query or parts.fragment:
                return None
            value, host = parts.path, parts.netloc
    except ValueError:
        return None
    value = unquote(value).replace("\\", "/")
    if host and host.casefold() != "localhost":
        value = f"//{host}/{value.lstrip('/')}"
    elif WINDOWS_DRIVE.match(value):
        value = value.lstrip("/")
    if not value or any(ord(char) < 32 for char in value):
        return None
    name = value.rsplit("/", 1)[-1]
    if not name or name in {".", ".."} or ":" in name:
        return None
    return value, name


def idml_resource_uris(path, checkpoint=None):
    uris = set()
    budget = XML_TOTAL_LIMIT
    try:
        with ZipFile(path) as package:
            for member in package.infolist():
                if not member.filename.startswith(("Spreads/", "MasterSpreads/", "Stories/")) or not member.filename.endswith(".xml"):
                    continue
                if member.file_size > min(XML_LIMIT, budget):
                    break
                budget -= member.file_size
                if checkpoint:
                    checkpoint()
                with package.open(member) as xml:
                    for index, (_, element) in enumerate(ET.iterparse(xml, events=("end",))):
                        if checkpoint and index % 256 == 0:
                            checkpoint()
                        tag = element.tag.rsplit("}", 1)[-1]
                        if (tag == "Link" or tag in PLACED_ITEMS) and element.get("StoredState") != "Embedded":
                            uri = element.get("LinkResourceURI") or (element.get("href") if tag in PLACED_ITEMS else None)
                            if uri and unpack_link_location(uri):
                                uris.add(uri)
                                if len(uris) >= LINK_LIMIT:
                                    return sorted(uris)
                        element.clear()
    except (BadZipFile, ET.ParseError, RuntimeError):
        # 目录或单页损坏时，保留已读取的链接，交由现有页面解码器处理错误。
        pass
    return sorted(uris)


def indexed_link_paths(project, root, uri):
    if not (location := unpack_link_location(uri)):
        return ()
    value, name = location
    root = Path(root)
    folder = Path(project).parent
    # 原路径仍在同一素材库时优先使用它。不同工作站的绝对路径可通过打包目录重新定位。
    first = Path(value)
    if not first.is_absolute():
        first = folder / value if not value.startswith("/") and not WINDOWS_DRIVE.match(value) else None
    candidates = (first, folder / "Links" / name, folder / "links" / name, folder / name)
    paths = []
    for candidate in candidates:
        if candidate is None:
            continue
        absolute = Path(os.path.abspath(candidate))
        if absolute.is_relative_to(root) and absolute != root and absolute != Path(project):
            paths.append(str(absolute))
    return tuple(dict.fromkeys(paths))


def bind_idml_previews(connection, rows, *, for_render=False):
    documents = {row["path"]: row for row in rows if row["ext"] == "idml"}
    if not documents:
        return
    for row in documents.values():
        for key in ("idml_references_pending", "idml_revision", "idml_resource_watch", "idml_linked_assets"):
            row.pop(key, None)
    references = {}
    candidates = defaultdict(set)
    identifiers = tuple(documents)
    for start in range(0, len(identifiers), 400):
        batch = identifiers[start:start + 400]
        slots = ",".join("?" for _ in batch)
        for asset, root_id, root, stored in connection.execute(
            "SELECT f.path,f.root,r.path,d.uris FROM files f JOIN roots r ON r.id=f.root "
            "LEFT JOIN idml_dependencies d ON d.asset=f.id AND d.modified IS f.modified "
            f"AND d.size IS f.size AND d.identity IS f.source_identity WHERE f.path IN ({slots})", batch,
        ):
            row = documents[asset]
            row["idml_references_pending"] = stored is None
            if stored is None:
                continue
            paths = {uri: indexed_link_paths(row["path"], root, uri) for uri in json.loads(stored)}
            paths = {uri: options for uri, options in paths.items() if options}
            if paths:
                references[asset] = (root_id, root, paths)
                candidates[root_id].update(path for options in paths.values() for path in options)
    versions = {}
    for root_id, paths in candidates.items():
        paths = tuple(paths)
        for start in range(0, len(paths), 400):
            batch = paths[start:start + 400]
            slots = ",".join("?" for _ in batch)
            for path, modified, size, identity in connection.execute(
                f"SELECT path,modified,size,source_identity FROM files WHERE root=? AND missing=0 AND path IN ({slots})",
                (root_id, *batch),
            ):
                versions[root_id, path] = [modified, size, identity]
    for asset, (root_id, root, paths) in references.items():
        row = documents[asset]
        resolved = {}
        watch = {}
        for uri, options in paths.items():
            for path in options:
                version = versions.get((root_id, path))
                if for_render:
                    watch[Path(path).relative_to(root).as_posix()] = version
                if version is not None:
                    resolved[uri] = (path, *version)
                    break
        revision = [(uri, resolved.get(uri)) for uri in sorted(paths)]
        row["idml_revision"] = hashlib.sha256(json.dumps(revision, ensure_ascii=False).encode("utf-8")).hexdigest()
        if for_render:
            row["idml_resource_watch"] = watch
            row["idml_linked_assets"] = {"root": root, "files": resolved}

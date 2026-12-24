"""读取 glTF 的本地资源，并将外部引用纳入素材索引。"""

import base64
import binascii
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import unquote, unquote_to_bytes, urlsplit

from source_identity import source_identity


MAX_BUFFER_BYTES = 32 << 20
MAX_GLTF_JSON = 48 << 20
MAX_RESOURCES = 256


class GltfResourceChanged(ValueError):
    """源模型的外部资源与索引版本不一致。"""


def read_gltf(path):
    with open(path, "rb") as source:
        data = source.read(MAX_GLTF_JSON + 1)
    if not data or len(data) > MAX_GLTF_JSON:
        raise ValueError("glTF 工程数据超出预览范围")
    document = json.loads(data)
    if not isinstance(document, dict) or (document.get("asset") or {}).get("version") != "2.0":
        raise ValueError("需要 glTF 2.0 工程")
    return document


def local_uri_path(path, uri, library=None):
    """从 URI 得到源目录内的路径。此步骤只处理字符串。"""
    if not isinstance(uri, str) or not uri or len(uri) > 4096:
        raise ValueError("glTF 资源路径无效")
    parts = urlsplit(uri)
    relative = unquote(parts.path, errors="strict")
    if (parts.scheme or parts.netloc or parts.query or parts.fragment or not relative
            or relative.startswith("/") or any(character in relative for character in "\\:\x00")
            or any(ord(character) < 32 for character in relative)):
        raise ValueError("glTF 预览仅使用素材库内的本地资源")
    model = Path(os.path.abspath(path))
    root = Path(os.path.abspath(library)) if library else model.parent
    target = Path(os.path.abspath(model.parent / relative))
    if not target.is_relative_to(root) or target == root:
        raise ValueError("glTF 引用超出素材库目录")
    return target


def gltf_resource_uris(path, library=None):
    """扫描时只登记引用，不读取贴图或网格缓冲。"""
    try:
        document = read_gltf(path)
        resources = (*document.get("buffers", ()), *document.get("images", ()))
        if len(resources) > MAX_RESOURCES:
            return ()
        result = []
        for section in resources:
            uri = section.get("uri")
            if not uri or not isinstance(uri, str) or uri.startswith("data:"):
                continue
            try:
                local_uri_path(path, uri, library)
            except (ValueError, UnicodeError):
                continue
            result.append(uri)
        return sorted(set(result))
    except OSError:
        return None
    except (ValueError, UnicodeError, AttributeError, TypeError, RecursionError):
        return ()


def bind_linked_previews(connection, rows):
    from usd_previews import USD_LAYERS

    models = {file["path"]: file for file in rows if file["ext"] in USD_LAYERS | {"gltf", "fbx"}}
    if not models:
        return
    references = {}
    model_paths = tuple(models)
    for start in range(0, len(model_paths), 400):
        batch = model_paths[start:start + 400]
        slots = ",".join("?" for _ in batch)
        for model, root, extension, stored in connection.execute(
            "SELECT f.path,r.path,f.ext,CASE f.ext WHEN 'fbx' THEN b.uris ELSE d.uris END "
            "FROM files f JOIN roots r ON r.id=f.root "
            "LEFT JOIN gltf_dependencies d ON d.asset=f.id "
            "LEFT JOIN fbx_dependencies b ON b.asset=f.id AND b.modified IS f.modified "
            "AND b.size IS f.size AND b.identity IS f.source_identity "
            f"WHERE f.path IN ({slots})", batch
        ):
            prefix = "usd" if extension in USD_LAYERS else extension
            models[model][f"{prefix}_root"] = root
            if extension == "fbx":
                models[model]["fbx_references_pending"] = stored is None
                models[model]["fbx_versions"] = {}
            if not stored:
                continue
            resources = {}
            for uri in json.loads(stored):
                try:
                    resources[uri] = str(local_uri_path(model, uri, root))
                except ValueError:
                    continue
            if resources:
                references[model] = resources
    paths = tuple({path for resources in references.values() for path in resources.values()})
    versions = {}
    for start in range(0, len(paths), 400):
        batch = paths[start:start + 400]
        slots = ",".join("?" for _ in batch)
        for path, modified, size, identity in connection.execute(
            f"SELECT path,modified,size,source_identity FROM files WHERE missing=0 AND path IN ({slots})",
            batch,
        ):
            versions[path] = [modified, size, identity]
    for model, resources in references.items():
        revisions = {uri: versions[path] for uri, path in resources.items() if path in versions}
        combined = [(uri, revisions.get(uri)) for uri in sorted(resources)]
        extension = models[model]["ext"]
        prefix = "usd" if extension in USD_LAYERS else extension
        models[model][f"{prefix}_versions"] = revisions
        if prefix == "fbx":
            root = Path(models[model]["fbx_root"])
            models[model]["fbx_texture_watch"] = {
                Path(path).relative_to(root).as_posix(): versions.get(path) for path in resources.values()
            }
        else:
            root = Path(models[model][f"{prefix}_root"])
            models[model]["gltf_resource_watch"] = {
                Path(path).relative_to(root).as_posix(): versions.get(path) for path in resources.values()
            }
        models[model][f"{prefix}_revision"] = hashlib.sha256(
            json.dumps(combined, ensure_ascii=False).encode("utf-8")
        ).hexdigest()


class GltfResources:
    def __init__(self, path, library, versions, checkpoint, *, format_name="glTF"):
        self.path = Path(path)
        self.library = library
        self.versions = versions or {}
        self.checkpoint = checkpoint
        self.root = None
        self.format_name = format_name

    def read(self, uri, maximum):
        if not isinstance(uri, str) or maximum < 1:
            raise ValueError("glTF 缓冲声明无效")
        if self.checkpoint:
            self.checkpoint()
        if uri.startswith("data:"):
            marker, separator, payload = uri.partition(",")
            if (not separator or len(marker) > 128 or len(payload) > 3 * maximum + 8):
                raise ValueError("glTF 内嵌资源超出预览范围")
            try:
                decoded = unquote_to_bytes(payload)
                if marker.endswith(";base64"):
                    decoded = base64.b64decode(decoded, validate=True)
            except (ValueError, binascii.Error) as error:
                raise ValueError("glTF 内嵌资源不可读") from error
            if not decoded or len(decoded) > maximum:
                raise ValueError("glTF 内嵌资源超出预览范围")
            return decoded
        target = local_uri_path(self.path, uri, self.library)
        if self.root is None:
            self.root = Path(self.library or self.path.parent).resolve(strict=True)
        resolved = target.resolve(strict=True)
        if not resolved.is_relative_to(self.root):
            raise ValueError("glTF 引用超出素材库目录")
        with resolved.open("rb") as source:
            first = os.fstat(source.fileno())
            if not 0 < first.st_size <= maximum:
                raise ValueError("glTF 资源超出预览范围")
            expected = self.versions.get(uri)
            if expected:
                modified, size, identity = expected
                if first.st_size != size or abs(first.st_mtime - modified) > 1e-6 or (
                    identity and source_identity(first) != identity
                ):
                    raise GltfResourceChanged(f"{self.format_name} 引用的素材已变化，请刷新目录")
            data = source.read(maximum + 1)
            observed = os.fstat(source.fileno())
        if len(data) != first.st_size or observed.st_mtime_ns != first.st_mtime_ns:
            raise GltfResourceChanged(f"{self.format_name} 引用的素材在读取期间已变化")
        return data

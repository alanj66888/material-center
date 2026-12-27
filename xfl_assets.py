"""从索引快照定位未压缩 XFL 工程的符号与位图资源。"""

import hashlib
import json
import os
from pathlib import Path

from source_identity import source_identity


MAX_RESOURCES = 4096


def bind_xfl_assets(connection, rows, *, for_render=False):
    snapshots = {}
    for row in rows:
        if row["ext"] != "xfl":
            continue
        row.pop("xfl_assets_revision", None)
        row.pop("xfl_assets", None)
        if not row.get("xfl_document"):
            continue
        parent = Path(row["path"]).parent
        if parent not in snapshots:
            resources = {}
            for directory in ("LIBRARY", "bin"):
                prefix = str(parent / directory) + os.sep
                end = prefix[:-1] + chr(ord(os.sep) + 1)
                for path, modified, size, identity in connection.execute(
                    "SELECT path,modified,size,source_identity FROM files "
                    "WHERE missing=0 AND path>=? AND path<? ORDER BY path LIMIT ?",
                    (prefix, end, MAX_RESOURCES + 1 - len(resources)),
                ):
                    relative = Path(path).relative_to(parent).as_posix()
                    resources[relative] = (modified, size, identity)
                if len(resources) > MAX_RESOURCES:
                    break
            if len(resources) > MAX_RESOURCES:
                snapshots[parent] = "over-limit", {}
            else:
                encoded = json.dumps(resources, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                snapshots[parent] = hashlib.sha256(encoded).hexdigest(), resources
        revision, resources = snapshots[parent]
        if resources or revision == "over-limit":
            row["xfl_assets_revision"] = revision
        if for_render:
            row["xfl_assets"] = resources


class XflAssets:
    def __init__(self, parent, versions):
        self.parent = parent
        self.versions = versions
        self.resolved = None

    def read(self, member, limit):
        from design_previews import DesignPreviewUnavailable

        modified, size, identity = self.versions[member]
        if not 0 < size <= limit:
            raise DesignPreviewUnavailable("Animate 图库资源超出预览范围")
        if self.resolved is None:
            self.resolved = self.parent.resolve(strict=True)
        target = (self.parent / member).resolve(strict=True)
        if not target.is_relative_to(self.resolved):
            raise DesignPreviewUnavailable("Animate 图库引用超出工程目录")
        with target.open("rb") as source:
            first = os.fstat(source.fileno())
            if first.st_size != size or abs(first.st_mtime - modified) > 1e-6 or (identity and source_identity(first) != identity):
                raise ValueError("Animate 图库资源已变化，请刷新目录后重试")
            payload = source.read(limit + 1)
            last = os.fstat(source.fileno())
        if len(payload) != size or last.st_size != size or last.st_mtime_ns != first.st_mtime_ns:
            raise ValueError("Animate 图库资源在读取期间已变化")
        return payload

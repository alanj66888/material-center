"""每张封面通过 NAS 的排他目录协调，只发布未经审核的标签建议。"""

from contextlib import suppress
import json
import os
from pathlib import Path
import stat

from library_features import atomic_json, metadata_path


TEAM_DIRECTORY = "ai-suggestions-v1"


class SharedSuggestions:
    def __init__(self, root, verify=lambda: None):
        self.root = Path(root)
        self.verify = verify
        self.verify()
        if not self.root.is_dir():
            raise OSError("团队素材库离线")
        self.directory = metadata_path(self.root, TEAM_DIRECTORY)
        self.directory_members = {}
        self.indexed_missing = not self.directory.is_dir()

    @staticmethod
    def safe(path):
        try:
            mode = path.lstat().st_mode
            if not stat.S_ISDIR(mode):
                raise ValueError("团队识别缓存目录格式错误")
        except FileNotFoundError:
            pass
        return path

    def slot(self, key):
        prefix = self.safe(self.directory / key[:2])
        return prefix / key

    def existing(self, key, *, indexed=False):
        if not indexed and not self.root.is_dir():
            raise OSError("团队素材库离线")
        if indexed:
            if self.indexed_missing:
                return False, None
            shard = key[:2]
            path = self.directory / shard / key
            if shard not in self.directory_members:
                try:
                    with os.scandir(self.safe(path.parent)) as entries:
                        self.directory_members[shard] = {entry.name for entry in entries}
                except FileNotFoundError:
                    self.directory_members[shard] = set()
            if key not in self.directory_members[shard]:
                return False, None
        else:
            path = self.slot(key)
        self.safe(path)
        result = path / "result.json"
        try:
            if not stat.S_ISREG(result.lstat().st_mode):
                raise ValueError("团队识别缓存内容格式错误")
            with result.open("rb") as file:
                payload = file.read(4097)
        except FileNotFoundError:
            return path.is_dir(), None
        if len(payload) > 4096:
            raise ValueError("团队识别缓存过大")
        record = json.loads(payload)
        tags = record.get("tags") if isinstance(record, dict) and record.get("schema") == 1 else None
        if (not isinstance(tags, list) or len(tags) > 6 or any(
            not isinstance(tag, str) or not 1 <= len(tag) <= 32 or not tag.isprintable() or
            "," in tag or "，" in tag or tag != tag.strip() for tag in tags
        )):
            raise ValueError("团队识别缓存内容格式错误")
        return True, tags

    def acquire(self, key):
        self.verify()
        if not self.root.is_dir():
            raise OSError("团队素材库离线")
        parent = metadata_path(self.root, TEAM_DIRECTORY, key[:2], create=True)
        path = parent / key
        try:
            path.mkdir()
        except FileExistsError:
            return None
        self.indexed_missing = False
        if key[:2] in self.directory_members:
            self.directory_members[key[:2]].add(key)
        return path

    def recover(self, key, tags):
        self.verify()
        path = self.slot(key)
        present, previous = self.existing(key)
        if previous is not None:
            return True
        if not present:
            path = self.acquire(key)
        if path is not None:
            self.publish(path, tags)
            return True
        return False

    def publish(self, path, tags):
        self.verify()
        self.safe(path)
        atomic_json(path / "result.json", {"schema": 1, "tags": tags})

    @staticmethod
    def release_unstarted(paths):
        for path in paths:
            with suppress(OSError):
                path.rmdir()

"""NAS-safe tag operations and a recoverable, per-library file recycle bin."""

import ctypes
import errno
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import sqlite3
import stat
import struct
import sys
import threading
import time
import unicodedata
import uuid

from source_identity import source_identity

LOCK = threading.RLock()
EVENT_CACHE = {}
META = ".material-center"
MOVE_UNSUPPORTED = {errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL}
TRASH_VIEW_FIELDS = {"id", "root", "root_name", "root_path", "payload", "directory"}
TAG_EVENT_NAME = re.compile(r"[0-9a-f]{32}\.json")


def labels(value):
    return list(
        dict.fromkeys(
            tag.strip() for tag in re.split("[,，]", str(value)) if tag.strip()
        )
    )


def relative(value):
    path = PurePosixPath(value)
    if not value or path.is_absolute() or ".." in path.parts or "\\" in value:
        raise ValueError("素材相对路径无效")
    return unicodedata.normalize("NFC", path.as_posix())


def atomic_json(path, value, *, before_commit=None):
    temporary = path.parent / ("." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as output:
            json.dump(value, output, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
        if before_commit is not None:
            before_commit()
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def mac_volume_attributes(libc, path, attributes, words):
    attrs = struct.pack("=HHIIIII", 5, 0, 0, 0x80000000 | attributes, 0, 0, 0)
    data = (ctypes.c_uint32 * (1 + words))()
    getattrlist = libc.getattrlist
    getattrlist.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_ulong,
    ]
    if getattrlist(os.fsencode(path), attrs, data, ctypes.sizeof(data), 0) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), path)
    if data[0] != ctypes.sizeof(data):
        raise OSError(errno.EIO, "无法读取卷属性", path)
    return data[1:]


def is_network_root(path):
    if sys.platform == "win32":
        drive = PureWindowsPath(path).drive
        if not drive:
            return False
        if drive.startswith("\\\\"):
            # 普通 UNC 和长路径 UNC 是网络路径；长路径盘符仍需查驱动器类型。
            extended = "\\\\?\\"
            if not drive.startswith(extended) or drive.upper().startswith(
                extended + "UNC\\"
            ):
                return True
            drive = drive[len(extended) :]
        return ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") == 4
    if sys.platform == "darwin":
        try:
            (flags,) = mac_volume_attributes(
                ctypes.CDLL(None, use_errno=True), path, 0x4000, 1
            )
        except OSError:
            return False
        # ATTR_VOL_MOUNTFLAGS 未设置 MNT_LOCAL 时，卷来自网络。
        return not bool(flags & 0x1000)
    return False


def mac_supports_exclusive_rename(libc, path):
    # 先确认卷声明支持排他重命名。
    data = mac_volume_attributes(libc, path, 0x20000, 8)
    # 四个能力位图和四个有效位图；索引 1 对应接口能力。
    exclusive = 0x00080000
    return bool(data[1] & data[5] & exclusive)


def rename_without_replacing(source, target):
    if os.name == "nt":
        os.rename(source, target)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename = getattr(libc, "renamex_np", None)
        if rename is None or not mac_supports_exclusive_rename(libc, target.parent):
            raise OSError(errno.ENOTSUP, "此卷不支持排他重命名")
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        result = rename(os.fsencode(source), os.fsencode(target), 0x00000004)
    elif sys.platform.startswith("linux"):
        rename = getattr(libc, "renameat2", None)
        if rename is None:
            raise OSError(errno.ENOTSUP, "此系统不支持排他重命名")
        rename.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        result = rename(-100, os.fsencode(source), -100, os.fsencode(target), 1)
    else:
        raise OSError(errno.ENOTSUP, "此系统不支持排他重命名")
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), target)


def retry_sharing_violation(operation, *arguments):
    for delay in (0.025, 0.05, 0.1, 0.2, None):
        try:
            return operation(*arguments)
        except OSError as error:
            if getattr(error, "winerror", None) != 32 or delay is None:
                raise
            # Windows 上的缩略图或预览可能刚释放文件，短暂等待同一操作重试。
            time.sleep(delay)


def restore_stamp(status):
    # 跨系统同步使用毫秒精度，兼容共享盘客户端的时间精度差异。
    return [status.st_size, status.st_mtime_ns // 1_000_000]


def metadata_path(root, *parts, create=False):
    base = Path(root).resolve()
    current = base
    for component in (META, *parts):
        current = current / component
        if current.is_symlink() or not current.resolve().is_relative_to(base):
            raise ValueError("素材库管理目录包含不安全链接")
        if create:
            current.mkdir(exist_ok=True)
    return current


def initialize(connection):
    connection.executescript(
        """CREATE TABLE IF NOT EXISTS shared_roots(
        root INTEGER PRIMARY KEY, enabled INTEGER DEFAULT 0, bootstrapped INTEGER DEFAULT 0,
        error TEXT DEFAULT '', sync_signature TEXT, tag_index_ready INTEGER NOT NULL DEFAULT 0);"""
    )
    columns = {row[1] for row in connection.execute("PRAGMA table_info(shared_roots)")}
    if "sync_signature" not in columns:
        connection.execute("ALTER TABLE shared_roots ADD COLUMN sync_signature TEXT")
    if "tag_index_ready" not in columns:
        connection.execute(
            "ALTER TABLE shared_roots ADD COLUMN tag_index_ready INTEGER NOT NULL DEFAULT 0"
        )
    if "rating" not in {row[1] for row in connection.execute("PRAGMA table_info(files)")}:
        connection.execute("ALTER TABLE files ADD COLUMN rating INTEGER NOT NULL DEFAULT 0 CHECK(rating BETWEEN 0 AND 5)")
        connection.execute("UPDATE shared_roots SET tag_index_ready=0")
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS pending_tag_moves(
          root INTEGER NOT NULL, file INTEGER NOT NULL, old_path TEXT NOT NULL,
          new_path TEXT NOT NULL, size INTEGER NOT NULL, modified REAL NOT NULL,
          PRIMARY KEY(root,file,old_path)
        ) WITHOUT ROWID;
        CREATE TRIGGER IF NOT EXISTS pending_tag_moves_forget AFTER DELETE ON roots
        BEGIN
          DELETE FROM pending_tag_moves WHERE root=OLD.id;
        END;
        CREATE TABLE IF NOT EXISTS shared_tag_events(
          root INTEGER NOT NULL, name TEXT NOT NULL, PRIMARY KEY(root,name)
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS shared_tag_states(
          root INTEGER NOT NULL, path TEXT NOT NULL, state TEXT NOT NULL,
          PRIMARY KEY(root,path)
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS shared_tag_paths(
          root INTEGER NOT NULL, path TEXT NOT NULL, file INTEGER NOT NULL,
          PRIMARY KEY(root,path,file)
        ) WITHOUT ROWID;
        CREATE TRIGGER IF NOT EXISTS shared_tags_forget AFTER DELETE ON shared_roots
        BEGIN
          DELETE FROM shared_tag_events WHERE root=OLD.root;
          DELETE FROM shared_tag_states WHERE root=OLD.root;
          DELETE FROM shared_tag_paths WHERE root=OLD.root;
        END;
        """
    )
    if "source_identity" not in {row[1] for row in connection.execute("PRAGMA table_info(pending_tag_moves)")}:
        connection.execute("ALTER TABLE pending_tag_moves ADD COLUMN source_identity TEXT")
    # 新入库的路径可能已有共享标签，随索引写入一起标记为待同步。
    connection.executescript(
        """
        CREATE TRIGGER IF NOT EXISTS shared_tags_new_file AFTER INSERT ON files
        BEGIN
          UPDATE shared_roots SET sync_signature=NULL
          WHERE root=NEW.root AND sync_signature IS NOT NULL;
        END;
        CREATE TRIGGER IF NOT EXISTS shared_tags_changed_path
        AFTER UPDATE OF root,path ON files WHEN NEW.root!=OLD.root OR NEW.path!=OLD.path
        BEGIN
          UPDATE shared_roots SET sync_signature=NULL
          WHERE root=NEW.root AND sync_signature IS NOT NULL;
        END;
        """
    )


def event_signature(names):
    return sha256("".join(sorted(names)).encode("ascii")).hexdigest()


def normalized_asset_stat(root, path):
    folder = Path(root)
    parts = Path(path).relative_to(folder).parts
    if all(unicodedata.normalize("NFC", part) == unicodedata.normalize("NFD", part) for part in parts):
        return None
    status = None
    # 旧索引与另一系统可能保存同一文件名的不同 Unicode 形式。
    for index, part in enumerate(parts):
        candidate = folder / part
        try:
            status = candidate.lstat()
        except FileNotFoundError:
            normalized = unicodedata.normalize("NFC", part)
            with os.scandir(folder) as entries:
                matches = [entry.name for entry in entries if unicodedata.normalize("NFC", entry.name) == normalized]
            if len(matches) != 1:
                return None
            candidate = folder / matches[0]
            status = candidate.lstat()
        if index < len(parts) - 1 and not stat.S_ISDIR(status.st_mode):
            return None
        folder = candidate
    return status


def verify_asset_version(row, *, root=None):
    try:
        status = os.lstat(row["path"])
    except (FileNotFoundError, NotADirectoryError) as error:
        status = None
        if root is not None:
            try:
                status = normalized_asset_stat(root, row["path"])
            except (FileNotFoundError, NotADirectoryError):
                pass
        if status is None:
            raise ValueError("原文件已移动或删除，请刷新目录后再试。") from error
    if (
        not stat.S_ISREG(status.st_mode)
        or status.st_size != row["size"]
        or status.st_mtime != row["modified"]
        or (row["source_identity"] and (observed := source_identity(status))
            and observed != row["source_identity"])
    ):
        raise ValueError("原文件自上次索引后已变化，请刷新目录后再试。")


def moved_tag_additions(old, new, active):
    # 应用改名与系统目录监听必须为同一次迁移生成相同记录。
    additions = {}
    for token, tag in active.items():
        material = json.dumps(["watched-move", old, new, token], ensure_ascii=False)
        additions[sha256(material.encode("utf-8")).hexdigest()[:32]] = tag
    return additions


class LibraryFeatures:
    def __init__(self, connection):
        self.c = connection

    def roots(self):
        return self.c.execute("SELECT * FROM roots").fetchall()

    def root(self, rid):
        row = self.c.execute("SELECT * FROM roots WHERE id=?", (int(rid),)).fetchone()
        if row is None:
            raise ValueError("素材库不存在")
        return row

    def same_root(self, root):
        current = self.c.execute("SELECT * FROM roots WHERE id=?", (root["id"],)).fetchone()
        return current is not None and tuple(current) == tuple(root)

    def enabled(self, root):
        row = self.c.execute(
            "SELECT enabled FROM shared_roots WHERE root=?", (root["id"],)
        ).fetchone()
        return (
            bool(row and row[0])
            or metadata_path(root["path"], "tags-v1", "config.json").is_file()
        )

    def status(self, root):
        row = self.c.execute(
            "SELECT error FROM shared_roots WHERE root=?", (root["id"],)
        ).fetchone()
        try:
            return {
                "shared_tags": self.enabled(root),
                "sync_error": row[0] if row else "",
            }
        except (OSError, ValueError) as error:
            return {"shared_tags": False, "sync_error": str(error)}

    def tag_event_entries(self, root):
        events = metadata_path(root["path"], "tags-v1", "events")
        try:
            with os.scandir(events) as entries:
                return [
                    entry for entry in entries if TAG_EVENT_NAME.fullmatch(entry.name)
                ]
        except FileNotFoundError:
            return []

    def states(self, root, entries=None, *, paths=None):
        states = {}
        if entries is None:
            entries = self.tag_event_entries(root)
        for directory_entry in entries:
            entry = Path(directory_entry.path)
            if directory_entry.is_symlink():
                raise ValueError("共享标签记录不应为链接")
            key = (str(entry.parent), entry.name)
            operation = EVENT_CACHE.get(key)
            if operation is None:
                if entry.stat().st_size > 16 * 1024 * 1024:
                    raise ValueError("共享标签记录过大")
                operation = json.loads(entry.read_text(encoding="utf-8"))
                if (
                    not isinstance(operation, dict)
                    or operation.get("schema") != 1
                    or not isinstance(operation.get("changes"), dict)
                ):
                    raise ValueError("共享标签记录格式错误")
                for name, change in operation["changes"].items():
                    relative(name)
                    if (
                        not isinstance(change, dict)
                        or not isinstance(change.get("adds"), dict)
                        or not isinstance(change.get("removes"), list)
                    ):
                        raise ValueError("共享标签变更格式错误")
                    if any(
                        not re.fullmatch("[0-9a-f]{32}", token)
                        or not isinstance(tag, str)
                        or not tag
                        or len(tag) > 2000
                        for token, tag in change["adds"].items()
                    ):
                        raise ValueError("共享标签内容无效")
                    if any(
                        not isinstance(token, str)
                        or not re.fullmatch("[0-9a-f]{32}", token)
                        for token in change["removes"]
                    ):
                        raise ValueError("共享标签删除记录无效")
                    ratings = change.get("ratings", {})
                    if not isinstance(ratings, dict) or any(
                        not re.fullmatch("[0-9a-f]{32}", token)
                        or not isinstance(value, list) or len(value) != 3
                        or type(value[0]) is not int or not 0 <= value[0] < 2**63
                        or not isinstance(value[1], str) or not re.fullmatch("[0-9a-f]{32}", value[1])
                        or type(value[2]) is not int or not 0 <= value[2] <= 5
                        for token, value in ratings.items()
                    ):
                        raise ValueError("共享评分记录无效")
                EVENT_CACHE[key] = operation
            for name, change in operation["changes"].items():
                path = relative(name)
                if paths is not None and path not in paths:
                    continue
                state = states.setdefault(path, {"adds": {}, "removes": set()})
                state["adds"].update(change["adds"])
                state.setdefault("ratings", {}).update(change.get("ratings", {}))
                state["removes"].update(change["removes"])
        return states

    def tag_events_seen(self, rid):
        return {
            row[0]
            for row in self.c.execute(
                "SELECT name FROM shared_tag_events WHERE root=?", (rid,)
            )
        }

    @staticmethod
    def pending_tag_events(seen, entries, signature):
        # NAS 暂时少报目录项时保留已确认的事件，尤其是已同步的移除记录。
        if not seen <= entries.keys():
            raise ValueError("共享标签记录暂时不完整，已保留现有标签")
        if signature is not None and event_signature(seen) == signature:
            return entries.keys() - seen
        return None

    def merge_tag_states(self, rid, changes, paths):
        saved = {}
        for row in self.c.execute(
            """SELECT path,state FROM shared_tag_states
               WHERE root=? AND path IN (SELECT value FROM json_each(?))""",
            (rid, json.dumps(list(paths), ensure_ascii=False)),
        ):
            state = json.loads(row["state"])
            state["removes"] = set(state["removes"])
            saved[row["path"]] = state
        for path, change in changes.items():
            state = saved.setdefault(path, {"adds": {}, "removes": set()})
            state["adds"].update(change["adds"])
            state.setdefault("ratings", {}).update(change.get("ratings", {}))
            state["removes"].update(change["removes"])
        return saved

    def current_tag_states(self, root, paths):
        rid = root["id"]
        saved = self.c.execute(
            "SELECT sync_signature FROM shared_roots WHERE root=? AND tag_index_ready=1",
            (rid,),
        ).fetchone()
        seen = self.tag_events_seen(rid) if saved else set()
        entries = {entry.name: entry for entry in self.tag_event_entries(root)}
        new_names = self.pending_tag_events(seen, entries, saved[0]) if saved else None
        if new_names is None:
            return self.states(root, entries.values(), paths=paths)
        changes = self.states(root, (entries[name] for name in new_names), paths=paths)
        return self.merge_tag_states(rid, changes, paths)

    @staticmethod
    def active_tag_tokens(state):
        return {token: tag for token, tag in state["adds"].items() if token not in state["removes"]}

    @staticmethod
    def active_ratings(state):
        return {token: value for token, value in state.get("ratings", {}).items() if token not in state["removes"]}

    @classmethod
    def shared_rating(cls, state):
        return max(cls.active_ratings(state).values(), default=(0, "", 0))[2]

    @staticmethod
    def live(state):
        return sorted({tag for token, tag in state["adds"].items() if token not in state["removes"]})

    def publish(self, root, changes, *, before_commit=None):
        if not changes:
            if before_commit is not None:
                before_commit()
            return
        folder = metadata_path(root["path"], "tags-v1", "events", create=True)
        items = list(changes.items())
        for start in range(0, len(items), 500):
            atomic_json(
                folder / (uuid.uuid4().hex + ".json"),
                {
                    "schema": 1,
                    "changes": dict(items[start : start + 500]),
                    "created": time.time(),
                },
                before_commit=before_commit if start == 0 else None,
            )

    def remember_watched_tag_moves(self, rid):
        # 与本机索引一起提交。连续移动同一文件时，尚待发布的旧记录直接指向最终位置。
        self.c.execute(
            """UPDATE pending_tag_moves SET new_path=m.new_path
               FROM watched_moves m JOIN files f ON f.id=m.id
               WHERE pending_tag_moves.root=? AND pending_tag_moves.file=m.id
                 AND pending_tag_moves.new_path=m.old_path
                 AND pending_tag_moves.size=f.size AND pending_tag_moves.modified=f.modified""",
            (rid,),
        )
        self.c.execute(
            """INSERT INTO pending_tag_moves(root,file,old_path,new_path,size,modified,source_identity)
               SELECT f.root,f.id,m.old_path,m.new_path,f.size,f.modified,f.source_identity
               FROM watched_moves m JOIN files f ON f.id=m.id WHERE f.root=?
               ON CONFLICT(root,file,old_path) DO UPDATE SET
                 new_path=excluded.new_path,size=excluded.size,modified=excluded.modified,
                 source_identity=excluded.source_identity""",
            (rid,),
        )
        self.c.execute(
            "DELETE FROM pending_tag_moves WHERE root=? AND old_path=new_path", (rid,)
        )

    def publish_pending_tag_moves(self, root, file_ids=None):
        rid = root["id"]
        scope = "" if file_ids is None else " AND p.file IN (SELECT value FROM json_each(?))"
        arguments = (rid,) if file_ids is None else (rid, json.dumps(file_ids))
        version = self.c.execute("PRAGMA data_version").fetchone()[0]
        rows = self.c.execute(
            """SELECT p.file,p.old_path,p.new_path,p.size,p.modified,p.source_identity,f.id AS current_id
               FROM pending_tag_moves p
               LEFT JOIN files f ON f.id=p.file AND f.root=p.root AND f.missing=0
                 AND f.path=p.new_path AND f.size=p.size AND f.modified=p.modified
               WHERE p.root=?""" + scope + " ORDER BY p.file,p.old_path LIMIT 200",
            arguments,
        ).fetchall()
        if not rows or not self.same_root(root):
            return 0
        if not Path(root["path"]).is_dir():
            raise ValueError("素材库未连接，改名标签等待同步")

        if self.ensure_shared(root):
            changes = self.watched_tag_changes(root, rows)
            if not self.same_root(root) or self.c.execute("PRAGMA data_version").fetchone()[0] != version:
                return 0
            # 最多 200 对路径，移除旧标签和添加新标签会一起原子发布。
            self.publish(root, changes)
        self.c.executemany(
            """DELETE FROM pending_tag_moves
               WHERE root=? AND file=? AND old_path=? AND new_path=? AND size=? AND modified=?
                 AND source_identity IS ?""",
            ((rid, row["file"], row["old_path"], row["new_path"], row["size"], row["modified"], row["source_identity"])
             for row in rows),
        )
        return len(rows)

    def settle_tag_moves(self, root, file_ids):
        while self.c.execute(
            """SELECT 1 FROM pending_tag_moves
               WHERE root=? AND file IN (SELECT value FROM json_each(?)) LIMIT 1""",
            (root["id"], json.dumps(file_ids)),
        ).fetchone():
            if not self.publish_pending_tag_moves(root, file_ids):
                raise ValueError("正在同步改名后的标签，请稍后重试")
            self.c.commit()

    def prepare_shared_tag_edit(self, root, file_ids):
        if not Path(root["path"]).is_dir():
            raise ValueError("NAS 或素材盘未连接，共享标签暂未更新")
        self.settle_tag_moves(root, file_ids)
        initialized = self.c.execute(
            "SELECT 1 FROM shared_roots WHERE root=? AND bootstrapped=1", (root["id"],)
        ).fetchone()
        if initialized is None:
            self.synchronize(root)
        # 已启用的库只核对本次涉及的标签，整库核对交给后台。
        self.c.commit()

    def watched_tag_changes(self, root, rows):
        base = Path(root["path"])
        moves = [
            (
                row,
                relative(Path(row["old_path"]).relative_to(base).as_posix()),
                relative(Path(row["new_path"]).relative_to(base).as_posix()),
            )
            for row in rows if row["current_id"] is not None
        ]
        if not moves:
            return {}
        states = self.current_tag_states(root, {old for _, old, _ in moves})
        changes = {}
        for row, old, new in moves:
            state = states.get(old)
            if old == new or state is None:
                continue
            live = self.active_tag_tokens(state)
            ratings = self.active_ratings(state)
            if not live and not ratings:
                continue
            previous, current = Path(row["old_path"]), Path(row["new_path"])
            try:
                previous.lstat()
            except NotADirectoryError:
                continue
            except FileNotFoundError as error:
                if getattr(error, "winerror", None) not in (None, 2, 3):
                    raise
            else:
                # 大小写别名解析到新位置时仍是同一项。真正被占用的旧位置保留标签。
                if old.casefold() != new.casefold() or str(previous.resolve(strict=True)) != str(current):
                    continue
            try:
                status = current.lstat()
            except NotADirectoryError:
                continue
            except FileNotFoundError as error:
                if getattr(error, "winerror", None) not in (None, 2, 3):
                    raise
                continue
            if (
                not stat.S_ISREG(status.st_mode)
                or current.resolve(strict=True) != current
                or status.st_size != row["size"]
                or status.st_mtime != row["modified"]
                or (row["source_identity"] is not None and source_identity(status) != row["source_identity"])
            ):
                continue
            # 两台电脑确认同一次移动会得到相同的令牌，晚到的副本不会恢复已移除的标签。
            old_change = changes.setdefault(old, {"adds": {}, "removes": []})
            old_change["removes"].extend(live)
            old_change["removes"].extend(ratings)
            new_change = changes.setdefault(new, {"adds": {}, "removes": []})
            new_change["adds"].update(moved_tag_additions(old, new, live))
            if ratings:
                new_change.setdefault("ratings", {}).update(moved_tag_additions(old, new, ratings))
        return changes

    def synchronize(self, root, force=False):
        if not self.ensure_shared(root):
            return False
        if not Path(root["path"]).is_dir():
            raise ValueError("NAS 或素材盘未连接，共享标签暂未更新")
        version = self.c.execute("PRAGMA data_version").fetchone()[0]
        if not self.same_root(root):
            return False
        current = self.c.execute(
            """SELECT bootstrapped,sync_signature,error,tag_index_ready
               FROM shared_roots WHERE root=?""",
            (root["id"],),
        ).fetchone()
        rid = root["id"]
        first = not current or not current["bootstrapped"]
        indexed = not first and current["tag_index_ready"]
        entries = {entry.name: entry for entry in self.tag_event_entries(root)}
        signature = event_signature(entries)
        if not force and indexed and current["sync_signature"] == signature:
            if current["error"]:
                self.c.execute(
                    "UPDATE shared_roots SET error='' WHERE root=? AND error!=''",
                    (root["id"],),
                )
            return False
        new_names = None
        if indexed:
            seen = self.tag_events_seen(rid)
            # 另一连接可能在扫描期间已提交更新的目录快照。
            if self.c.execute("PRAGMA data_version").fetchone()[0] != version:
                return False
            pending = self.pending_tag_events(seen, entries, current["sync_signature"])
            if not force:
                new_names = pending
        if new_names is None:
            rows = [
                (
                    row["id"],
                    relative(Path(row["path"]).relative_to(root["path"]).as_posix()),
                    row["tags"],
                    row["rating"],
                )
                for row in self.c.execute(
                    """SELECT f.id,f.path,f.tags,f.rating FROM files f JOIN roots r ON r.id=f.root
                       WHERE f.root=? AND r.path=?""",
                    (rid, root["path"]),
                )
            ]
            states = self.states(root, entries.values())
            if first:
                changes = {}
                for _, path, tags, rating in rows:
                    existing = self.live(states[path]) if path in states else set()
                    seed_rating = rating and not (path in states and self.active_ratings(states[path]))
                    additions = {
                        uuid.uuid4().hex: tag for tag in labels(tags) if tag not in existing
                    }
                    if additions or seed_rating:
                        change = changes[path] = {"adds": additions, "removes": []}
                        if seed_rating:
                            token = uuid.uuid4().hex
                            change["ratings"] = {token: [0, token, rating]}
                if self.c.execute("PRAGMA data_version").fetchone()[0] != version:
                    return False
                self.publish(root, changes)
                if changes:
                    entries = {entry.name: entry for entry in self.tag_event_entries(root)}
                    signature = event_signature(entries)
                    states = self.states(root, entries.values())
        else:
            changes = self.states(root, (entries[name] for name in new_names))
            states = self.merge_tag_states(rid, changes, changes)
            rows = self.c.execute(
                """SELECT f.id,p.path,f.tags,f.rating FROM shared_tag_paths p
                   CROSS JOIN files f ON f.id=p.file AND f.root=p.root
                   WHERE p.root=? AND p.path IN (SELECT value FROM json_each(?))""",
                (rid, json.dumps(list(changes), ensure_ascii=False)),
            ).fetchall()
        updates, scores = [], []
        for fid, path, old_tags, old_rating in rows:
            if path in states:
                value = ", ".join(self.live(states[path]))
                if value != old_tags:
                    updates.append((value, fid, old_tags))
                rating = self.shared_rating(states[path])
                if rating != old_rating:
                    scores.append((rating, fid, old_rating))
        # NAS 读取结束后再拿写锁，避免覆盖期间提交的索引或标签。
        started_transaction = not self.c.in_transaction
        if started_transaction:
            self.c.execute("BEGIN IMMEDIATE")
        if self.c.execute("PRAGMA data_version").fetchone()[0] != version:
            if started_transaction:
                self.c.rollback()
            return False
        changed = (
            self.c.executemany(
                "UPDATE files SET tags=? WHERE id=? AND tags=?", updates
            ).rowcount
            > 0
        )
        changed = self.c.executemany(
            "UPDATE files SET rating=? WHERE id=? AND rating=?", scores
        ).rowcount > 0 or changed
        # 本地事件、路径映射和标签在同一个事务里提交；回滚后下轮会重试。
        if new_names is None:
            self.c.execute("DELETE FROM shared_tag_paths WHERE root=?", (rid,))
            self.c.execute("DELETE FROM shared_tag_events WHERE root=?", (rid,))
            self.c.execute("DELETE FROM shared_tag_states WHERE root=?", (rid,))
            self.c.executemany(
                "INSERT INTO shared_tag_paths(root,path,file) VALUES(?,?,?)",
                ((rid, path, fid) for fid, path, _, _ in rows),
            )
            new_names = entries.keys()
        self.c.executemany(
            "INSERT INTO shared_tag_events(root,name) VALUES(?,?)",
            ((rid, name) for name in new_names),
        )
        self.c.executemany(
            """INSERT INTO shared_tag_states(root,path,state) VALUES(?,?,?)
               ON CONFLICT(root,path) DO UPDATE SET state=excluded.state""",
            (
                (
                    rid,
                    path,
                    json.dumps(
                        {"adds": state["adds"], "removes": sorted(state["removes"]), "ratings": state.get("ratings", {})},
                        ensure_ascii=False,
                    ),
                )
                for path, state in states.items()
            ),
        )
        self.c.execute(
            """INSERT INTO shared_roots(root,enabled,bootstrapped,error,sync_signature,tag_index_ready)
               VALUES(?,1,1,'',?,1)
               ON CONFLICT(root) DO UPDATE SET
                 enabled=1,bootstrapped=1,error='',sync_signature=excluded.sync_signature,
                 tag_index_ready=1
               WHERE shared_roots.enabled!=1 OR shared_roots.bootstrapped!=1
                 OR shared_roots.error!='' OR shared_roots.tag_index_ready!=1
                 OR shared_roots.sync_signature IS NOT excluded.sync_signature""",
            (root["id"], signature),
        )
        return changed

    def ensure_shared(self, root):
        if sys.platform == "darwin":
            from desktop.native_smb import require_saved_share
            require_saved_share(root)
        if self.enabled(root):
            return True
        if not is_network_root(root["path"]):
            return False
        if not Path(root["path"]).is_dir():
            raise ValueError("NAS 未连接，暂时无法启用共享标签")
        self.write_shared_config(root)
        return True

    @staticmethod
    def write_shared_config(root):
        folder = metadata_path(root["path"], "tags-v1", create=True)
        config = folder / "config.json"
        if not config.exists():
            atomic_json(config, {"schema": 1, "enabled": True})

    def enable(self, rid):
        root = self.root(rid)
        self.write_shared_config(root)
        self.synchronize(root)

    def rename_asset(self, identifier, expected_path, stem):
        row = self.c.execute(
            "SELECT * FROM files WHERE id=? AND path=? AND missing=0",
            (identifier, expected_path),
        ).fetchone()
        if row is None:
            raise ValueError("素材已移动或移除，请刷新后再试。")
        source = Path(row["path"])
        name = stem + source.suffix
        device = name.split(".", 1)[0].rstrip().upper()
        if (
            not stem
            or stem.startswith(".")
            or stem != stem.strip()
            or stem.endswith(".")
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
            or re.fullmatch(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]", device)
            or len(name.encode("utf-16-le")) > 510
        ):
            raise ValueError("文件名无效，请输入不含路径符号的普通名称。")
        if source.name == name:
            return {"path": str(source)}
        root = self.root(row["root"])
        base = Path(root["path"])
        target = source.with_name(name)
        verify_asset_version(row)
        if not source.resolve(strict=True).is_relative_to(base.resolve(strict=True)):
            raise ValueError("原文件自上次索引后已变化，请刷新目录后再试。")

        collision = self.c.execute(
            "SELECT missing FROM files WHERE path=?", (str(target),)
        ).fetchone()
        if collision is not None and not collision["missing"]:
            raise ValueError("索引中已有同名素材，请换一个名称或刷新文件夹。")

        shared = self.ensure_shared(root)
        tag_paths = None
        if shared:
            old_key = relative(source.relative_to(base).as_posix())
            new_key = relative(target.relative_to(base).as_posix())
            if old_key != new_key:
                self.prepare_shared_tag_edit(root, [identifier])
                previous_target = self.current_tag_states(root, {new_key}).get(new_key)
                old_target_tokens = sorted(self.active_tag_tokens(previous_target) | self.active_ratings(previous_target)) if previous_target else []
                tag_paths = old_key, new_key, old_target_tokens
        # 先检查索引写入，文件改名失败时由调用方回滚本地事务。
        self.c.execute("DELETE FROM files WHERE path=? AND missing=1", (str(target),))
        self.c.execute(
            "UPDATE files SET path=?, name=?, preview_identity=COALESCE(preview_identity,path) WHERE id=?",
            (str(target), name, identifier),
        )
        try:
            if shared:
                verify_asset_version(row)
            rename_without_replacing(source, target)
        except FileExistsError as error:
            raise ValueError("同一文件夹已有同名文件，原文件未改动。") from error
        if tag_paths is not None:
            try:
                old_key, new_key, old_target_tokens = tag_paths
                # 文件移动后再读旧路径的标签，纳入同事在移动前完成的保存。
                states = self.current_tag_states(root, {old_key, new_key})
                old = states.get(old_key, {"adds": {}, "removes": set()})
                new = states.get(new_key, {"adds": {}, "removes": set()})
                active = self.active_tag_tokens(old)
                ratings = self.active_ratings(old)
                additions = moved_tag_additions(old_key, new_key, active)
                moved_ratings = moved_tag_additions(old_key, new_key, ratings)
                changes = {
                    old_key: {"adds": {}, "removes": sorted(active | ratings)},
                    new_key: {"adds": additions, "removes": old_target_tokens, "ratings": moved_ratings},
                }
                changes = {key: change for key, change in changes.items() if any(change.values())}
                new["adds"].update(additions)
                new.setdefault("ratings", {}).update(moved_ratings)
                new["removes"].update(old_target_tokens)
                self.c.execute(
                    "UPDATE files SET tags=?,rating=? WHERE id=?",
                    (", ".join(self.live(new)), self.shared_rating(new), identifier),
                )
                self.publish(root, changes)
            except (OSError, ValueError, sqlite3.Error) as error:
                try:
                    verify_asset_version(dict(row) | {"path": str(target)})
                    rename_without_replacing(target, source)
                except (OSError, ValueError):
                    return {"path": str(target), "warning": "文件已改名，共享标签未能更新。"}
                raise ValueError("共享标签写入失败，已恢复原文件名。") from error
        return {"path": str(target)}

    def set_tags(self, updates, append=False, *, remove=False, expected=None, record=None):
        grouped = {}
        for fid, requested, baseline in updates:
            row = self.c.execute(
                "SELECT * FROM files WHERE id=?", (int(fid),)
            ).fetchone()
            if row is None:
                raise ValueError("素材不存在")
            grouped.setdefault(row["root"], []).append(
                (row, list(dict.fromkeys(requested)), baseline)
            )
        result = {}
        for rid, items in grouped.items():
            root = self.root(rid)
            shared = self.ensure_shared(root)
            paths = {}
            if shared:
                self.prepare_shared_tag_edit(root, [row["id"] for row, _, _ in items])
                paths = {
                    row["id"]: relative(Path(row["path"]).relative_to(root["path"]).as_posix())
                    for row, _, _ in items
                }
            scoped_paths = set(paths.values())
            states = self.current_tag_states(root, scoped_paths) if shared else {}
            if not shared and (expected is not None or record is not None) and not self.c.in_transaction:
                self.c.execute("BEGIN IMMEDIATE")
            changes = {}
            edits = {}
            for row, requested, baseline in items:
                current = self.c.execute(
                    "SELECT tags FROM files WHERE id=?", (row["id"],)
                ).fetchone()[0]
                if shared:
                    key = paths[row["id"]]
                    if key in states:
                        current = ", ".join(self.live(states[key]))
                before = set(labels(current))
                if (expected is not None and row["id"] in expected and
                        before not in (set(expected[row["id"]]), set(requested))):
                    continue
                desired = requested
                if remove:
                    excluded = set(requested)
                    desired = [tag for tag in labels(current) if tag not in excluded]
                elif append:
                    desired = list(dict.fromkeys(labels(current) + requested))
                elif baseline is not None:
                    base = set(labels(baseline))
                    wanted = set(requested)
                    desired = list(
                        (set(labels(current)) - (base - wanted)) | (wanted - base)
                    )
                if len(", ".join(desired)) > 2000:
                    raise ValueError("标签总长度不能超过 2000 个字符")
                if record is not None and before != set(desired):
                    edits[row["id"]] = (sorted(before), sorted(desired))
                if shared:
                    state = states.get(key, {"adds": {}, "removes": set()})
                    active = self.active_tag_tokens(state)
                    change = {
                        "adds": {
                            uuid.uuid4().hex: tag
                            for tag in desired
                            if tag not in active.values()
                        },
                        "removes": [
                            token for token, tag in active.items() if tag not in desired
                        ],
                    }
                    if change["adds"] or change["removes"]:
                        changes[key] = change
                result[row["id"]] = ", ".join(sorted(desired))
            # 共享标签写入 NAS 后才确认保存。
            if shared:
                def verify_targets():
                    for row, _, _ in items:
                        if row["id"] in result:
                            verify_asset_version(row, root=root["path"])

                self.publish(root, changes, before_commit=verify_targets)
                for path, change in changes.items():
                    state = states.setdefault(path, {"adds": {}, "removes": set()})
                    state["adds"].update(change["adds"])
                    state["removes"].update(change["removes"])
                # NAS 操作期间，后台可能已经把另一客户端的事件写入本机索引。
                # 拿到本机写锁后再合并一次缓存的已观察事件，防止已同步的标签被旧快照覆盖。
                self.c.execute("BEGIN IMMEDIATE")
                states = self.merge_tag_states(rid, states, scoped_paths)
                for row, _, _ in items:
                    path = paths[row["id"]]
                    if row["id"] in result and path in states:
                        result[row["id"]] = ", ".join(self.live(states[path]))
            for row, _, _ in items:
                if row["id"] not in result:
                    continue
                value = result[row["id"]]
                self.c.execute(
                    "UPDATE files SET tags=? WHERE id=? AND tags IS NOT ?", (value, row["id"], value)
                )
            for identifier, (before, after) in edits.items():
                record(identifier, before, after)
        return result

    def set_rating(self, identifiers, rating, *, expected=None, record=None):
        if type(rating) is not int or not 0 <= rating <= 5:
            raise ValueError("请选择 0 到 5 星，0 表示清除评分")
        rows = self.c.execute(
            """SELECT * FROM files WHERE missing=0
               AND id IN (SELECT value FROM json_each(?))""",
            (json.dumps(identifiers),),
        ).fetchall()
        if not identifiers or len(rows) != len(identifiers):
            raise ValueError("部分素材已移动或移除，请刷新后再试")
        grouped = {}
        for row in rows:
            grouped.setdefault(row["root"], []).append(row)
        result, errors, conflicts = {}, [], []
        for rid, items in grouped.items():
            root = self.root(rid)
            for start in range(0, len(items), 500):
                batch = items[start:start + 500]
                try:
                    scores, skipped = self.rate_batch(root, batch, rating, expected=expected, record=record)
                    self.c.commit()
                    result.update(scores)
                    conflicts.extend(skipped)
                except (OSError, ValueError, sqlite3.Error) as error:
                    self.c.rollback()
                    errors.append({"source": root["path"], "count": len(items) - start, "error": str(error)})
                    break
        return {"ratings": result, "errors": errors, **({"conflicts": conflicts} if expected is not None else {})}

    def rate_batch(self, root, rows, rating, *, expected=None, record=None):
        scores = {row["id"]: rating for row in rows}
        expected = expected or {}
        if self.ensure_shared(root):
            self.prepare_shared_tag_edit(root, list(scores))
            base = Path(root["path"])
            paths = {row["id"]: relative(Path(row["path"]).relative_to(base).as_posix()) for row in rows}
            scope = set(paths.values())
            states = self.current_tag_states(root, scope)
            # 审核时的评分可能已被其他客户端写入共享日志，本机索引还未收到。
            for path in scope:
                states.setdefault(path, {"adds": {}, "removes": set()})
            before = {identifier: self.shared_rating(states[path]) for identifier, path in paths.items()}
            conflicts = [identifier for identifier, path in paths.items()
                         if identifier in expected and before[identifier] not in (expected[identifier], rating)]
            skipped = set(conflicts)
            changes = {}
            for identifier, path in paths.items():
                if identifier in skipped:
                    continue
                state = states[path]
                if self.shared_rating(state) == rating:
                    continue
                active = self.active_ratings(state)
                token = uuid.uuid4().hex
                previous_clock = max((value[0] for value in active.values()), default=0)
                clock = min(2**63 - 1, max(time.time_ns(), previous_clock + 1))
                changes[path] = {"adds": {}, "removes": sorted(active), "ratings": {token: [clock, token, rating]}}

            def verify_targets():
                for row in rows:
                    if row["id"] in skipped:
                        continue
                    verify_asset_version(row, root=root["path"])

            self.publish(root, changes, before_commit=verify_targets)
            for path, change in changes.items():
                states[path].setdefault("ratings", {}).update(change["ratings"])
                states[path]["removes"].update(change["removes"])
            self.c.execute("BEGIN IMMEDIATE")
            states = self.merge_tag_states(root["id"], states, scope)
            scores = {identifier: self.shared_rating(states[path]) for identifier, path in paths.items()}
        else:
            if not self.c.in_transaction:
                self.c.execute("BEGIN IMMEDIATE")
            before = dict(self.c.execute(
                "SELECT id,rating FROM files WHERE missing=0 AND id IN (SELECT value FROM json_each(?))",
                (json.dumps(list(scores)),),
            ).fetchall())
            conflicts = [identifier for identifier in scores if identifier not in before or
                         identifier in expected and before[identifier] not in (expected[identifier], rating)]
        for identifier in conflicts:
            scores.pop(identifier)
        self.c.executemany(
            "UPDATE files SET rating=? WHERE id=? AND rating!=?",
            ((score, identifier, score) for identifier, score in scores.items()),
        )
        if record is not None:
            for identifier in scores:
                if before[identifier] != rating:
                    record(identifier, before[identifier], rating)
        return scores, conflicts

    @staticmethod
    def trash_folder(root):
        if sys.platform == "darwin":
            from desktop.native_smb import require_saved_share
            require_saved_share(root)
        return metadata_path(root["path"], "trash")

    @staticmethod
    def read_trash_item(root, folder, item, include_restored=False):
        if item.is_symlink() or not item.resolve().is_relative_to(folder.resolve()):
            raise ValueError("回收站目录包含不安全链接")
        manifest = item / "manifest.json"
        if not manifest.is_file() or manifest.is_symlink():
            return None
        if manifest.stat().st_size > 65536:
            raise ValueError("回收站记录过大")
        record = json.loads(manifest.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or not isinstance(record.get("deleted"), (int, float)):
            raise ValueError("回收站记录格式错误")
        rating = record.get("rating", 0)
        record["rating"] = rating if type(rating) is int and 0 <= rating <= 5 else 0
        relative(record["relative"])
        filename = record["name"]
        if filename != Path(filename).name or "/" in filename or "\\" in filename:
            raise ValueError("回收站文件名无效")
        payload_name = record.get("payload_name", filename)
        if payload_name != Path(payload_name).name or "/" in payload_name or "\\" in payload_name:
            raise ValueError("回收站存储名无效")
        payload = item / payload_name
        if payload.is_symlink():
            raise ValueError("回收站素材不应为链接")
        record.update(
            id=item.name,
            root=root["id"],
            root_name=Path(root["path"]).name,
            root_path=root["path"],
            payload=str(payload),
            directory=str(item),
        )
        if payload.is_file():
            record["state"] = "trashed"
            return record
        if include_restored and record.get("state") in {"restored", "restoring"}:
            return record
        return None

    def trash_entries(self, include_restored=False, *, roots=None):
        entries = []
        errors = []
        for root in self.roots() if roots is None else roots:
            try:
                if not Path(root["path"]).is_dir():
                    raise ValueError("素材库未连接，暂时无法读取回收站")
                folder = self.trash_folder(root)
                if not folder.is_dir():
                    continue
                for item in folder.iterdir():
                    if not re.fullmatch("[0-9a-f]{32}", item.name):
                        continue
                    try:
                        record = self.read_trash_item(root, folder, item, include_restored)
                    except (FileNotFoundError, NotADirectoryError):
                        # 同事已处理这一项，继续展示目录中的其他记录。
                        continue
                    except (OSError, ValueError, KeyError, TypeError) as error:
                        errors.append(str(error))
                        continue
                    if record is not None:
                        entries.append(record)
            except (OSError, ValueError, KeyError, TypeError) as error:
                errors.append(str(error))
        return entries, errors

    def refresh_trash(self):
        return self.sync_trash_snapshot()[0]

    def sync_trash_snapshot(self, *, roots=None):
        version = self.c.execute("PRAGMA data_version").fetchone()[0]
        entries, errors = self.trash_entries(include_restored=True, roots=roots)
        visible = sorted((item for item in entries if item["state"] == "trashed"), key=lambda item: item["id"])
        updates = []
        for item in entries:
            try:
                original = self.original(item)
            except (OSError, ValueError, KeyError, TypeError) as error:
                errors.append(str(error))
                continue
            row = self.c.execute(
                "SELECT id,missing FROM files WHERE path=?", (str(original),)
            ).fetchone()
            if not row:
                continue
            if item["state"] == "restoring":
                # 文件已移动但清单尚未更新时，核对原位置再修复本地索引。
                try:
                    status = original.lstat()
                except OSError:
                    continue
                if not stat.S_ISREG(status.st_mode) or restore_stamp(
                    status
                ) != item.get("restore_stamp"):
                    continue
                missing = 0
            else:
                exists = original.is_file()
                missing = (
                    0
                    if item["state"] == "restored" and exists
                    else 1
                    if not exists
                    else row["missing"]
                )
            if missing != row["missing"]:
                updates.append((missing, row["id"], row["missing"]))
        if not updates:
            return False, visible, errors
        started = not self.c.in_transaction
        if started:
            self.c.execute("BEGIN IMMEDIATE")
        if self.c.execute("PRAGMA data_version").fetchone()[0] != version:
            if started:
                self.c.rollback()
            return False, visible, errors
        self.c.executemany(
            "UPDATE files SET missing=? WHERE id=? AND missing=?", updates
        )
        return True, visible, errors

    @staticmethod
    def original(item):
        root = Path(item["root_path"]).resolve()
        path = root / PurePosixPath(item["relative"])
        if not path.resolve().is_relative_to(root):
            raise ValueError("原位置包含不安全链接，无法还原")
        return path

    def recycle(self, ids):
        result = []
        errors = []
        for fid in ids:
            try:
                row = self.c.execute(
                    "SELECT * FROM files WHERE id=? AND missing=0", (int(fid),)
                ).fetchone()
                if not row:
                    raise ValueError("素材不存在或已移入回收站")
                root = self.root(row["root"])
                if sys.platform == "darwin":
                    from desktop.native_smb import require_saved_share
                    require_saved_share(root)
                source = Path(row["path"])
                relative(source.relative_to(root["path"]).as_posix())
                if "\\" in source.name:
                    raise ValueError("此文件名不适合跨平台回收站，未移动文件")
                if (
                    source.is_symlink()
                    or not source.is_file()
                    or not source.resolve().is_relative_to(Path(root["path"]).resolve())
                ):
                    raise ValueError("素材不存在或路径不安全")
                folder = (
                    metadata_path(root["path"], "trash", create=True) / uuid.uuid4().hex
                )
                folder.mkdir()
                record = {
                    "schema": 1,
                    "relative": source.relative_to(root["path"]).as_posix(),
                    "name": source.name,
                    "size": row["size"],
                    "modified": row["modified"],
                    "kind": row["kind"],
                    "ext": row["ext"],
                    "tags": row["tags"],
                    "favorite": row["favorite"],
                    "rating": row["rating"],
                    "deleted": time.time(),
                    "state": "pending",
                    "payload_name": "content" + source.suffix,
                }
                atomic_json(folder / "manifest.json", record)
                try:
                    os.rename(source, folder / record["payload_name"])
                except OSError:
                    (folder / "manifest.json").unlink()
                    folder.rmdir()
                    raise
                # The manifest is already durable: a crash here is recoverable by payload existence.
                record["state"] = "trashed"
                atomic_json(folder / "manifest.json", record)
                self.c.execute("UPDATE files SET missing=1 WHERE id=?", (row["id"],))
                result.append(fid)
            except (OSError, ValueError) as error:
                errors.append({"id": fid, "error": str(error)})
        return {"processed": result, "errors": errors}

    def find_trash(self, rid, identifier):
        if not re.fullmatch("[0-9a-f]{32}", str(identifier)):
            raise ValueError("回收站编号无效")
        root = self.root(rid)
        folder = self.trash_folder(root)
        try:
            item = self.read_trash_item(root, folder, folder / str(identifier))
        except (KeyError, TypeError) as error:
            raise ValueError("回收站记录格式错误") from error
        if not item:
            raise ValueError("回收站素材不存在，可能已被另一台电脑处理")
        return item

    @staticmethod
    def record_restore(item, state, stamp):
        record = {k: v for k, v in item.items() if k not in TRASH_VIEW_FIELDS}
        record.update(state=state, restore_stamp=stamp)
        retry_sharing_violation(atomic_json, Path(item["directory"]) / "manifest.json", record)

    @staticmethod
    def move_restore(source, target):
        try:
            retry_sharing_violation(rename_without_replacing, source, target)
        except OSError as error:
            if error.errno not in MOVE_UNSUPPORTED:
                raise
            # 排他重命名不可用时，硬链接也只会发布完整文件，且不会覆盖目标。
            os.link(source, target)
            retry_sharing_violation(source.unlink)

    def restore(self, items):
        result = []
        errors = []
        for selected in items:
            try:
                item = self.find_trash(selected["root"], selected["id"])
                source = Path(item["payload"])
                target = self.original(item)
                target.parent.mkdir(parents=True, exist_ok=True)
                source_status = source.lstat()
                if not stat.S_ISREG(source_status.st_mode):
                    raise ValueError("回收站素材不存在或路径不安全")
                stamp = restore_stamp(source_status)
                try:
                    target_status = target.lstat()
                except FileNotFoundError:
                    target_status = None
                if target_status is not None and not (
                    item.get("restore_stamp") is not None
                    and stat.S_ISREG(target_status.st_mode)
                    and source_status.st_ino != 0
                    and os.path.samestat(source_status, target_status)
                ):
                    raise ValueError(
                        "原位置已有同名文件，未覆盖；请先处理同名文件后重试"
                    )
                self.record_restore(item, "restoring", stamp)
                try:
                    if target_status is None:
                        self.move_restore(source, target)
                    else:
                        # 硬链接已发布，先前的还原在清理回收站路径前中断。
                        retry_sharing_violation(source.unlink)
                except FileExistsError as error:
                    raise ValueError("原位置已有同名文件，未覆盖") from error
                except FileNotFoundError as error:
                    raise ValueError(
                        "回收站素材可能已被另一台电脑处理，请刷新"
                    ) from error
                except OSError as error:
                    if error.errno in MOVE_UNSUPPORTED | {errno.EXDEV}:
                        raise ValueError(
                            "共享盘不支持安全还原，请保留回收站素材并联系管理员"
                        ) from error
                    raise
                try:
                    self.record_restore(item, "restored", stamp)
                except OSError:
                    # 文件已经完整放回；已有还原记录可供其他客户端对账。
                    pass
                status = target.stat()
                folder = target.parent.relative_to(item["root_path"]).as_posix()
                self.c.execute(
                    """INSERT INTO files(root,path,name,folder,ext,kind,size,modified,favorite,tags,rating,preview_identity)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,lower(hex(randomblob(16))))
                    ON CONFLICT(path) DO UPDATE SET missing=0,size=excluded.size,modified=excluded.modified""",
                    (
                        item["root"],
                        str(target),
                        target.name,
                        folder,
                        item["ext"],
                        item["kind"],
                        status.st_size,
                        status.st_mtime,
                        item["favorite"],
                        item["tags"],
                        item["rating"],
                    ),
                )
                for parent in [PurePosixPath(folder), *PurePosixPath(folder).parents]:
                    self.c.execute(
                        "INSERT OR IGNORE INTO directories(root,folder) VALUES(?,?)",
                        (item["root"], str(parent)),
                    )
                result.append(selected)
            except (OSError, ValueError) as error:
                errors.append({"id": selected.get("id"), "error": str(error)})
        return {"processed": result, "errors": errors}

    def purge(self, items, confirmation):
        if confirmation != "PERMANENTLY_DELETE":
            raise ValueError("彻底删除需要明确确认")
        result = []
        errors = []
        for selected in items:
            try:
                item = self.find_trash(selected["root"], selected["id"])
                Path(item["payload"]).unlink()
                (Path(item["directory"]) / "manifest.json").unlink()
                Path(item["directory"]).rmdir()
                result.append(selected)
            except (OSError, ValueError) as error:
                errors.append({"id": selected.get("id"), "error": str(error)})
        return {"processed": result, "errors": errors}

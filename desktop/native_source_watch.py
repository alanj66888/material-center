"""后台检查正在浏览的目录，只把实际发现的变化交给索引。"""

from collections import OrderedDict
from pathlib import Path
import os
import stat
import time


PROBE_INTERVAL = 2
LIST_INTERVAL = 24
MAX_CHANGES = 256
MAX_FILE_PROBES = 12
MAX_DIRECTORY_PROBES = 16
MAX_SHORTCUT_PROBES = 4


def file_identity(status):
    # 网络卷可能不提供稳定的文件号。没有创建时间时也不猜测改名。
    created = getattr(status, "st_birthtime", None)
    if created is None and os.name == "nt":
        created = status.st_ctime
    if status.st_ino and created is not None:
        return status.st_dev, status.st_ino, created


def in_folder(path, parent):
    return not parent or path == parent or path.startswith(parent + "/")


def missing_path(error):
    return getattr(error, "winerror", None) in (None, 2, 3, 267)


def watchable_name(name, ignored):
    return (
        not name.startswith(".") and "/" not in name and "\\" not in name
        and ":" not in name and name.casefold() not in ignored
    )


def latest(cache, key, value, limit):
    cache[key] = value
    cache.move_to_end(key)
    if len(cache) > limit:
        cache.popitem(last=False)


class SourceMonitor:
    def __init__(self):
        self.stamps = OrderedDict()
        self.identities = OrderedDict()
        self.directories = None
        self.subfolders = ()
        self.route = None
        self.cursor = 0
        self.saved_folders = ()
        self.shortcut_cursor = 0
        self.texture_cursor = 0

    def probe_missing_shortcut(self, root, folders, cancelled, deadline):
        if self.saved_folders != folders:
            self.saved_folders = folders
            self.shortcut_cursor = 0
        # 平时只核对入口对应的目录是否还在，暂不遍历其他项目的内容。
        for _ in range(min(len(folders), MAX_SHORTCUT_PROBES)):
            if cancelled.is_set() or time.monotonic() >= deadline:
                return None
            relative = folders[self.shortcut_cursor]
            self.shortcut_cursor = (self.shortcut_cursor + 1) % len(folders)
            try:
                info = (root / relative).lstat()
            except (FileNotFoundError, NotADirectoryError) as error:
                if missing_path(error):
                    return relative
            except OSError:
                continue
            else:
                if not stat.S_ISDIR(info.st_mode):
                    return relative

    def directories_to_probe(self, scope, directories, visible):
        identifier, _, folder, recursive = scope
        if not recursive:
            return (folder,)
        if self.route != scope:
            self.route = scope
            self.directories = None
            self.cursor = 0
        if self.directories is not directories:
            self.directories = directories
            self.subfolders = tuple(
                row["folder"] for row in directories
                if row["root"] == identifier and row["folder"] != folder
                and in_folder(row["folder"], folder)
            )
            if self.subfolders:
                self.cursor %= len(self.subfolders)
        priority = (folder, *dict.fromkeys(
            row["folder"] if row["folder"] != "." else "" for row in visible
        ))
        return tuple(dict.fromkeys(priority))[:5]

    def probe_linked_textures(self, root, linked, cancelled):
        paths = tuple(linked)
        changes = {}
        for _ in range(min(len(paths), MAX_FILE_PROBES)):
            if cancelled.is_set():
                break
            self.texture_cursor %= len(paths)
            relative = paths[self.texture_cursor]
            self.texture_cursor += 1
            expected = linked[relative]
            try:
                info = (root / relative).lstat()
            except (FileNotFoundError, NotADirectoryError) as error:
                if not missing_path(error):
                    raise
                if expected is not None:
                    changes[relative] = False
            else:
                if stat.S_ISREG(info.st_mode):
                    if expected is None or (info.st_mtime, info.st_size) != tuple(expected[:2]):
                        changes[relative] = False
                elif expected is not None:
                    changes[relative] = False
        return changes

    def probe(self, backend, scope, directories, visible, cancelled, *, saved_folders=(), linked_textures=None):
        _, source, folder, recursive = scope
        root = Path(source)
        entries = self.probe_linked_textures(root, linked_textures, cancelled) if linked_textures else {}
        renames = []
        force_list = set()
        for row in visible:
            if cancelled.is_set():
                return None
            path = Path(row["path"])
            try:
                observed = path.lstat()
            except (FileNotFoundError, NotADirectoryError) as error:
                if not missing_path(error):
                    raise
                force_list.add(row["folder"] if row["folder"] != "." else "")
                continue
            relative = path.relative_to(root).as_posix()
            if not all(
                watchable_name(part, backend.SCAN_IGNORED_DIRECTORIES)
                for part in relative.split("/")
            ):
                continue
            if not stat.S_ISREG(observed.st_mode):
                force_list.add(row["folder"] if row["folder"] != "." else "")
                continue
            latest(self.identities, path, file_identity(observed), 2048)
            if observed.st_size != row["size"] or observed.st_mtime != row["modified"]:
                entries[relative] = False

        def check(relative):
            directory = root.joinpath(*relative.split("/")) if relative else root
            try:
                info = directory.lstat()
                if not stat.S_ISDIR(info.st_mode) or directory.is_symlink():
                    raise NotADirectoryError(str(directory))
            except (FileNotFoundError, NotADirectoryError) as error:
                if not relative or not missing_path(error):
                    raise
                address = relative
                while address:
                    parent, _, name = address.rpartition("/")
                    directory = root / parent
                    try:
                        return self.compare(backend, scope, directory, parent, cancelled, missing=name)
                    except (FileNotFoundError, NotADirectoryError) as error:
                        if not missing_path(error):
                            raise
                        address = parent
                raise
            latest(self.identities, directory, file_identity(info), 2048)
            if relative and relative == folder:
                # 从上次浏览位置直接启动时也能识别上级目录改名。
                for ancestor in directory.parents:
                    if ancestor == root or cancelled.is_set():
                        break
                    if ancestor not in self.identities:
                        ancestor_info = ancestor.lstat()
                        latest(self.identities, ancestor, file_identity(ancestor_info), 2048)
            stamp = (info.st_dev, info.st_ino, info.st_mtime_ns)
            key = (scope[:2], relative)
            known = self.stamps.get(key)
            now = time.monotonic()
            interval = LIST_INTERVAL if relative in priority else LIST_INTERVAL * 5
            if (
                relative not in force_list and known and known[0] == stamp
                and now - known[1] < interval
            ):
                return {}, []
            changes, moved = self.compare(backend, scope, directory, relative, cancelled)
            # 目录有变化时等索引实际发布后再记下时间戳。发布繁忙时下次会重试。
            if not changes and not cancelled.is_set():
                latest(self.stamps, key, (stamp, now), 4096)
            return changes, moved

        priority = self.directories_to_probe(scope, directories, visible)
        deadline = time.monotonic() + 0.45
        probed = set()
        for index in range(MAX_DIRECTORY_PROBES if recursive else 1):
            if cancelled.is_set():
                return None
            if index >= len(priority) and time.monotonic() >= deadline:
                break
            if index < len(priority):
                relative = priority[index]
            elif self.subfolders:
                relative = self.subfolders[self.cursor]
                self.cursor = (self.cursor + 1) % len(self.subfolders)
            else:
                break
            if relative in probed:
                continue
            probed.add(relative)
            if relative and not all(
                watchable_name(part, backend.SCAN_IGNORED_DIRECTORIES)
                for part in relative.split("/")
            ):
                continue
            changes, moved = check(relative)
            if len(changes) > MAX_CHANGES:
                # 大批导入复用单层核对，只深读这个目录中新出现的子树。
                return {"recovery": relative}
            if len(set(changes) | entries.keys()) > MAX_CHANGES:
                break
            entries.update(changes)
            renames.extend(moved)
            if changes:
                break
        if entries:
            # 没有完整改名通知时，先让补查核对文件号，保留入口对应的原目录身份。
            for saved in saved_folders:
                if any(tree and in_folder(saved, path) for path, tree in entries.items()) and not any(
                    in_folder(saved, pair["old"]) for pair in renames
                ):
                    return {"recovery": saved}
            return {
                "entries": [{"path": path, "tree": tree} for path, tree in entries.items()],
                "renames": renames,
            }
        missing = self.probe_missing_shortcut(root, saved_folders, cancelled, time.monotonic() + 0.15)
        if missing is not None:
            return {"recovery": missing}

    def compare(self, backend, scope, directory, folder, cancelled, *, missing=None):
        identifier, _, _, _ = scope
        if directory.resolve(strict=True) != directory:
            raise NotADirectoryError(str(directory))
        with backend.db() as connection:
            children = {
                value.rsplit("/", 1)[-1]: True
                for value in backend.indexed_child_folders(connection, identifier, folder)
            }
            if missing is None:
                children.update(
                    (row[0], False) for row in connection.execute(
                        "SELECT name FROM files WHERE root=? AND folder=? AND missing=0",
                        (identifier, folder or "."),
                    )
                )
        ignored = backend.SCAN_IGNORED_DIRECTORIES
        children = {name: tree for name, tree in children.items() if watchable_name(name, ignored)}
        names = {}
        with os.scandir(directory) as listing:
            for entry in listing:
                if cancelled.is_set():
                    return {}, []
                name = entry.name
                if (
                    not watchable_name(name, ignored)
                    or entry.is_symlink() or getattr(entry, "is_junction", lambda: False)()
                ):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    names[name] = True
                elif entry.is_file(follow_symlinks=False):
                    names[name] = False
        if missing is None:
            added = {name for name, tree in names.items() if children.get(name) is not tree}
            removed = {name for name in children if name not in names}
        else:
            added = {name for name, tree in names.items() if tree and name not in children}
            removed = {missing} if names.get(missing) is not True else set()

        old_paths = {}
        for name in removed:
            identity = self.identities.get(directory / name)
            if identity is not None:
                old_paths.setdefault(identity, []).append(name)
        pairs = []
        if old_paths and len(added) <= 96:
            matches = {}
            for name in added:
                try:
                    identity = file_identity((directory / name).lstat())
                except (FileNotFoundError, NotADirectoryError) as error:
                    if not missing_path(error):
                        raise
                    continue
                if identity in old_paths:
                    matches.setdefault(identity, []).append(name)
            pairs = [
                (old_paths[identity][0], destinations[0])
                for identity, destinations in matches.items()
                if len(old_paths[identity]) == len(destinations) == 1
            ]
        if missing is not None:
            added = {new for _, new in pairs}
        prefix = folder + "/" if folder else ""
        return (
            {prefix + name: True for name in removed | added},
            [{"old": prefix + old, "new": prefix + new} for old, new in pairs],
        )

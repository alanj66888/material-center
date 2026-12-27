"""Size-bounded local preview cache. Never traverses original media directories."""
from contextlib import contextmanager
import json
from pathlib import Path
import os
import re
import shutil
import sqlite3
import threading
import time

LOCK = threading.Lock()
ACTIVE = {}
TOUCHED = {}
GRID_CACHE_LIMIT = 12 * 1024**3


@contextmanager
def pin(folder):
    key = str(folder)
    with LOCK:
        ACTIVE[key] = ACTIVE.get(key, 0) + 1
    try:
        yield
    finally:
        with LOCK:
            ACTIVE[key] -= 1
            if not ACTIVE[key]:
                ACTIVE.pop(key, None)


def touch(folder):
    key = str(folder)
    now = time.monotonic()
    with LOCK:
        if now - TOUCHED.get(key, 0) < 60:
            return
        TOUCHED[key] = now
        while len(TOUCHED) > 8192:
            TOUCHED.pop(next(iter(TOUCHED)))
    try:
        os.utime(folder, None)
    except OSError:
        pass


def trim(data, limit=6 * 1024**3, min_age=300, *, directory="preview-cache"):
    cache = Path(data) / directory
    if not cache.is_dir():
        return {"bytes": 0, "removed": 0}
    candidates = []
    total = 0
    removed = 0
    for entry in os.scandir(cache):
        if (
            not re.fullmatch("[0-9a-f]{64}", entry.name)
            or entry.is_symlink()
            or not entry.is_dir(follow_symlinks=False)
        ):
            continue
        folder = Path(entry.path)
        try:
            size = sum(
                child.stat(follow_symlinks=False).st_size
                for child in os.scandir(folder)
                if child.is_file(follow_symlinks=False)
            )
            modified = entry.stat(follow_symlinks=False).st_mtime
            total += size
            candidates.append((modified, folder, size))
        except OSError:
            continue
    if total <= limit:
        return {"bytes": total, "removed": 0}
    for modified, folder, size in sorted(candidates):
        if total <= limit * 0.9:
            break
        if time.time() - modified < min_age:
            continue
        with LOCK:
            if str(folder) in ACTIVE:
                continue
            try:
                if time.time() - folder.stat().st_mtime < min_age:
                    continue
            except OSError:
                continue
            # Generated cache directories only. The lock prevents a new decoder
            # from pinning a directory between the check and removal.
            try:
                shutil.rmtree(folder)
            except OSError:
                continue
        total -= size
        removed += 1
    return {"bytes": total, "removed": removed}


def refresh_prores_raw_previews(data, started_ns):
    # 旧版已生成的 RAW 画面没有应用相机色彩信息，只清理该编码的旧本机派生文件。
    data = Path(data)
    marker = data / "prores-raw-sdr-preview-v1"
    if marker.is_file():
        return True
    preview = data / "preview-cache"
    grid = data / "grid-preview-cache"
    complete = True
    folders = {}
    if preview.is_dir():
        for entry in os.scandir(preview):
            if not re.fullmatch("[0-9a-f]{64}", entry.name) or not entry.is_dir(follow_symlinks=False):
                continue
            folder = Path(entry.path)
            try:
                details = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
            except (FileNotFoundError, ValueError):
                continue
            except OSError:
                complete = False
                continue
            if not isinstance(details, dict) or details.get("codec") != "prores_raw":
                continue
            folders[entry.name] = {entry.name}
    if folders and (data / "library.sqlite3").is_file():
        from media_support import MediaSupport
        from server import db

        # 索引的缩略图标识在改名后保持稳定，和播放目录的路径哈希可能不同。
        media = MediaSupport(data)
        sources = {}
        with db(data) as connection:
            rows = connection.execute("""SELECT path, size, modified, kind, ext, preview_identity
                                         FROM files WHERE kind='video'""")
            for row in rows:
                key = media.cache_path(row).name
                cache_names = folders.get(key)
                if cache_names is not None:
                    sources[key] = Path(row["path"])
                    cache_names.add(media.cache_path(row, poster=True).name)
        # NAS 离线时旧预览仍能使用，等原片恢复可读后再淘汰。
        folders = {key: folders[key] for key in sources}
        for key, source in sources.items():
            try:
                with source.open("rb"):
                    pass
            except OSError:
                folders.pop(key)
                complete = False
    for key, poster_keys in folders.items():
        folder = preview / key
        poster_folders = {base / poster_key for poster_key in poster_keys for base in (preview, grid)}
        poster_folders = {p for p in poster_folders if p.resolve().parent == p.parent.resolve()}
        if folder not in poster_folders:
            continue
        with LOCK:
            if any(str(path) in ACTIVE for path in poster_folders):
                complete = False
                continue
            try:
                paths = [*(p / "poster.jpg" for p in poster_folders), folder / "compatible.mp4",
                         folder / "winui-stream-encode-v1.json", *folder.glob("frame-*.jpg")]
                for path in paths:
                    try:
                        if path.stat().st_mtime_ns < started_ns:
                            path.unlink(missing_ok=True)
                    except FileNotFoundError:
                        pass
            except OSError:
                complete = False
    if complete:
        marker.touch()
    return complete


def start(data):
    started_ns = time.time_ns()

    def run():
        from media_support import bundled_raw_preview, ffmpeg

        refresh = bundled_raw_preview(ffmpeg())
        while True:
            if refresh:
                try:
                    refresh = not refresh_prores_raw_previews(data, started_ns)
                except (OSError, sqlite3.Error):
                    pass
            time.sleep(60)
            try:
                trim(data)
                trim(data, limit=GRID_CACHE_LIMIT, directory="grid-preview-cache")
            except OSError:
                pass
            time.sleep(240)

    threading.Thread(target=run, name="preview-cache-maintenance", daemon=True).start()

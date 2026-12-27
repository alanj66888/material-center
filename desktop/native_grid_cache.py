"""优先准备当前目录的缩略图，并在后台逐步覆盖整库。"""

from collections import deque
import shutil
import sqlite3
import stat
import threading
import time

from document_previews import FONT_FORMATS, GRAPHICS
from design_previews import LOCAL_PROJECT_PREVIEWS, bind_project_previews, project_companion_filter
from desktop.native_backend import ServiceError
from media_colors import poster_colors, save_colors
from media_dimensions import MAX_PIXELS, save_dimensions


CACHE_ROWS = (
    "SELECT id,path,ext,kind,size,modified,preview_identity,source_identity,"
    "EXISTS(SELECT 1 FROM file_color_analysis WHERE file_id=files.id) AS has_colors,"
    "EXISTS(SELECT 1 FROM file_dimensions WHERE file_id=files.id) AS has_dimensions FROM files WHERE "
)


class GridCacheBuilder:
    def __init__(self, service):
        self.service = service
        self.client = service.gallery_client + ":grid-cache"
        self.scope = ((), "")
        self.preference = (None, "")
        self.wake = threading.Event()
        self.stopped = threading.Event()
        self.thread = None
        self.state = {}
        self.enabled = True
        self.generation = 0
        self.demand_lock = threading.Lock()

    def enable(self):
        if self.thread is None:
            self.thread = threading.Thread(
                target=self.run, name="grid-cache", daemon=True
            )
            self.thread.start()

    def set_enabled(self, enabled):
        with self.demand_lock:
            if enabled != self.enabled:
                self.enabled = enabled
                self.generation += 1
                if not enabled:
                    self.service.backend.PREVIEWS.focus(self.client, ())
        if enabled:
            self.enable()
        self.wake.set()

    def request(self, asset_id):
        with self.demand_lock:
            if self.enabled and not self.stopped.is_set():
                self.service.backend.PREVIEWS.focus(self.client, (asset_id,))

    def observe(self, roots, revision):
        scope = (
            tuple(sorted(row["id"] for row in roots if row["available"] is True)),
            revision,
        )
        if self.scope != scope:
            if self.scope[0] != scope[0]:
                self.service.backend.PREVIEWS.focus(self.client, ())
            self.scope = scope
            self.wake.set()
        return self.state if self.enabled else {"phase": "disabled"}

    def prefer(self, root, folder):
        preference = (root, folder)
        if preference != self.preference:
            self.preference = preference
            self.service.backend.PREVIEWS.focus(self.client, ())
            self.wake.set()

    def close(self):
        with self.demand_lock:
            self.stopped.set()
            self.service.backend.PREVIEWS.focus(self.client, ())
        self.wake.set()

    def run(self):
        previous, next_sweep = ((), ""), 0
        generation = self.generation
        while not self.stopped.is_set():
            if generation != self.generation:
                generation = self.generation
                previous, next_sweep = ((), ""), 0
            scope = self.scope
            retry = self.state.get("phase") in {"space", "paused"}
            if (
                self.enabled and scope[0]
                and (scope != previous or retry)
                and (scope[0] != previous[0] or time.monotonic() >= next_sweep)
            ):
                try:
                    self.build(scope[0])
                    if self.state.get("phase") in {"complete", "limit"}:
                        self.backfill_dimensions(scope[0])
                except (OSError, ServiceError, sqlite3.Error):
                    self.state = {**self.state, "phase": "paused"}
                previous = scope
                next_sweep = time.monotonic() + (60 if retry else 20)
            elif not scope[0]:
                self.state = {}
                previous = scope
            self.wake.wait(1)
            self.wake.clear()

    def preferred_rows(self, where, arguments, roots, cursor, preference):
        root, folder = preference
        if root not in roots:
            return ()
        direct = folder or "."
        with self.service.backend.db() as connection:
            rows = connection.execute(
                CACHE_ROWS + where
                + " AND root=? AND folder=? AND id>? ORDER BY modified DESC,id LIMIT 32",
                (*arguments, root, direct, cursor),
            ).fetchall()
            scope, bounds = ("folder>=? AND folder<?", (folder + "/", folder + "0")) if folder else (
                "folder!='.'", ()
            )
            rows.extend(connection.execute(
                CACHE_ROWS + where
                + " AND root=? AND " + scope + " AND id>? ORDER BY folder,modified DESC,id LIMIT ?",
                (*arguments, root, *bounds, cursor, 48 - len(rows)),
            ))
            rows = [dict(row) for row in rows]
            bind_project_previews(connection, rows)
        return rows

    def build(self, roots):
        pending_colors, pending_dimensions = [], []
        last_write = time.monotonic()

        def flush():
            nonlocal last_write
            if pending_colors or pending_dimensions:
                with self.service.backend.db() as connection:
                    save_colors(connection, pending_colors)
                    save_dimensions(connection, pending_dimensions)
                pending_colors.clear()
                pending_dimensions.clear()
            last_write = time.monotonic()

        def collect(row, path):
            if row["kind"] not in {"image", "video"}:
                return
            if not row["has_colors"]:
                try:
                    pending_colors.append((row, poster_colors(path)))
                except (OSError, ValueError):
                    pass
            if not row["has_dimensions"]:
                self.collect_dimensions(row, self.service.media.cached_metadata(row), pending_dimensions)
            # 合并索引写入，减少浏览器在后台分析时的重载。
            if max(len(pending_colors), len(pending_dimensions)) >= 128 or time.monotonic() - last_write >= 2:
                flush()

        try:
            complete = self.build_previews(roots, collect)
        finally:
            flush()
        if complete is not None:
            self.state = complete

    @staticmethod
    def collect_dimensions(row, metadata, pending):
        if metadata and not metadata.get("error"):
            width, height = metadata.get("width"), metadata.get("height")
            if all(type(side) is int and 1 <= side <= MAX_PIXELS for side in (width, height)):
                pending.append((row, width, height))

    def backfill_dimensions(self, roots):
        # 已有缩略图的旧库可能没有记录原始尺寸。先完成缩略图，再利用空闲队列补读。
        slots = ",".join("?" for _ in roots)
        condition = (
            f"missing=0 AND root IN ({slots}) AND kind IN ('image','video') AND id>? "
            "AND NOT EXISTS(SELECT 1 FROM file_dimensions WHERE file_id=files.id)"
        )
        cursor = 0
        service = self.service
        while self.enabled and not self.stopped.is_set() and roots == self.scope[0]:
            with service.backend.db() as connection:
                rows = connection.execute(CACHE_ROWS + condition + " ORDER BY id LIMIT 48", (*roots, cursor)).fetchall()
            if not rows:
                return
            pending = []
            for row in rows:
                while self.enabled and not self.stopped.is_set() and roots == self.scope[0]:
                    try:
                        self.request(row["id"])
                        metadata = service.information(row, background_client=self.client)
                    except ServiceError as error:
                        if error.status == 429:
                            self.stopped.wait(0.15)
                            continue
                        break
                    self.collect_dimensions(row, metadata, pending)
                    break
                else:
                    break
            with service.backend.db() as connection:
                save_dimensions(connection, pending)
            cursor = rows[-1]["id"]

    def build_previews(self, roots, collect_colors):
        service = self.service
        ids = ",".join("?" for _ in roots)
        extensions = tuple(sorted(GRAPHICS | FONT_FORMATS | LOCAL_PROJECT_PREVIEWS))
        exts = ",".join("?" for _ in extensions)
        where = (
            f"missing=0 AND root IN ({ids}) AND "
            f"(kind IN ('image','video') OR ext IN ({exts}) OR {project_companion_filter('files')})"
        )
        arguments = (*roots, *extensions)
        with service.backend.db() as connection:
            total = connection.execute(
                "SELECT COUNT(*) FROM files WHERE " + where, arguments
            ).fetchone()[0]
        cursor = ready = failed = stored = 0
        self.state = {
            "phase": "building",
            "ready": ready,
            "total": total,
            "failed": failed,
        }
        preferred, remaining = deque(), deque()
        ahead = set()
        preference = None
        next_space_check = 0
        while self.enabled and not self.stopped.is_set() and roots == self.scope[0]:
            if self.preference != preference:
                preference = self.preference
                preferred = deque(
                    row for row in self.preferred_rows(where, arguments, roots, cursor, preference)
                    if row["id"] not in ahead
                )
            if ready + failed >= next_space_check:
                if shutil.disk_usage(service.backend.DATA).free < 512 * 1024**2:
                    self.state = {**self.state, "phase": "space"}
                    return
                next_space_check = ready + failed + 128
            priority_row = bool(preferred)
            previous_cursor = cursor
            if priority_row:
                row = preferred.popleft()
                # 后续整库扫描会经过这些已完成的行，进度只计一次。
                ahead.add(row["id"])
            else:
                if not remaining:
                    with service.backend.db() as connection:
                        batch = [dict(row) for row in connection.execute(
                            CACHE_ROWS + where + " AND id>? ORDER BY id LIMIT 128",
                            (*arguments, cursor),
                        )]
                        bind_project_previews(connection, batch)
                        remaining = deque(batch)
                    if not remaining:
                        return {"phase": "complete", "ready": ready, "total": total, "failed": failed}
                row = remaining.popleft()
                cursor = row["id"]
                if cursor in ahead:
                    ahead.remove(cursor)
                    continue
            grid = service.media.poster_path(row, grid=True)
            try:
                entry = grid.stat()
                if not stat.S_ISREG(entry.st_mode):
                    continue
                stored += entry.st_size
                ready += 1
                collect_colors(row, grid)
                continue
            except OSError:
                pass
            if stored >= service.backend.cache_maintenance.GRID_CACHE_LIMIT:
                self.state = {
                    "phase": "limit",
                    "ready": ready,
                    "total": total,
                    "failed": failed,
                }
                return
            deferred = False
            started = time.monotonic()
            while self.enabled and not self.stopped.is_set() and roots == self.scope[0]:
                self.request(row["id"])
                if preference != self.preference:
                    deferred = True
                    break
                try:
                    path = service.thumbnail(
                        row, path_only=True, grid=True, priority=4, client=self.client
                    )
                    stored += path.stat().st_size
                    ready += 1
                except ServiceError as error:
                    if error.status == 429:
                        if preference != self.preference:
                            deferred = True
                            break
                        self.stopped.wait(0.15)
                        continue
                    failed += 1
                    break
                except Exception:
                    # 单个破损或不支持的文件不能中断整库。
                    failed += 1
                    break
                else:
                    collect_colors(row, path)
                    break
            else:
                return
            if deferred:
                if priority_row:
                    ahead.discard(row["id"])
                else:
                    cursor = previous_cursor
                    remaining.appendleft(row)
                continue
            self.state = {
                "phase": "building",
                "ready": ready,
                "total": total,
                "failed": failed,
            }
            # 继续限制后台读图的启动频率，已经花在读取和解码上的时间计入间隔。
            if self.stopped.wait(max(0, 0.04 - (time.monotonic() - started))):
                return

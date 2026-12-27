"""桌面客户端复用本机素材服务，不启动浏览器或常驻的子进程。"""

from concurrent.futures import Future
import json
import os
import sqlite3
import sys
import threading
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from design_previews import LOCAL_PROJECT_PREVIEWS, bind_project_previews, project_companion_filter
from media_support import CAMERA_RAW_VIDEOS, ELEMENTARY_VIDEOS


H264_COPY_PIXEL_FORMATS = {"yuv420p", "yuvj420p"}
WINDOWS_STREAM_CONTAINERS = ("flv", "live_flv", "nut")
UNWRAPPED_VIDEO_CONTAINERS = {"h264", "hevc", "ivf", "obu", "mpegvideo", "vvc"}


def can_copy_h264(metadata):
    return metadata.get("codec") == "h264" and metadata.get("pixel_format") in H264_COPY_PIXEL_FORMATS


def preferred_stream_mode(metadata, *, audio, windows, extension=None):
    if not audio and (extension in CAMERA_RAW_VIDEOS or metadata.get("container") in CAMERA_RAW_VIDEOS):
        return "stream-encode"
    if not audio and (extension in ELEMENTARY_VIDEOS or metadata.get("container") in UNWRAPPED_VIDEO_CONTAINERS):
        # 裸流通常没有可用于直接播放或复制封装的时间戳。
        return "stream-encode"
    if windows and metadata.get("container") in WINDOWS_STREAM_CONTAINERS:
        if audio:
            return "stream-audio"
        return "stream-copy" if can_copy_h264(metadata) else "stream-encode"
    if audio:
        return None
    codec = metadata.get("codec")
    if windows and codec == "prores_raw":
        return "stream-encode"
    if codec == "h264" and metadata.get("pixel_format") and not can_copy_h264(metadata):
        return "stream-encode"
    if windows and codec == "mpeg4":
        width, height = metadata.get("width"), metadata.get("height")
        # Windows 内置 MPEG-4 Part 2 的常用等级止于标清。保留标清原片直放。
        if type(width) is int and type(height) is int and max(width, height) > 756 and width * height > 720 * 576:
            return "stream-encode"
    return None


class ServiceError(RuntimeError):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def data_directory():
    override = os.environ.get("SUCAIYU_DATA_DIR")
    if override:
        return Path(override)
    if sys.platform == "win32":
        directory = Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming")
    else:
        directory = Path.home() / "Library/Application Support"
    return directory / "素材屿"


class LocalService:
    def __init__(self, directory, *, request_limit=65536, video_streams=False):
        # 解码模块在窗口出现后加载；启动路径不访问 NAS。
        import server

        class DesktopHandler(server.Handler):
            request_size_limit = request_limit

            def get(self):
                path = self.path.partition("?")[0]
                if self.server.video_streams is not None and path.startswith(
                    "/desktop-playback/"
                ):
                    return self.server.video_streams.serve(self, path)
                if path in {
                    "/api/catalog",
                    "/api/items",
                    "/api/scan-status",
                    "/api/trash",
                } or path.startswith("/preview-image/"):
                    return super().get()
                return self.reply({"error": "该接口不用于桌面版"}, 404)

        self.backend = server
        server.DATA = directory
        server.initialize()
        self.media = server.MediaSupport(directory)
        server.cache_maintenance.start(directory)
        self.http = server.LibraryHTTPServer(("127.0.0.1", 0), DesktopHandler)
        self.streams = None
        if video_streams:
            from desktop.playback_streams import PlaybackStreams

            self.streams = PlaybackStreams(self.media)
        self.http.video_streams = self.streams
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        self.opener = build_opener(ProxyHandler({}))
        self.preview_client = uuid.uuid4().hex + ":native"
        self.quick_client = uuid.uuid4().hex + ":quick"
        self.quick_nearby_client = self.quick_client + ":nearby"
        self.gallery_client = uuid.uuid4().hex + ":gallery"
        self.hover_client = uuid.uuid4().hex + ":hover"
        self.trash_client = uuid.uuid4().hex + ":trash"
        self.trash_inspect_client = uuid.uuid4().hex + ":trash-inspect"
        self.information_client = uuid.uuid4().hex + ":information"
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()

    def request(self, path, *, query=None, body=None, binary=False, timeout=30):
        if query:
            path += "?" + urlencode(query)
        headers = {}
        if body is not None:
            headers = {
                "X-Library-Token": self.backend.TOKEN,
                "Content-Type": "application/json",
            }
        request = Request(
            self.url + path,
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            headers=headers,
        )
        try:
            with self.opener.open(request, timeout=timeout) as response:
                return response.read() if binary else json.load(response)
        except HTTPError as error:
            with error:
                try:
                    detail = json.load(error)["error"]
                except (ValueError, KeyError, TypeError):
                    detail = str(error)
            raise ServiceError(detail, error.code) from error

    def post(self, action, **body):
        return self.request("/api/" + action, body=body)

    def rebind_smb(self, root, path, location):
        from desktop.native_smb import require_saved_share

        candidate = Path(path).resolve(strict=True)
        if str(candidate) != path or not candidate.is_dir():
            raise ValueError("挂载位置在连接期间又发生了变化，请重试。")
        require_saved_share({"path": path, "smb_location": location.url})
        old = root["path"]
        with self.backend.SCAN_LOCK, self.backend.FEATURE_LOCK, self.backend.db() as db:
            registered = db.execute("SELECT * FROM roots WHERE id=?", (root["id"],)).fetchone()
            if registered is None or registered["path"] != old or registered["smb_address"] != root["smb_address"]:
                raise ValueError("素材库连接已变化，请重新选择素材库。")
            if old != path:
                prefix = old.rstrip(os.sep) + os.sep
                new_prefix = path.rstrip(os.sep) + os.sep
                start = len(prefix) + 1
                if db.execute(
                    "SELECT 1 FROM files WHERE root=? AND substr(path,1,?)!=? LIMIT 1",
                    (root["id"], len(prefix), prefix),
                ).fetchone():
                    raise ValueError("部分素材路径无法自动恢复，请保留当前索引并重试。")
                try:
                    db.execute(
                        """UPDATE files SET path=? || substr(path,?),
                        preview_identity=COALESCE(preview_identity,path) WHERE root=?""",
                        (new_prefix, start, root["id"]),
                    )
                    db.execute("UPDATE roots SET path=? WHERE id=?", (path, root["id"]))
                except sqlite3.IntegrityError as error:
                    raise ValueError("新挂载位置已被其他素材库使用，原索引已保留。") from error
            db.execute(
                "UPDATE roots SET smb_location=? WHERE id=? AND smb_location IS NOT ?",
                (location.url, root["id"], location.url),
            )
        self.backend.TAG_NOTIFICATIONS.notify()

    def catalog_items(self, query):
        parameters = {key: [str(value)] for key, value in query.items()}
        try:
            return self.backend.READER.items(self.backend.DATA, parameters)
        except self.backend.CatalogChanged as error:
            raise ServiceError(str(error), 409) from error

    def selection_rows(self, query, identifiers):
        try:
            return self.backend.READER.selection(
                self.backend.DATA,
                {key: [str(value)] for key, value in query.items()},
                identifiers,
            )
        except self.backend.CatalogChanged as error:
            raise ServiceError(str(error), 409) from error

    def asset_location(self, identifier, path, sort, *, query=None):
        parameters = None if query is None else {
            key: [str(value)] for key, value in query.items()
        }
        try:
            return self.backend.READER.asset_location(
                self.backend.DATA, identifier, path, sort, parameters=parameters
            )
        except self.backend.CatalogChanged as error:
            raise ServiceError(str(error), 409) from error

    def poster(self, file_id, client=None):
        return self.request(
            f"/preview-image/{file_id}",
            query={
                "interactive": 1,
                "wait": 1,
                "client": client or self.preview_client,
            },
            binary=True,
            timeout=5,
        )

    def quick_focus(self, ids):
        self.backend.PREVIEWS.focus(self.quick_client, ids)

    def cached_thumbnail(self, row):
        for target in self.media.poster_candidates(row):
            try:
                data = target.read_bytes()
            except FileNotFoundError:
                continue
            self.backend.cache_maintenance.touch(target.parent)
            return data
        return None

    def cached_poster_path(self, row, *, allow_legacy=False):
        for target in self.media.poster_candidates(row, allow_legacy=allow_legacy):
            if target.is_file():
                self.backend.cache_maintenance.touch(target.parent)
                return str(target)
        return None

    def cached_folder_covers(self, folders):
        if not isinstance(folders, list) or len(folders) > 20:
            raise ValueError("一次最多读取 20 个文件夹封面")
        covers = []
        project_formats = tuple(sorted(LOCAL_PROJECT_PREVIEWS))
        project_slots = ",".join("?" for _ in project_formats)
        with self.backend.db() as connection:
            for entry in folders:
                folder = entry["folder"]
                subtree = (
                    ("f.folder>=? AND f.folder<?", (folder + "/", folder + "0"))
                    if folder else ("f.folder!='.'", ())
                )
                # 先用直属素材的封面，再从下级目录查找已存在的本机缩略图。
                cover = None
                searches = ((("f.folder=?", (folder or ".",)), 12), (subtree, 24))
                for (scope, bounds), limit in searches:
                    rows = [dict(row) for row in connection.execute(
                        f"""SELECT f.path,f.size,f.modified,f.preview_identity,f.kind,f.ext FROM roots r JOIN files f ON f.root=r.id
                            WHERE r.path=? AND f.missing=0
                            AND (f.kind IN ('image','video','document','font') OR f.ext IN ({project_slots})
                                OR {project_companion_filter('f')}) AND """
                        + scope + " ORDER BY f.folder,f.modified DESC,f.id LIMIT ?",
                        (entry["source"], *project_formats, *bounds, limit),
                    )]
                    bind_project_previews(connection, rows)
                    cover = next(
                        (path for row in rows if (path := self.cached_poster_path(row))),
                        None,
                    )
                    if cover is not None:
                        break
                covers.append(cover)
        return covers

    def thumbnail_focus(self, ids):
        self.backend.PREVIEWS.focus(self.gallery_client, ids)

    def information_focus(self, ids):
        self.backend.PREVIEWS.focus(self.information_client, ids)

    def information(self, row, *, interactive=False, readable=True, background_client=None, require_video_format=False):
        folder = self.media.cache_path(row)
        target = folder / "metadata.json"
        result = self.media.cached_metadata(row, require_video_format=require_video_format, allow_legacy=not readable)
        if result is not None:
            self.backend.cache_maintenance.touch(folder)
            return result
        if not readable and self.media.cached_generated_document(row) is None:
            return {"error": "原目录暂不可访问", "unavailable": True}
        with self.backend.cache_maintenance.pin(folder):
            try:
                return self.backend.PREVIEWS.submit(
                    (str(target),),
                    row["id"],
                    lambda: self.media.metadata(row, require_video_format=require_video_format,
                                                verify_source=background_client is not None),
                    client=background_client or self.information_client,
                    interactive=interactive,
                    priority=4 if background_client else 1,
                ).result(timeout=40)
            except self.backend.PreviewBusy as error:
                raise ServiceError(str(error), 429) from error

    def thumbnail(self, row, *, path_only=False, grid=False, priority=2, client=None, interactive=False,
                  mesh_view=None, document_page=None, document_frame=None, local_document_only=False):
        target = self.media.poster_path(row, grid=grid, mesh_view=mesh_view, document_page=document_page, document_frame=document_frame)
        folder = target.parent
        queue = self.backend.PREVIEWS
        key = (str(target),)

        def build():
            def cancelled():
                return not queue.wanted(key)

            pending = f'{row["ext"]}_references_pending'
            needs_links = (pending in row.keys() and row[pending]) or (
                row["ext"] == "idml" and "idml_revision" in row.keys() and "idml_linked_assets" not in row.keys()
            ) or (
                row["ext"] == "xfl" and "xfl_assets_revision" in row.keys() and "xfl_assets" not in row.keys()
            )
            prepared = (self.backend.prepare_linked_poster(row, cancelled, mesh_view=mesh_view, document_page=document_page)
                        if needs_links and not local_document_only else row)
            return self.media.poster(prepared, grid=grid, mesh_view=mesh_view, document_page=document_page, document_frame=document_frame,
                                     local_document_only=local_document_only, cancelled=cancelled)

        with self.backend.cache_maintenance.pin(folder):
            pending_links = "idml_references_pending" in row.keys() and row["idml_references_pending"]
            if not target.is_file() or (pending_links and not local_document_only and (document_page or not row.get("project_preview_png"))):
                try:
                    target = queue.submit(
                        key,
                        row["id"],
                        build,
                        client=client if client is not None else self.gallery_client,
                        interactive=interactive,
                        priority=0 if interactive else priority,
                    ).result(timeout=70)
                except (self.backend.PreviewBusy, self.backend.MediaCancelled) as error:
                    raise ServiceError(str(error), 429) from error
            self.backend.cache_maintenance.touch(target.parent)
            return target if path_only else target.read_bytes()

    def playback_focus(self, client, ids):
        self.backend.PROXIES.focus(client, ids)

    def hover_focus(self, ids):
        self.backend.PREVIEWS.focus(self.hover_client, ids)

    def hover_frame(self, row, position):
        media = self.backend.MediaSupport(self.backend.DATA)
        folder = media.folder(row)
        target = folder / f"frame-{position}.jpg"
        queue = self.backend.PREVIEWS
        key = (str(target),)
        with self.backend.cache_maintenance.pin(folder):
            if not target.is_file():
                target = queue.submit(
                    key,
                    row["id"],
                    lambda: media.frame(
                        row, position, cancelled=lambda: not queue.wanted(key)
                    ),
                    client=self.hover_client,
                    priority=1,
                ).result(timeout=100)
            try:
                metadata = json.loads(
                    (folder / "metadata.json").read_text(encoding="utf-8")
                )
                duration = metadata.get("duration")
            except (OSError, ValueError, AttributeError):
                duration = None
            return target.read_bytes(), duration

    def trash_asset(self, root, identifier):
        backend = self.backend
        with backend.db() as connection:
            item = backend.LibraryFeatures(connection).find_trash(root, identifier)
        # 播放器只读回收站的实际文件，原位置此时可能已被另一份素材占用。
        return {**item, "path": item["payload"]}

    def trash_focus(self, ids, client=None):
        self.backend.PREVIEWS.focus(client or self.trash_client, ids)

    def trash_poster(self, row, client=None):
        media = self.backend.MediaSupport(self.backend.DATA)
        folder = media.folder(row)
        target = folder / "poster.jpg"
        with self.backend.cache_maintenance.pin(folder):
            if not target.is_file():
                target = self.backend.PREVIEWS.submit(
                    (str(target),),
                    row["id"],
                    lambda: media.poster(row),
                    client=client or self.trash_client,
                    interactive=True,
                    priority=0,
                ).result(timeout=75)
            return target.read_bytes()

    def playback_stream(self, row, mode, *, cached_only=False, copy_audio=False, offset_ms=0):
        if self.streams is None:
            return None
        result = self.streams.start(row, mode, cached_only=cached_only, copy_audio=copy_audio, offset_ms=offset_ms)
        if result:
            result["path"] = self.url + result["path"]
        return result

    def playback_source(self, row, *, readable=True, warm_only=False):
        folder = self.media.cache_path(row)
        audio = row["kind"] == "audio"
        target = folder / ("compatible.wav" if audio else "compatible.mp4")
        if target.is_file():
            self.backend.cache_maintenance.touch(folder)
            return {"path": str(target), "mode": "file", "cached": True}
        if self.streams is not None:
            modes = ("stream-audio",) if audio else ("stream-encode", "stream-copy")
            for mode in modes:
                result = self.playback_stream(row, mode, cached_only=True)
                if result:
                    return result
            if readable and not warm_only and (sys.platform == "win32" or not audio):
                # 根据已缓存的封装和编码信息选路，打开时不额外探测 NAS。
                metadata = self.information(row, readable=False)
                mode = preferred_stream_mode(metadata, audio=audio, windows=sys.platform == "win32", extension=row.get("ext"))
                if mode:
                    result = self.playback_stream(row, mode, copy_audio=not audio and metadata.get("audio_codec") == "aac")
                    if result:
                        return result
        if not readable:
            raise OSError("原文件暂不可读，请检查共享目录是否已连接。")
        return {"path": row["path"]}

    def queue_playback_copy(self, row, client):
        media = self.media
        audio = row["kind"] == "audio"
        target = media.folder(row) / ("compatible.wav" if audio else "compatible.mp4")
        if target.is_file():
            ready = Future()
            ready.set_result(target)
            return ready
        queue = self.backend.PROXIES
        key = (str(target),)
        convert = media.audio_proxy if audio else media.proxy
        return queue.submit(
            key,
            row["id"],
            lambda: convert(row, cancelled=lambda: not queue.wanted(key)),
            client=client,
            interactive=True,
            priority=0,
        )

    def playback_copy(self, row, client):
        return self.queue_playback_copy(row, client).result(timeout=620)

    def stop(self):
        if self.streams is not None:
            self.streams.close()
        # 不等待仍在进行的 NAS 读取；其工作线程会随客户端进程退出。
        self.http.sync_jobs.close()
        self.backend.TAG_NOTIFICATIONS.close()
        self.backend.stop_processes()

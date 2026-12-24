#!/usr/bin/env python3
"""Local media index, shared tags, recoverable deletion, and media previews."""
import argparse
from contextlib import closing, contextmanager
import json
import mimetypes
import os
import re
import secrets
import sys
import stat
import sqlite3
import subprocess
import threading
import time
import webbrowser
import uuid
import signal
from concurrent.futures import TimeoutError as PreviewTimeout, wait
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from app_version import VERSION
from folder_picker import choose_folder
from tag_notifications import TagNotifications
from shared_sync import RecycleSnapshots, SyncJobs
from runtime_support import configure_media_libraries

configure_media_libraries()
from library_features import (
    LibraryFeatures,
    LOCK as FEATURE_LOCK,
    initialize as initialize_features,
    labels,
    META,
)
from media_support import ADDITIONAL_AUDIO, ELEMENTARY_VIDEOS, VVC_EXTENSIONS, MediaCancelled, MediaSupport, capabilities, check_cancelled, stop_processes
from design_previews import ANIMATE, PHOTOSHOP, DesignPreviewUnavailable, bind_project_previews
from fbx_previews import external_fbx_textures, read_fbx_source
from gltf_resources import gltf_resource_uris
from idml_links import idml_resource_uris
from usd_previews import USD_LAYERS, usd_resource_uris
from media_colors import COLOR_FAMILIES
from preview_jobs import PREVIEWS, PreviewJobs, PreviewBusy
import cache_maintenance
from catalog_index import (
    configure as configure_catalog,
    initialize as initialize_catalog,
    READER,
    CatalogChanged,
)
from scan_jobs import SCANS
from source_identity import (
    FILE_ATTRIBUTE_DIRECTORY, FILE_ATTRIBUTE_REPARSE_POINT, birth_ns,
    directory_source_identity, source_identity, windows_directory_entries,
)

BASE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
DATA = Path(
    os.environ.get(
        "SUCAIYU_DATA_DIR", str(Path(__file__).resolve().parent / ".library")
    )
)
EXTENSIONS = {
    ".mp4",
    ".mov",
    ".m4v",
    ".webm",
    ".mkv",
    ".avi",
    ".mpg",
    ".mpeg",
    ".mts",
    ".m2ts",
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".bmp",
    ".avif",
    ".mp3",
    ".wav",
    ".m4a",
    ".aac",
    ".flac",
    ".ogg",
}
IMAGES = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".avif"}
AUDIO = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}


def suffixes(value):
    return {"." + ext for ext in value.split()}


IMAGES |= suffixes(
    "3fr erf kdc mrw mos mef dcr iiq rwl k25 bay ptx cap gpr fff arq tif tiff heic heif hif raw dng cr2 cr3 nef nrw arw srf sr2 raf orf rw2 pef srw x3f psd psb ai eps svg svgz ps ico icns tga exr hdr dpx jxl jp2 j2k dds ktx"
)
IMAGES |= suffixes("jls jxr wdp hdp apng")
DESIGN_INTERCHANGE_IMAGES = suffixes("ait epsf iff pam pfm sgi rgb rgba bw pcx pbm pgm ppm pnm")
IMAGES |= DESIGN_INTERCHANGE_IMAGES
IMAGES.update(f".{extension}" for extension in PHOTOSHOP)
AUDIO |= suffixes(
    "aif aiff aifc wma opus ape alac amr ac3 dts mid midi caf mka aiff bwf pcm"
)
AUDIO.update(f".{extension}" for extension in ADDITIONAL_AUDIO)
VIDEO = suffixes(
    "mp4 mov m4v webm mkv avi mpg mpeg mts m2ts ts mxf r3d braw crm ari cine prores 3gp 3g2 flv f4v wmv asf vob ogv m2v divx rm rmvb dv av1"
)
VIDEO.update(f".{extension}" for extension in ELEMENTARY_VIDEOS)
DOCUMENTS = suffixes(
    "pdf txt md rtf doc docx xls xlsx csv tsv ppt pptx pages numbers key epub srt ass ssa vtt lrc"
)
FONTS = suffixes("ttf otf ttc woff woff2 eot")
PROJECTS = suffixes(
    "aep aepx aet mogrt prproj drp dra fcpxml fcpbundle blend c4d max ma mb obj fbx stl ply 3mf gltf glb usd usda usdc usdz skp sketch fig af afdesign afphoto afpub indd indt idml kra ora xcf xd csp clip procreate dxf dwg cdr cdt"
)
PROJECTS.update(f".{extension}" for extension in ANIMATE)
ARCHIVES = suffixes("zip rar 7z tar gz bz2 xz tgz dmg iso")


FILE_KINDS = {
    extension: kind
    for kind, extensions in (
        ("archive", ARCHIVES),
        ("project", PROJECTS),
        ("font", FONTS),
        ("document", DOCUMENTS),
        ("video", VIDEO),
        ("audio", AUDIO),
        ("image", IMAGES),
    )
    for extension in extensions
}


def file_kind(ext):
    return FILE_KINDS.get(ext, "other")


TOKEN = secrets.token_urlsafe(32)
SCAN_LOCK = threading.Lock()
CACHED_CAPABILITIES = capabilities()
TAG_NOTIFICATIONS = TagNotifications()
TAG_SYNC_WAIT = 0.2
POSTER_WAITERS = threading.BoundedSemaphore(6)
PROXIES = PreviewJobs(workers=1, pending=2)


def catalog_snapshot(trash_snapshots):
    catalog = READER.catalog(DATA)
    return {
        **catalog,
        "version": VERSION,
        "capabilities": CACHED_CAPABILITIES,
        "color_families": COLOR_FAMILIES,
        "test_mode": os.environ.get("SUCAIYU_TEST_MODE") == "1",
        "scan": SCANS.status(),
        **trash_snapshots.status(catalog["roots"]),
    }


@contextmanager
def db(data=None):
    c = sqlite3.connect((DATA if data is None else data) / "library.sqlite3", timeout=30)
    c.row_factory = sqlite3.Row
    configure_catalog(c)
    c.execute("PRAGMA busy_timeout=5000")
    try:
        with c:
            yield c
    finally:
        c.close()


def prepare_linked_poster(row, cancelled=None, *, mesh_view=None, document_page=None):
    """首次生成预览时登记链接。浏览列表和初次扫描只使用索引。"""
    extension = row["ext"]
    if extension == "xfl" and "xfl_assets_revision" in row.keys() and "xfl_assets" not in row.keys():
        with db() as connection:
            prepared = dict(row)
            bind_project_previews(connection, (prepared,), for_render=True)
        if prepared["project_preview_revision"] != row["project_preview_revision"]:
            raise DesignPreviewUnavailable("Animate 图库已更新，请刷新目录后重试")
        return prepared
    pending = f"{extension}_references_pending"
    if pending not in row.keys():
        return row
    if mesh_view is None and not document_page and row.get("project_preview_png"):
        return row
    if not row[pending]:
        if extension != "idml" or "idml_revision" not in row.keys() or "idml_linked_assets" in row.keys():
            return row
        with db() as connection:
            prepared = dict(row)
            bind_project_previews(connection, (prepared,), for_render=True)
        if prepared.get("idml_revision") != row["idml_revision"]:
            raise DesignPreviewUnavailable("IDML 链接已更新，请刷新目录后重试")
        return prepared

    def checkpoint():
        check_cancelled(cancelled)

    data = None
    try:
        MediaSupport.check_poster_source(row)
        if extension == "idml":
            uris = idml_resource_uris(row["path"], checkpoint)
        else:
            data = read_fbx_source(row["path"], checkpoint)
            uris = external_fbx_textures(data, row["path"], row["fbx_root"], checkpoint)
        MediaSupport.check_poster_source(row)
    except MediaCancelled:
        raise
    except (OSError, ValueError) as error:
        if mesh_view is None and row.get("project_preview_video"):
            return row
        raise DesignPreviewUnavailable(str(error)) from error
    with db() as connection:
        table = {"fbx": "fbx_dependencies", "idml": "idml_dependencies"}[extension]
        record = connection.execute(
            f"""INSERT INTO {table}(asset,modified,size,identity,uris)
               SELECT id,modified,size,source_identity,? FROM files
               WHERE id=? AND path=? AND modified IS ? AND size IS ? AND source_identity IS ? AND missing=0
               ON CONFLICT(asset) DO UPDATE SET modified=excluded.modified,size=excluded.size,
                 identity=excluded.identity,uris=excluded.uris RETURNING asset""",
            (json.dumps(uris, ensure_ascii=False), row["id"], row["path"], row["modified"], row["size"], row["source_identity"]),
        ).fetchone()
        if record is None:
            raise DesignPreviewUnavailable("原素材已变化，请刷新目录后重试")
        prepared = dict(row)
        bind_project_previews(connection, (prepared,), for_render=True)
    if data is not None:
        prepared["_fbx_source"] = data
    return prepared


class LibraryHTTPServer(ThreadingHTTPServer):
    def __init__(self, *args, **options):
        self.sync_jobs = SyncJobs()
        self.trash_snapshots = RecycleSnapshots()
        super().__init__(*args, **options)

    def server_close(self):
        self.sync_jobs.close()
        super().server_close()


def sync_shared_root(data, root, force, notifications):
    with db(data) as c:
        features = LibraryFeatures(c)
        if not features.same_root(root):
            return False
        before = c.total_changes
        # 移动标签的写入可以重试。共享盘只读时，其他客户端的标签仍然可读。
        try:
            features.publish_pending_tag_moves(root)
            c.commit()
        except (OSError, ValueError):
            c.rollback()
        version = c.execute("PRAGMA data_version").fetchone()[0]
        try:
            changed = features.synchronize(root, force=force)
            if not c.in_transaction and c.execute("PRAGMA data_version").fetchone()[0] != version:
                # 其他库先提交时，本库重新读取一次本机索引。
                changed = features.synchronize(root, force=force) or changed
        except (OSError, ValueError) as error:
            c.rollback()
            c.execute("BEGIN IMMEDIATE")
            if not features.same_root(root):
                return False
            c.execute("INSERT OR IGNORE INTO shared_roots(root) VALUES(?)", (root["id"],))
            c.execute(
                "UPDATE shared_roots SET error=? WHERE root=? AND error IS NOT ?",
                (str(error), root["id"], str(error)),
            )
            changed = False
        touched = c.total_changes != before
    if touched:
        notifications.notify()
    return changed


def sync_shared_trash(http, data, root, notifications):
    changed = False
    snapshots = http.trash_snapshots
    while not http.sync_jobs.closed:
        epoch = snapshots.epoch(root["id"])
        with db(data) as c:
            features = LibraryFeatures(c)
            if not features.same_root(root):
                return changed
            version = c.execute("PRAGMA data_version").fetchone()[0]
            reconciled, items, errors = features.sync_trash_snapshot(roots=[root])
            changed |= reconciled
            if not c.in_transaction and c.execute("PRAGMA data_version").fetchone()[0] != version:
                reconciled, items, errors = features.sync_trash_snapshot(roots=[root])
                changed |= reconciled
            if not features.same_root(root):
                return changed
        published = snapshots.publish(root, epoch, items, errors)
        if published is not None:
            if changed or published:
                notifications.notify()
            return changed
    return changed


def start_trash_jobs(http, data, roots, notifications):
    return {
        root["id"]: http.sync_jobs.submit(
            ("trash", tuple(root)), partial(sync_shared_trash, http, data, root, notifications)
        )
        for root in roots
    }


def wait_for_sync(tasks):
    recent = time.monotonic() - TAG_SYNC_WAIT
    # 已超过响应时限的任务继续运行，同一目录不会重复启动。
    wait([task.future for task in tasks if task.queued_at >= recent], timeout=TAG_SYNC_WAIT)


def load_trash(http):
    data = DATA
    with db(data) as c:
        roots = LibraryFeatures(c).roots()
    jobs = start_trash_jobs(http, data, roots, TAG_NOTIFICATIONS)
    wait_for_sync(jobs.values())
    with db(data) as c:
        roots = LibraryFeatures(c).roots()
    result = http.trash_snapshots.read(roots)
    pending = result["pending_roots"]
    pending.extend(
        root["id"] for root in roots
        if root["id"] in jobs and not jobs[root["id"]].future.done() and root["id"] not in pending
    )
    return result


def synchronize_shared(http, body):
    jobs = http.sync_jobs
    data, notifications = DATA, TAG_NOTIFICATIONS
    cursor = notifications.cursor()
    force = bool(body.get("force"))
    with db(data) as c:
        roots = LibraryFeatures(c).roots()
    tags = {
        root["id"]: jobs.submit(
            ("tags", tuple(root)),
            partial(sync_shared_root, data, root, force, notifications),
            force=force,
        )
        for root in roots
    }
    trash = {} if body.get("tags_only") else start_trash_jobs(http, data, roots, notifications)
    wait_for_sync([*tags.values(), *trash.values()])
    completed = [task.future.result() for task in tags.values() if task.future.done()]
    changed = any(completed)
    result = {
        "changed": changed,
        "pending_tags": [rid for rid, task in tags.items() if not task.future.done()],
        "cursor": cursor,
    }
    if not body.get("tags_only"):
        completed_trash = [task.future.result() for task in trash.values() if task.future.done()]
        result["trash_changed"] = any(completed_trash)
        result["changed"] |= result["trash_changed"]
    with db(data) as c:
        roots = LibraryFeatures(c).roots()
        result["shared_roots"] = [
            dict(row)
            for row in c.execute(
                """SELECT s.root,s.enabled,s.error FROM shared_roots s
                   JOIN roots r ON r.id=s.root WHERE s.enabled=1 OR s.error!=''"""
            )
        ]
        result["errors"] = [
            {"root": row["root"], "error": row["error"]}
            for row in result["shared_roots"] if row["error"]
        ]
        result["pending_moves"] = c.execute("SELECT COUNT(*) FROM pending_tag_moves").fetchone()[0]
        if body.get("watch_id") is not None:
            watched = c.execute(
                "SELECT id,tags FROM files WHERE id=? AND missing=0",
                (int(body["watch_id"]),),
            ).fetchone()
            if watched:
                result["watched"] = dict(watched)
    trash_status = http.trash_snapshots.status(roots)
    if trash_status["trash_count"] is not None:
        result.update(trash_status)
    with READER.lock:
        READER.connect(data)
        result["revision"] = READER.revision()
    watchable = {
        row["root"] for row in result["shared_roots"] if row["enabled"] and not row["error"]
    }
    result["watching"] = notifications.update(
        [Path(root["path"]) / META / "tags-v1" for root in roots if root["id"] in watchable]
    )
    return result


def initialize():
    DATA.mkdir(parents=True, exist_ok=True)
    with db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=FULL")
        c.executescript(
            """CREATE TABLE IF NOT EXISTS roots(id INTEGER PRIMARY KEY, path TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY, root INTEGER, path TEXT UNIQUE,
        name TEXT, folder TEXT, ext TEXT, kind TEXT, size INTEGER, modified REAL,
        favorite INTEGER DEFAULT 0, tags TEXT DEFAULT '', missing INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS directories(root INTEGER, folder TEXT, PRIMARY KEY(root,folder));
        CREATE TABLE IF NOT EXISTS gltf_dependencies(asset INTEGER PRIMARY KEY, uris TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS gltf_delete AFTER DELETE ON files WHEN old.ext='gltf' BEGIN
            DELETE FROM gltf_dependencies WHERE asset=old.id;
        END;
        CREATE TABLE IF NOT EXISTS fbx_dependencies(
            asset INTEGER PRIMARY KEY, modified REAL, size INTEGER, identity TEXT, uris TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS fbx_delete AFTER DELETE ON files WHEN old.ext='fbx' BEGIN
            DELETE FROM fbx_dependencies WHERE asset=old.id;
        END;
        CREATE TABLE IF NOT EXISTS idml_dependencies(
            asset INTEGER PRIMARY KEY, modified REAL, size INTEGER, identity TEXT, uris TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS idml_delete AFTER DELETE ON files WHEN old.ext='idml' BEGIN
            DELETE FROM idml_dependencies WHERE asset=old.id;
        END;
        CREATE TABLE IF NOT EXISTS duplicate_fingerprints(
            asset INTEGER PRIMARY KEY, stamp TEXT NOT NULL, sample TEXT NOT NULL, digest TEXT
        );
        CREATE TABLE IF NOT EXISTS duplicate_members(
            scan TEXT NOT NULL, asset INTEGER NOT NULL, group_no INTEGER NOT NULL,
            path TEXT NOT NULL, size INTEGER NOT NULL, modified REAL, identity TEXT,
            PRIMARY KEY(scan,asset)
        ) WITHOUT ROWID;"""
        )
        c.executescript("""CREATE INDEX IF NOT EXISTS subtitle_sidecars ON files(root,folder)
                            WHERE missing=0 AND ext IN ('srt','vtt');
        CREATE TABLE IF NOT EXISTS subtitle_index(subtitle INTEGER PRIMARY KEY, version TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS subtitle_cues(
            id INTEGER PRIMARY KEY, subtitle INTEGER NOT NULL, start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
            caption TEXT NOT NULL, search_text TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS subtitle_cues_source ON subtitle_cues(subtitle);
        CREATE VIRTUAL TABLE IF NOT EXISTS subtitle_fts USING fts5(
            search_text,content='subtitle_cues',content_rowid='id',tokenize='trigram'
        );
        CREATE TRIGGER IF NOT EXISTS subtitle_cue_added AFTER INSERT ON subtitle_cues BEGIN
            INSERT INTO subtitle_fts(rowid,search_text) VALUES(new.id,new.search_text);
        END;
        CREATE TRIGGER IF NOT EXISTS subtitle_cue_removed AFTER DELETE ON subtitle_cues BEGIN
            INSERT INTO subtitle_fts(subtitle_fts,rowid,search_text) VALUES('delete',old.id,old.search_text);
        END;
        CREATE TABLE IF NOT EXISTS subtitle_hits(
            scan TEXT NOT NULL, ordinal INTEGER NOT NULL, asset INTEGER NOT NULL, identity TEXT,
            subtitle INTEGER NOT NULL, subtitle_identity TEXT, subtitle_modified REAL, subtitle_path TEXT NOT NULL,
            start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, caption TEXT NOT NULL,
            PRIMARY KEY(scan,ordinal)
        ) WITHOUT ROWID;""")
        c.execute("""CREATE TABLE IF NOT EXISTS assistant_changes(
            plan TEXT NOT NULL, asset INTEGER NOT NULL, original TEXT NOT NULL, applied TEXT NOT NULL,
            undone INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(plan,asset)
        ) WITHOUT ROWID""")
        root_columns = {row[1] for row in c.execute("PRAGMA table_info(roots)")}
        for column in ("smb_address", "smb_location"):
            if column not in root_columns:
                c.execute(f"ALTER TABLE roots ADD COLUMN {column} TEXT")
        file_columns = {row[1] for row in c.execute("PRAGMA table_info(files)")}
        for column in ("source_identity", "preview_identity"):
            if column not in file_columns:
                c.execute(f"ALTER TABLE files ADD COLUMN {column} TEXT")
        c.execute(
            "CREATE INDEX IF NOT EXISTS files_source_identity ON files(root,source_identity)"
            " WHERE source_identity IS NOT NULL AND missing=0"
        )
        if "source_identity" not in {row[1] for row in c.execute("PRAGMA table_info(directories)")}:
            c.execute("ALTER TABLE directories ADD COLUMN source_identity TEXT")
        c.execute(
            "CREATE INDEX IF NOT EXISTS directories_source_identity ON directories(root,source_identity)"
            " WHERE source_identity IS NOT NULL"
        )
        initialize_features(c)
        initialize_catalog(c)
        if c.execute("INSERT OR IGNORE INTO catalog_schema VALUES(8)").rowcount:
            c.execute("UPDATE files SET kind='project' WHERE ext='ply' AND kind='other'")
        if c.execute("INSERT OR IGNORE INTO catalog_schema VALUES(9)").rowcount:
            c.execute("UPDATE files SET kind='image' WHERE (ext='dpx' AND kind='video') OR (ext='hif' AND kind='other')")
        if c.execute("INSERT OR IGNORE INTO catalog_schema VALUES(10)").rowcount:
            c.execute("UPDATE files SET kind='image' WHERE ext IN ('jls','jxr','wdp','hdp') AND kind='other'")
        if c.execute("INSERT OR IGNORE INTO catalog_schema VALUES(11)").rowcount:
            c.execute("UPDATE files SET kind='image' WHERE ext='apng' AND kind='other'")
        if c.execute("INSERT OR IGNORE INTO catalog_schema VALUES(12)").rowcount:
            c.execute("UPDATE files SET kind='project' WHERE ext IN ('af','afpub') AND kind='other'")
        if c.execute("INSERT OR IGNORE INTO catalog_schema VALUES(13)").rowcount:
            c.execute("UPDATE files SET kind='project' WHERE ext='procreate' AND kind='other'")
        if c.execute("INSERT OR IGNORE INTO catalog_schema VALUES(14)").rowcount:
            c.execute("UPDATE files SET kind='project' WHERE ext='dxf' AND kind='other'")
        if c.execute("INSERT OR IGNORE INTO catalog_schema VALUES(15)").rowcount:
            c.execute("UPDATE files SET kind='project' WHERE ext='dwg' AND kind='other'")
        if c.execute("INSERT OR IGNORE INTO catalog_schema VALUES(16)").rowcount:
            c.execute("UPDATE files SET kind='project' WHERE ext IN ('usda','usdc') AND kind='other'")
        if c.execute("INSERT OR IGNORE INTO catalog_schema VALUES(17)").rowcount:
            c.execute("UPDATE files SET kind='project' WHERE ext IN ('3mf','cdr','cdt') AND kind='other'")
        if c.execute("INSERT OR IGNORE INTO catalog_schema VALUES(18)").rowcount:
            for kind, extensions in (("image", ("pdd",)), ("video", ELEMENTARY_VIDEOS), ("audio", ADDITIONAL_AUDIO)):
                slots = ",".join("?" for _ in extensions)
                c.execute(f"UPDATE files SET kind=? WHERE kind='other' AND ext IN ({slots})", (kind, *extensions))
        if c.execute("INSERT OR IGNORE INTO catalog_schema VALUES(19)").rowcount:
            c.execute("UPDATE files SET kind='project' WHERE ext='indt' AND kind='other'")
        if c.execute("INSERT OR IGNORE INTO catalog_schema VALUES(20)").rowcount:
            for kind, extensions in (
                ("image", {"psdt"} | {extension[1:] for extension in DESIGN_INTERCHANGE_IMAGES}),
                ("video", VVC_EXTENSIONS),
            ):
                slots = ",".join("?" for _ in extensions)
                c.execute(f"UPDATE files SET kind=? WHERE kind='other' AND ext IN ({slots})", (kind, *extensions))
        if c.execute("INSERT OR IGNORE INTO catalog_schema VALUES(21)").rowcount:
            c.execute("UPDATE files SET kind='project' WHERE kind='other' AND ext IN ('fla','xfl')")
        # 旧库只需补建一次目录树，后续由扫描发布和还原维护。
        if not c.execute("SELECT 1 FROM catalog_schema WHERE version=3").fetchone():
            for row in c.execute("SELECT root,folder FROM catalog_folder_totals"):
                parts = Path(row["folder"]).parts
                for length in range(1, len(parts) + 1):
                    c.execute(
                        "INSERT OR IGNORE INTO directories(root,folder) VALUES(?,?)",
                        (row["root"], Path(*parts[:length]).as_posix()),
                    )
            c.execute("INSERT OR IGNORE INTO catalog_schema VALUES(3)")


SCAN_IGNORED_DIRECTORIES = {
    "#recycle", "#snapshot", "@eadir", "@recycle", "$recycle.bin", "system volume information",
}


@contextmanager
def scan_snapshot():
    staging = DATA / ("scan-stage-" + uuid.uuid4().hex + ".sqlite3")
    try:
        with closing(sqlite3.connect(staging)) as connection:
            connection.executescript(
                "PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;"
                "CREATE TABLE items(path TEXT PRIMARY KEY,name TEXT,folder TEXT,ext TEXT,kind TEXT,size INTEGER,modified REAL,source_identity TEXT);"
                "CREATE TABLE dirs(folder TEXT PRIMARY KEY,source_identity TEXT,observed INTEGER DEFAULT 0);"
                "CREATE TABLE gltf_dependencies(path TEXT PRIMARY KEY,uris TEXT NOT NULL);"
                "CREATE INDEX dirs_source_identity ON dirs(source_identity) WHERE source_identity IS NOT NULL;"
            )
            yield staging, connection
    finally:
        staging.unlink(missing_ok=True)


def scan_file_values(path, name, folder, size, modified, identity):
    extension = os.path.splitext(name)[1].lower()
    return (path, name, folder, extension[1:], file_kind(extension),
            size, modified, identity)


def scan_folder_name(name):
    return not name.startswith(".") and name.casefold() not in SCAN_IGNORED_DIRECTORIES


def scan_directory_entries(directory):
    native = windows_directory_entries(directory)
    # 重解析点交给标准扫描判定类型，例如同步盘的占位文件。
    if native is not None and not any(
        item.attributes & FILE_ATTRIBUTE_REPARSE_POINT for name, item in native.items() if not name.startswith(".")
    ):
        for name, item in native.items():
            is_dir = bool(item.attributes & FILE_ATTRIBUTE_DIRECTORY)
            if name.startswith(".") or is_dir and not scan_folder_name(name):
                continue
            # 与 os.stat 的浮点时间转换一致，旧索引和预览缓存可以继续命中。
            seconds, ns = divmod(item.modified_ns, 1_000_000_000)
            yield name, os.path.join(directory, name), is_dir, item.size, seconds + 1e-9 * ns, item.identity
        return

    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.name.startswith(".") or entry.is_symlink():
                continue
            is_dir = entry.is_dir(follow_symlinks=False)
            if is_dir and (not scan_folder_name(entry.name) or getattr(entry, "is_junction", lambda: False)()):
                continue
            status = entry.stat(follow_symlinks=False)
            if not is_dir and not stat.S_ISREG(status.st_mode):
                continue
            observed = native.get(entry.name) if native is not None else None
            identity = source_identity(status)
            if observed and observed.identity and observed.created_ns == birth_ns(status) and (
                is_dir or (observed.size, observed.modified_ns) == (status.st_size, status.st_mtime_ns)
            ):
                identity = observed.identity
            yield entry.name, entry.path, is_dir, status.st_size, status.st_mtime, identity


def stage_mesh_dependencies(connection, path, library, extension):
    refs = gltf_resource_uris(path, library) if extension == "gltf" else usd_resource_uris(path, library)
    if refs is not None:
        connection.execute("INSERT OR REPLACE INTO gltf_dependencies VALUES(?,?)",
                           (str(path), json.dumps(refs, ensure_ascii=False)))


def walk_scan(connection, directory, folder, report, *, indexed_children=(), library=None):
    pending = [(directory, folder, directory_source_identity(directory) if folder != "." else None)]
    files = directories = 0
    batch = []
    last_report = 0
    while pending:
        directory, folder, identity = pending.pop()
        connection.execute("INSERT OR REPLACE INTO dirs VALUES(?,?,1)", (folder, identity))
        directories += 1
        try:
            for name, path, is_dir, size, modified, identity in scan_directory_entries(directory):
                if is_dir:
                    child = name if folder == "." else folder + "/" + name
                    if child in indexed_children:
                        connection.execute("INSERT OR REPLACE INTO dirs VALUES(?,?,1)", (child, identity))
                    else:
                        pending.append((Path(path), child, identity))
                    continue
                batch.append(scan_file_values(path, name, folder, size, modified, identity))
                extension = batch[-1][3]
                if extension in USD_LAYERS or extension == "gltf":
                    stage_mesh_dependencies(connection, path, library or directory, extension)
                files += 1
                if len(batch) >= 1000:
                    connection.executemany("INSERT OR REPLACE INTO items VALUES(?,?,?,?,?,?,?,?)", batch)
                    batch.clear()
                now = time.monotonic()
                if now - last_report > 0.3:
                    report(phase="walking", files=files, directories=directories)
                    last_report = now
        except OSError as error:
            raise ValueError("无法读取目录或文件：" + str(error.filename or directory)) from error
    if batch:
        connection.executemany("INSERT OR REPLACE INTO items VALUES(?,?,?,?,?,?,?,?)", batch)
    return files, directories


def prune_scan_snapshot(connection, root, folder):
    scope = ""
    arguments = (root,)
    if folder:
        # BINARY 排序中，子目录前缀“folder/”的下一个边界是“folder0”。
        scope = " AND folder>=? AND folder<? AND (folder=? OR folder>=?)"
        arguments = (root, folder, folder + "0", folder, folder + "/")
    connection.execute(
        "UPDATE files SET missing=1 WHERE root=? AND missing=0" + scope
        + " AND NOT EXISTS(SELECT 1 FROM scan_stage.items s WHERE s.path=files.path)",
        arguments,
    )
    connection.execute(
        "DELETE FROM directories WHERE root=?" + scope
        + " AND NOT EXISTS(SELECT 1 FROM scan_stage.dirs s WHERE s.folder=directories.folder)",
        arguments,
    )


def publish_scan_snapshot(connection, root):
    connection.execute(
        """INSERT OR IGNORE INTO directories(root,folder)
        SELECT ?,folder FROM scan_stage.dirs WHERE observed=0""", (root,)
    )
    connection.execute(
        """INSERT INTO directories(root,folder,source_identity)
        SELECT ?,folder,source_identity FROM scan_stage.dirs WHERE observed=1
        ON CONFLICT(root,folder) DO UPDATE SET source_identity=excluded.source_identity
        WHERE directories.source_identity IS NOT excluded.source_identity""", (root,)
    )
    connection.execute(
        """INSERT INTO files(root,path,name,folder,ext,kind,size,modified,source_identity,preview_identity,name_key)
        SELECT ?,s.path,s.name,s.folder,s.ext,s.kind,s.size,s.modified,s.source_identity,lower(hex(randomblob(16))),
            CASE WHEN existing.id IS NULL THEN catalog_name_key(s.name) ELSE '' END
        FROM scan_stage.items s LEFT JOIN files existing ON existing.path=s.path
        WHERE existing.id IS NULL OR existing.root IS NOT ? OR existing.name IS NOT s.name
            OR existing.folder IS NOT s.folder OR existing.ext IS NOT s.ext OR existing.kind IS NOT s.kind
            OR existing.size IS NOT s.size OR existing.modified IS NOT s.modified OR existing.missing!=0
            OR existing.source_identity IS NOT s.source_identity
        ON CONFLICT(path) DO UPDATE SET root=excluded.root,name=excluded.name,folder=excluded.folder,
        ext=excluded.ext,kind=excluded.kind,size=excluded.size,modified=excluded.modified,
        missing=0,source_identity=excluded.source_identity,
        preview_identity=CASE WHEN
            files.root IS NOT excluded.root OR files.ext IS NOT excluded.ext OR files.kind IS NOT excluded.kind
            OR files.size IS NOT excluded.size OR files.modified IS NOT excluded.modified
            OR (files.source_identity IS NOT NULL AND excluded.source_identity IS NOT NULL
                AND files.source_identity!=excluded.source_identity)
            OR (files.missing!=0 AND (files.source_identity IS NULL
                OR files.source_identity IS NOT excluded.source_identity))
            THEN excluded.preview_identity ELSE files.preview_identity END""",
        (root, root),
    )
    changed_gltf = connection.execute(
        """INSERT INTO gltf_dependencies(asset,uris)
        SELECT f.id,s.uris FROM scan_stage.gltf_dependencies s JOIN files f ON f.path=s.path
        WHERE f.root=?
        ON CONFLICT(asset) DO UPDATE SET uris=excluded.uris WHERE gltf_dependencies.uris!=excluded.uris
        RETURNING asset""",
        (root,),
    ).fetchall()
    # 已有素材库首次登记外部引用时，也刷新旧的目录视图与预览版本。
    connection.executemany("UPDATE files SET preview_identity=lower(hex(randomblob(16))) WHERE id=?", changed_gltf)


def recovery_directory(root, folder):
    # 只有明确不存在的目录才回到上一级。网络错误或拒绝访问要令整次核对失败。
    while folder:
        directory = root.joinpath(*folder.split("/"))
        try:
            status = directory.lstat()
            if stat.S_ISDIR(status.st_mode) and directory.resolve(strict=True) == directory:
                return folder
        except (FileNotFoundError, NotADirectoryError) as error:
            if getattr(error, "winerror", None) not in (None, 2, 3, 267):
                raise
        folder = folder.rpartition("/")[0]
    return ""


def indexed_child_folders(connection, root, folder):
    prefix = folder + "/" if folder else ""
    where = "root=? AND folder<>'.' AND instr(substr(folder,?),'/')=0"
    arguments = (root, len(prefix) + 1)
    if folder:
        where += " AND folder>=? AND folder<?"
        arguments += (prefix, folder + "0")
    return {
        row[0] for row in connection.execute("SELECT folder FROM directories WHERE " + where, arguments)
    }


def find_relocated_branch(staging, directory, children, identity):
    # 当前分支消失时，只在已知邻居的直属目录里核对原编号。
    if staging.execute("SELECT 1 FROM dirs WHERE source_identity=?", (identity,)).fetchone():
        return None
    found = None
    for child in sorted(children):
        if not staging.execute("SELECT 1 FROM dirs WHERE folder=?", (child,)).fetchone():
            continue
        sibling = directory / child.rsplit("/", 1)[-1]
        try:
            if sibling.resolve(strict=True) != sibling:
                continue
            for name, path, is_dir, _, _, observed in scan_directory_entries(sibling):
                if is_dir and observed == identity:
                    if found is not None:
                        return None
                    found = (Path(path), child + "/" + name)
        except PermissionError:
            # 其他项目可能单独设置了读取权限。
            continue
    return found


def prune_recovery_snapshot(connection, root, folder, children):
    for child in children:
        if connection.execute("SELECT 1 FROM scan_stage.dirs WHERE folder=?", (child,)).fetchone() is None:
            prune_scan_snapshot(connection, root, child)
    connection.execute(
        "UPDATE files SET missing=1 WHERE root=? AND folder=? AND missing=0"
        " AND NOT EXISTS(SELECT 1 FROM scan_stage.items s WHERE s.path=files.path)",
        (root, folder or "."),
    )


def snapshot_move_scope(connection, root, folder, only_children, children):
    # 未完整补查的子目录继续保留原索引，不能把其中的路径认定为已移动。
    scope = ""
    arguments = [root]
    if only_children:
        seen = (row[0] for row in connection.execute("SELECT folder FROM scan_stage.dirs"))
        removed = children.difference(seen)
        scope = """ AND (f.folder=? OR EXISTS (
            SELECT 1 FROM json_each(?) d
            WHERE f.folder=d.value OR substr(f.folder,1,length(d.value)+1)=d.value||'/'
        ))"""
        arguments.extend((folder or ".", json.dumps(sorted(removed), ensure_ascii=False)))
    elif folder:
        scope = " AND f.folder>=? AND f.folder<? AND (f.folder=? OR f.folder>=?)"
        arguments.extend((folder, folder + "0", folder, folder + "/"))
    return scope, arguments


def snapshot_folder_moves(connection, scope, arguments):
    # 已存在的目标、仍存在的原位置、重复文件号均无法证明是同一次移动。
    candidates = connection.execute(
        """SELECT f.folder,s.folder FROM scan_stage.dirs s
        CROSS JOIN directories f ON f.root=? AND f.source_identity=s.source_identity
        WHERE s.source_identity IS NOT NULL AND f.folder<>'.'
          AND NOT EXISTS(SELECT 1 FROM directories d WHERE d.root=f.root AND d.folder=s.folder)
          AND NOT EXISTS(SELECT 1 FROM scan_stage.dirs d WHERE d.folder=f.folder)
          AND NOT EXISTS(SELECT 1 FROM directories d WHERE d.root=f.root
              AND d.source_identity=f.source_identity AND d.folder<>f.folder)
          AND NOT EXISTS(SELECT 1 FROM scan_stage.dirs d WHERE d.source_identity=s.source_identity
              AND d.folder<>s.folder)""" + scope + " ORDER BY f.folder",
        arguments,
    )
    moves = {}
    for old, new in candidates:
        # 父目录改名已涵盖路径后缀未改变的子目录，只发布额外移动。
        parent = old.rpartition("/")[0]
        while parent and parent not in moves:
            parent = parent.rpartition("/")[0]
        if not parent or moves[parent] + old[len(parent):] != new:
            moves[old] = new
    return moves


def stage_snapshot_moves(connection, scope, arguments):

    # 先排除索引中仍在原位置的素材，再核对新增路径的文件号与时间。
    create_staged_moves(connection)
    connection.execute(
        """INSERT INTO watched_moves
           WITH added AS MATERIALIZED (
               SELECT s.path,s.source_identity,s.size,s.modified FROM scan_stage.items s
               WHERE s.source_identity IS NOT NULL AND NOT EXISTS (
                   SELECT 1 FROM files current WHERE current.path=s.path AND current.missing=0
               )
           ), unique_added AS (
               SELECT path,source_identity,size,modified FROM added
               GROUP BY source_identity HAVING COUNT(*)=1
           )
           SELECT f.id,f.path,s.path FROM unique_added s
           CROSS JOIN files f ON f.root=? AND f.source_identity=s.source_identity AND f.missing=0
           WHERE f.path<>s.path AND f.size=s.size AND f.modified=s.modified
             AND NOT EXISTS(SELECT 1 FROM scan_stage.items prior WHERE prior.path=f.path)
             AND NOT EXISTS(
                 SELECT 1 FROM files other WHERE other.root=f.root AND other.source_identity=f.source_identity
                 AND other.missing=0 AND other.id<>f.id
             )""" + scope,
        arguments,
    )
    return apply_staged_moves(connection)


def scan(path, progress=None, *, folder="", reconcile=False, recursive=True, tracked=(), smb=None):
    report = progress or (lambda **values: None)
    validate_tracked_paths(tracked)
    if not SCAN_LOCK.acquire(blocking=False):
        raise ValueError("已有扫描任务正在运行")
    try:
        root = Path(path).expanduser().resolve()
        if not root.is_dir():
            raise ValueError("文件夹不存在或无法读取，请检查路径。")
        if folder:
            if watched_relative_path(folder) is None:
                raise ValueError("索引中的文件夹路径无效。")
        requested_folder = folder
        if reconcile:
            available_folder = recovery_directory(root, folder)
            recursive = recursive and available_folder == folder
            folder = available_folder
        directory = root.joinpath(*folder.split("/")) if folder else root
        children = set()
        missing_identity = None
        if folder or reconcile:
            with db() as c:
                library = c.execute("SELECT id FROM roots WHERE path=?", (str(root),)).fetchone()
                if library is None or (folder and c.execute(
                    "SELECT 1 FROM directories WHERE root=? AND folder=?", (library[0], folder)
                ).fetchone() is None):
                    raise ValueError("请从素材库中选择已索引的文件夹。")
                if reconcile and not recursive:
                    children = indexed_child_folders(c, library[0], folder)
                    if requested_folder != folder:
                        prefix = folder + "/" if folder else ""
                        branch = prefix + requested_folder[len(prefix):].split("/", 1)[0]
                        prior = c.execute(
                            "SELECT source_identity FROM directories WHERE root=? AND folder=?",
                            (library[0], branch),
                        ).fetchone()
                        missing_identity = prior[0] if prior else None
            if not directory.is_dir() or directory.resolve(strict=True) != directory:
                raise ValueError("文件夹位置已改变，请刷新它的上一级目录。")
        if not os.access(directory, os.R_OK | os.X_OK):
            raise ValueError("没有读取此文件夹的权限。")
        mount = {"path": str(root), "smb_location": smb[1].url} if smb else None
        if sys.platform == "darwin" or mount:
            from desktop.native_smb import require_saved_share
            with db() as c:
                registered = c.execute("SELECT * FROM roots WHERE path=?", (str(root),)).fetchone()
            if registered is not None:
                require_saved_share(registered)
            if mount:
                require_saved_share(mount)
        with scan_snapshot() as (staging, temporary):
            count, directory_count = walk_scan(
                temporary, directory, folder or ".", report, indexed_children=children, library=root
            )
            if missing_identity and (relocated := find_relocated_branch(temporary, directory, children, missing_identity)):
                moved_files, moved_directories = walk_scan(
                    temporary, *relocated,
                    lambda files, directories, **status: report(
                        files=count + files, directories=directory_count + directories, **status
                    ),
                    library=root,
                )
                count += moved_files
                directory_count += moved_directories
            temporary.commit()
            report(
                phase="publishing", files=count, directories=directory_count,
                folder=folder, source=str(root)
            )
            if reconcile:
                root.stat()
            if mount:
                require_saved_share(mount)
            # 遍历 NAS 时不锁住索引写入。完整读取后一次提交，保留原路径的收藏和标签。
            with FEATURE_LOCK, db() as c:
                c.execute("ATTACH DATABASE ? AS scan_stage", (str(staging),))
                existing = True
                if not folder and not reconcile:
                    existing = c.execute("INSERT OR IGNORE INTO roots(path) VALUES(?)", (str(root),)).rowcount == 0
                library = c.execute(
                    "SELECT id FROM roots WHERE path=?", (str(root),)
                ).fetchone()
                if library is None:
                    raise ValueError("素材库已断开。")
                rid = library[0]
                if mount:
                    # 共享位置和索引一起提交，标签同步才能验证当前挂载。
                    c.execute(
                        "UPDATE roots SET smb_address=COALESCE(smb_address,?),smb_location=? WHERE id=?",
                        (smb[0].url, mount["smb_location"], rid),
                    )
                only_children = reconcile and not recursive
                renamed_folders = {}
                renamed = {}
                moved = 0
                if existing:
                    scope, arguments = snapshot_move_scope(c, rid, folder, only_children, children)
                    renamed_folders = snapshot_folder_moves(c, scope, arguments)
                    moved = stage_snapshot_moves(c, scope, arguments)
                    if moved:
                        LibraryFeatures(c).remember_watched_tag_moves(rid)
                        renamed = tracked_staged_moves(c, tracked)
                if only_children:
                    prune_recovery_snapshot(c, rid, folder, children)
                else:
                    prune_scan_snapshot(c, rid, folder)
                publish_scan_snapshot(c, rid)
            if renamed or renamed_folders:
                # 目录和路径变化同一事务提交后，窗口才可以更新选择和草稿。
                report(folder=folder, source=str(root), renamed=renamed, renamed_folders=renamed_folders)
            if not existing or mount or moved:
                TAG_NOTIFICATIONS.notify()
            return count
    finally:
        SCAN_LOCK.release()


def start_catalog_scan(body, *, smb=None):
    path = body.get("path")
    if not isinstance(path, str) or not path.strip() or len(path) > 4096:
        raise ValueError("文件夹路径无效")
    folder = body.get("folder", "")
    if not isinstance(folder, str) or len(folder) > 4096:
        raise ValueError("索引中的文件夹路径无效")
    reconcile, recursive = body.get("reconcile", False), body.get("recursive", True)
    if not isinstance(reconcile, bool) or not isinstance(recursive, bool):
        raise ValueError("扫描范围无效")
    tracked = body.get("tracked", ())
    validate_tracked_paths(tracked)
    scanner = partial(
        scan, reconcile=reconcile, recursive=recursive if reconcile else True, tracked=tracked, smb=smb
    )
    return SCANS.start(path, scanner, folder=folder)


def watched_relative_path(value):
    if not isinstance(value, str) or len(value) > 4096:
        raise ValueError("文件变化路径无效。")
    parts = value.split("/")
    if any(not part or part in {".", ".."} or any(char in part for char in "\\:\0") for part in parts):
        raise ValueError("文件变化路径无效。")
    if any(part.startswith(".") or part.casefold() in SCAN_IGNORED_DIRECTORIES for part in parts):
        return None
    return value


def watched_rename_paths(renames, changes):
    if not isinstance(renames, (list, tuple)) or len(renames) > 256:
        raise ValueError("重命名通知列表无效。")
    destinations = {}
    for pair in renames:
        old = watched_relative_path(pair.get("old"))
        new = watched_relative_path(pair.get("new"))
        if old in changes and new in changes and old != new:
            first = destinations.pop(old, old)
            # 同批连续改名从最初的路径跟到最终路径，竞争同一目标时不沿用身份。
            destinations[new] = None if new in destinations else first
    return {new: old for new, old in destinations.items() if old and old != new}


def create_staged_moves(connection):
    connection.execute(
        """CREATE TEMP TABLE watched_moves(
        id INTEGER PRIMARY KEY, old_path TEXT NOT NULL, new_path TEXT NOT NULL UNIQUE)"""
    )


def apply_staged_moves(connection):
    connection.execute(
        "DELETE FROM files WHERE missing=1 AND path IN (SELECT new_path FROM watched_moves)"
    )
    return connection.execute(
        """UPDATE files SET path=s.path,name=s.name,folder=s.folder,ext=s.ext,kind=s.kind,
        source_identity=s.source_identity,
        preview_identity=CASE WHEN files.ext=s.ext AND files.kind=s.kind
            THEN COALESCE(files.preview_identity,files.path) ELSE lower(hex(randomblob(16))) END
        FROM watched_moves m JOIN scan_stage.items s ON s.path=m.new_path
        WHERE files.id=m.id"""
    ).rowcount


def apply_watched_renames(connection, root, rid, moves, aliases, tracked):
    if not moves:
        return 0, {}, {}
    renamed_folders = {}
    create_staged_moves(connection)
    for new, old in moves.items():
        old_path = str(root.joinpath(*old.split("/")))
        new = aliases.get(new, new)
        new_path = str(root.joinpath(*new.split("/")))
        if old_path == new_path:
            continue
        directory = connection.execute(
            "SELECT 1 FROM scan_stage.dirs WHERE folder=?", (new,)
        ).fetchone()
        if directory:
            if connection.execute("SELECT 1 FROM scan_stage.dirs WHERE folder=?", (old,)).fetchone():
                continue
            if connection.execute(
                "SELECT 1 FROM directories WHERE root=? AND folder=?", (rid, new)
            ).fetchone():
                continue
            if connection.execute(
                "SELECT 1 FROM directories WHERE root=? AND folder=?", (rid, old)
            ).fetchone():
                renamed_folders[old] = new
            target_path = "? || substr(f.path, length(?) + 1)"
            source_scope = "f.folder>=? AND f.folder<? AND (f.folder=? OR f.folder>=?)"
            values = (new_path, old_path, rid, old, old + "0", old, old + "/")
        else:
            target_path = "?"
            source_scope = "f.path=?"
            values = (new_path, rid, old_path)
        connection.execute(
            "INSERT OR IGNORE INTO watched_moves SELECT f.id,f.path,s.path"
            " FROM files f JOIN scan_stage.items s ON s.path=" + target_path
            + " WHERE f.root=? AND f.missing=0 AND " + source_scope
            + " AND f.size=s.size AND f.modified=s.modified"
            " AND (f.source_identity IS NULL OR s.source_identity IS NULL OR f.source_identity=s.source_identity)"
            " AND NOT EXISTS(SELECT 1 FROM scan_stage.items old WHERE old.path=f.path)"
            " AND NOT EXISTS(SELECT 1 FROM files existing WHERE existing.path=s.path AND existing.missing=0)",
            values,
        )
    moved = apply_staged_moves(connection)
    return moved, tracked_staged_moves(connection, tracked) if moved else {}, renamed_folders


def tracked_staged_moves(connection, tracked):
    if not tracked:
        return {}
    connection.execute("CREATE TEMP TABLE watched_selection(path TEXT PRIMARY KEY)")
    connection.executemany(
        "INSERT OR IGNORE INTO watched_selection VALUES(?)", ((item,) for item in tracked)
    )
    return dict(connection.execute(
        "SELECT old_path,new_path FROM watched_moves m CROSS JOIN watched_selection s ON s.path=m.old_path"
    ).fetchall())


def validate_tracked_paths(tracked):
    if not isinstance(tracked, (tuple, list)) or len(tracked) > 10000 or any(
        not isinstance(item, str) or len(item) > 4096 for item in tracked
    ):
        raise ValueError("选中素材路径无效。")


def refresh_catalog_entries(path, entries, renames=(), tracked=()):
    if not isinstance(entries, list) or not 1 <= len(entries) <= 256:
        raise ValueError("文件变化列表无效。")
    changes = {}
    for entry in entries:
        relative = watched_relative_path(entry.get("path"))
        if relative is None:
            continue
        changes[relative] = changes.get(relative, False) or entry.get("tree") is True
    if not changes:
        return {"changed": False}
    moves = watched_rename_paths(renames, changes)
    validate_tracked_paths(tracked)
    if not SCAN_LOCK.acquire(blocking=False):
        return None
    try:
        root = Path(path).resolve(strict=True)
        if not root.is_dir():
            raise ValueError("素材库不可读取。")
        with db() as c:
            library = c.execute("SELECT * FROM roots WHERE path=?", (str(root),)).fetchone()
        if library is None:
            return {"changed": False}
        if sys.platform == "darwin":
            from desktop.native_smb import require_saved_share
            require_saved_share(library)
        rid = library["id"]
        with scan_snapshot() as (staging, temporary):
            paths, subtrees, covered = set(), set(), set()
            aliases = {}
            ordered = sorted(changes, key=lambda relative: (relative.count("/"), relative))
            for relative in ordered:
                target = root.joinpath(*relative.split("/"))
                parents = target.relative_to(root).parents
                if any(parent.as_posix() in covered for parent in parents):
                    continue
                try:
                    status = target.lstat()
                    resolved = target.resolve(strict=True)
                except (FileNotFoundError, NotADirectoryError) as error:
                    if getattr(error, "winerror", None) not in (None, 2, 3, 267):
                        raise
                    paths.add(str(target))
                    subtrees.add(relative)
                    covered.add(relative)
                    continue
                # 符号链接和目录联接与整库扫描一样不纳入索引。
                if resolved != target or not (stat.S_ISREG(status.st_mode) or stat.S_ISDIR(status.st_mode)):
                    paths.add(str(target))
                    subtrees.add(relative)
                    covered.add(relative)
                    continue
                resolved_relative = resolved.relative_to(root)
                canonical = resolved_relative.as_posix()
                if relative != canonical:
                    aliases[relative] = canonical
                if stat.S_ISDIR(status.st_mode):
                    if not changes[relative]:
                        continue
                    subtrees.update((relative, canonical))
                    if canonical not in covered:
                        walk_scan(temporary, resolved, canonical, lambda **_: None, library=root)
                    covered.update((relative, canonical))
                else:
                    temporary.execute(
                        "INSERT OR REPLACE INTO items VALUES(?,?,?,?,?,?,?,?)",
                        scan_file_values(str(resolved), resolved.name, resolved_relative.parent.as_posix(),
                                         status.st_size, status.st_mtime, source_identity(status)),
                    )
                    extension = resolved.suffix.lower()[1:]
                    if extension in USD_LAYERS or extension == "gltf":
                        stage_mesh_dependencies(temporary, resolved, root, extension)
                    if changes[relative]:
                        subtrees.add(relative)
                paths.add(str(target))
                temporary.executemany(
                    "INSERT OR IGNORE INTO dirs(folder) VALUES(?)",
                    ((parent.as_posix(),) for parent in resolved_relative.parents),
                )
            if not paths:
                return {"changed": False}
            root.stat()
            temporary.commit()
            with FEATURE_LOCK, db() as c:
                if not c.execute("SELECT 1 FROM roots WHERE id=? AND path=?", (rid, str(root))).fetchone():
                    return {"changed": False}
                c.execute("ATTACH DATABASE ? AS scan_stage", (str(staging),))
                moved, renamed, renamed_folders = apply_watched_renames(c, root, rid, moves, aliases, tracked)
                if moved:
                    LibraryFeatures(c).remember_watched_tag_moves(rid)
                before_updates = c.total_changes
                c.executemany(
                    "UPDATE files SET missing=1 WHERE root=? AND path=? AND missing=0"
                    " AND NOT EXISTS(SELECT 1 FROM scan_stage.items s WHERE s.path=files.path)",
                    ((rid, target) for target in paths),
                )
                for folder in subtrees:
                    prune_scan_snapshot(c, rid, folder)
                publish_scan_snapshot(c, rid)
                result = {
                    "changed": moved > 0 or c.total_changes > before_updates,
                    "renamed": renamed,
                    "renamed_folders": renamed_folders,
                }
            if moved:
                TAG_NOTIFICATIONS.notify()
            return result
    finally:
        SCAN_LOCK.release()


def check_selected_paths(connection, identifiers, expected):
    if expected is None:
        return
    notice = "选中的素材已移动或移除，请刷新后重新选择。"
    if not isinstance(expected, dict) or len(expected) != len(identifiers):
        raise ValueError(notice)
    for start in range(0, len(identifiers), 400):
        batch = identifiers[start : start + 400]
        slots = ",".join("?" for _ in batch)
        rows = list(
            connection.execute(
                f"SELECT id,path FROM files WHERE missing=0 AND id IN ({slots})", batch
            )
        )
        if len(rows) != len(batch) or any(
            expected.get(str(row["id"])) != row["path"] for row in rows
        ):
            raise ValueError(notice)


class Handler(BaseHTTPRequestHandler):
    request_size_limit = 65536

    def log_message(self, *args):
        pass

    def reply(self, data, status=200):
        payload = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def allowed_request(self):
        expected = f"127.0.0.1:{self.server.server_port}"
        if self.headers.get("Host") != expected:
            self.reply({"error": "Host rejected"}, 403)
            return False
        origin = self.headers.get("Origin")
        if origin and origin != "http://" + expected:
            self.reply({"error": "Origin rejected"}, 403)
            return False
        return True

    def do_GET(self):
        if not self.allowed_request():
            return
        try:
            self.get()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except (PreviewBusy, PreviewTimeout, MediaCancelled) as e:
            try:
                self.reply(
                    {"error": str(e) or "正在生成预览，稍后重试", "pending": True}, 429
                )
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
        except Exception as e:
            self.reply({"error": str(e)}, 500)

    def get(self):
        url = urlparse(self.path)
        if url.path == "/api/health":
            return self.reply({"app": "sucaiyu", "version": VERSION})
        if url.path == "/api/catalog":
            return self.reply({**catalog_snapshot(self.server.trash_snapshots), "token": TOKEN})
        if url.path == "/api/items":
            try:
                return self.reply(
                    READER.items(DATA, parse_qs(url.query, keep_blank_values=True))
                )
            except CatalogChanged as error:
                return self.reply({"error": str(error), "code": "catalog_changed"}, 409)
        if url.path == "/api/scan-status":
            return self.reply(SCANS.status(parse_qs(url.query).get("id", [None])[0]))
        if url.path == "/api/library":
            trash = load_trash(self.server)
            with db() as c:
                features = LibraryFeatures(c)
                roots = [{**dict(r), **features.status(r)} for r in features.roots()]
                self.reply(
                    {
                        "roots": roots,
                        "trash_count": len(trash["items"]),
                        "trash_errors": trash["errors"],
                        "version": VERSION,
                        "capabilities": capabilities(),
                        "test_mode": os.environ.get("SUCAIYU_TEST_MODE") == "1",
                        "directories": [
                            dict(r) for r in c.execute("SELECT root,folder FROM directories")
                        ],
                        "files": [
                            dict(r)
                            for r in c.execute(
                                "SELECT id,root,path,name,folder,ext,kind,size,modified,favorite,tags,missing,name_key,rating"
                                " FROM files WHERE missing=0"
                            )
                        ],
                        "token": TOKEN,
                    }
                )
            return
        if url.path == "/api/trash":
            return self.reply(load_trash(self.server))
        if url.path.startswith("/trash-preview/"):
            parts = url.path.split("/")
            if len(parts) != 5:
                return self.reply({"error": "Not found"}, 404)
            _, _, root, identifier, action = parts
            with db() as c:
                try:
                    item = LibraryFeatures(c).find_trash(root, identifier)
                except (ValueError, OSError) as error:
                    return self.reply({"error": str(error)}, 404)
            row = {**item, "path": item["payload"]}
            media = MediaSupport(DATA)
            if action == "metadata":
                return self.reply(media.metadata(row))
            if action == "frame":
                if row["kind"] != "video":
                    return self.reply({"error": "仅视频支持滑动预览"}, 400)
                path = media.frame(row, parse_qs(url.query).get("position", ["0"])[0])
            elif action == "poster":
                path = media.poster(row)
            elif action == "media":
                path = Path(row["path"])
            elif action == "compatible":
                path = media.folder(row) / "compatible.mp4"
            else:
                return self.reply({"error": "Not found"}, 404)
            if not path.is_file():
                return self.reply({"error": "预览不存在"}, 404)
            return self.send_file(path, media=True)
        if url.path.startswith(
            ("/api/metadata/", "/preview-image/", "/compatible/", "/preview-frame/")
        ):
            with db() as c:
                row = c.execute(
                    "SELECT * FROM files WHERE id=? AND missing=0",
                    (int(url.path.rsplit("/", 1)[-1]),),
                ).fetchone()
                if row is not None and row["kind"] == "project":
                    row = dict(row)
                    bind_project_previews(c, (row,), for_render=True)
            if not row:
                return self.reply({"error": "素材已移走或在回收站中"}, 404)
            media = MediaSupport(DATA)
            folder = media.folder(row)
            query = parse_qs(url.query)
            client = query.get("client", [None])[0]
            interactive = query.get("interactive", ["0"])[0] == "1"
            action = (
                "metadata"
                if url.path.startswith("/api/metadata/")
                else "frame"
                if url.path.startswith("/preview-frame/")
                else "poster"
                if url.path.startswith("/preview-image/")
                else "compatible"
            )
            position = max(0, min(80, int(query.get("position", ["0"])[0])))
            target = folder / (
                "metadata.json"
                if action == "metadata"
                else f"frame-{position}.jpg"
                if action == "frame"
                else "poster.jpg"
                if action == "poster"
                else "compatible.mp4"
            )
            if action == "poster" and row["kind"] == "project":
                target = media.poster_path(row)
            if action == "compatible":
                if not target.is_file():
                    return self.reply({"error": "请先生成兼容预览"}, 404)
                return self.send_file(target, media=True)
            pending_links = (action == "poster" and "idml_references_pending" in row.keys()
                             and row["idml_references_pending"] and not row.get("project_preview_png"))
            if target.is_file() and not pending_links:
                return (
                    self.reply(json.loads(target.read_text()))
                    if action == "metadata"
                    else self.send_file(target, media=True)
                )
            key = (str(target),)

            def cancelled():
                return not PREVIEWS.wanted(key)

            task = (
                (lambda: media.metadata(row))
                if action == "metadata"
                else (lambda: media.frame(row, position, cancelled=cancelled))
                if action == "frame"
                else (lambda: media.poster(prepare_linked_poster(row, cancelled), cancelled=cancelled))
            )
            future = PREVIEWS.submit(
                key,
                row["id"],
                task,
                client,
                interactive and action == "poster",
                priority=0
                if interactive or action == "frame"
                else 1
                if action == "metadata"
                else 2,
            )
            wait_for_poster = (
                action == "poster"
                and bool(client)
                and query.get("wait") == ["1"]
                and POSTER_WAITERS.acquire(blocking=False)
            )
            try:
                result = future.result(
                    timeout=1.2 if wait_for_poster else 0.08 if client else 65
                )
            finally:
                if wait_for_poster:
                    POSTER_WAITERS.release()
            return (
                self.reply(result)
                if action == "metadata"
                else self.send_file(result, media=True)
            )
        if url.path.startswith("/media/"):
            with db() as c:
                row = c.execute(
                    "SELECT path FROM files WHERE id=? AND missing=0",
                    (url.path.split("/")[-1],),
                ).fetchone()
            if row:
                try:
                    return self.send_file(Path(row["path"]), media=True)
                except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
                    pass
            return self.reply({"error": "素材已移动或所在磁盘未连接，请重新扫描。"}, 404)
        static = {
            "/": "index.html",
            "/app.js": "app.js",
            "/style.css": "style.css",
            "/library.js": "library.js",
            "/app-icon.png": "app-icon.png",
            "/features.js": "features.js",
            "/preferences.js": "preferences.js",
            "/catalog.js": "catalog.js",
            "/selection.js": "selection.js",
            "/icon-light.png": "icon-light.png",
            "/icon-dark.png": "icon-dark.png",
        }
        if url.path in static:
            return self.send_file(BASE / "web" / static[url.path])
        self.reply({"error": "Not found"}, 404)

    def send_file(self, path, media=False):
        # 打开后从同一文件句柄读取长度和内容，避免重复探测 NAS。
        with path.open("rb") as f:
            size = os.fstat(f.fileno()).st_size
            start, end = 0, size - 1
            partial = False
            raw = self.headers.get("Range") if media else None
            if raw:
                match = re.fullmatch(r"bytes=(\d*)-(\d*)", raw)
                if not match or not any(match.groups()):
                    return self.reply({"error": "Invalid range"}, 416)
                a, b = match.groups()
                if a:
                    start, end = int(a), min(int(b), end) if b else end
                else:
                    start = max(0, size - int(b))
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                partial = True
            self.send_response(206 if partial else 200)
            self.send_header(
                "Content-Type",
                mimetypes.guess_type(str(path))[0] or "application/octet-stream",
            )
            self.send_header("Content-Length", str(max(0, end - start + 1)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "same-origin")
            if media:
                self.send_header("Content-Security-Policy", "sandbox; default-src 'none'")
            self.send_header(
                "Cache-Control", "private, max-age=3600" if media else "no-cache"
            )
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            f.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = f.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def do_POST(self):
        if not self.allowed_request():
            return
        if self.headers.get("X-Library-Token") != TOKEN:
            return self.reply({"error": "请刷新页面重试。"}, 403)
        try:
            length = int(self.headers.get("Content-Length", 0))
            limit = 8 * 1024**2 if self.path == "/api/rating" else self.request_size_limit
            if not 0 <= length <= limit:
                raise ValueError("请求过大")
            body = json.loads(self.rfile.read(length) or "{}")
            if not isinstance(body, dict):
                raise ValueError("请求格式错误")
            if self.path == "/api/choose":
                return self.reply({"path": choose_folder()})
            if self.path == "/api/scan-start":
                return self.reply(start_catalog_scan(body))
            if self.path == "/api/scan":
                return self.reply({"count": scan(body["path"])})
            if self.path == "/api/trash-prepare":
                with db() as c:
                    item = LibraryFeatures(c).find_trash(body["root"], body["id"])
                MediaSupport(DATA).proxy({**item, "path": item["payload"]})
                return self.reply(
                    {"url": f"/trash-preview/{item['root']}/{item['id']}/compatible"}
                )
            if self.path == "/api/preview-focus":
                client = body.get("client")
                ids = body.get("ids", [])
                if (
                    not isinstance(client, str)
                    or not re.fullmatch("[A-Za-z0-9:-]{1,80}", client)
                    or not isinstance(ids, list)
                    or len(ids) > 500
                ):
                    raise ValueError("预览范围无效")
                PREVIEWS.focus(client, [int(identifier) for identifier in ids])
                PROXIES.focus(client, [int(identifier) for identifier in ids])
                return self.reply({"ok": True})
            if self.path == "/api/prepare":
                with db() as c:
                    row = c.execute(
                        "SELECT * FROM files WHERE id=? AND missing=0",
                        (int(body["id"]),),
                    ).fetchone()
                if not row:
                    raise ValueError("素材不存在")
                media = MediaSupport(DATA)
                target = media.folder(row) / "compatible.mp4"
                client = body.get("client")
                if not target.is_file():
                    key = (str(target),)
                    future = PROXIES.submit(
                        key,
                        row["id"],
                        lambda: media.proxy(
                            row, cancelled=lambda: not PROXIES.wanted(key)
                        ),
                        client=client,
                        interactive=True,
                        priority=0,
                    )
                    try:
                        timeout = 1.5 if body.get("wait") else 0.08
                        future.result(timeout=timeout if body.get("async") else 610)
                    except PreviewTimeout:
                        return self.reply({"pending": True}, 202)
                return self.reply({"url": "/compatible/" + str(row["id"])})
            if self.path == "/api/shared-enable":
                with FEATURE_LOCK, db() as c:
                    LibraryFeatures(c).enable(body["root"])
                TAG_NOTIFICATIONS.notify()
                return self.reply({"ok": True})
            if self.path == "/api/wait-tags":
                return self.reply(
                    {"waited": TAG_NOTIFICATIONS.wait(int(body["after"]))}
                )
            if self.path == "/api/sync-tags":
                return self.reply(synchronize_shared(self.server, body))
            if self.path in ("/api/recycle", "/api/restore", "/api/purge"):
                selected = body.get(
                    "ids" if self.path.endswith("recycle") else "items", []
                )
                if not isinstance(selected, list) or not 1 <= len(selected) <= 5000:
                    raise ValueError("请选择 1 到 5000 个素材")
                with FEATURE_LOCK, db() as c:
                    features = LibraryFeatures(c)
                    if self.path.endswith("recycle"):
                        identifiers = list(dict.fromkeys(int(fid) for fid in selected))
                        check_selected_paths(c, identifiers, body.get("expected_paths"))
                        result = features.recycle(identifiers)
                        affected = {
                            row[0] for row in c.execute(
                                "SELECT root FROM files WHERE id IN (SELECT value FROM json_each(?))",
                                (json.dumps(result["processed"]),),
                            )
                        }
                    else:
                        result = features.restore(selected) if self.path.endswith("restore") else features.purge(
                            selected, body.get("confirmation")
                        )
                        affected = {int(item["root"]) for item in result["processed"]}
                if affected:
                    self.server.trash_snapshots.invalidate(affected)
                    TAG_NOTIFICATIONS.notify()
                return self.reply(result)
            if self.path == "/api/rename":
                identifier = int(body["id"])
                stem, path = body.get("stem"), body.get("path")
                if not isinstance(stem, str) or not isinstance(path, str):
                    raise ValueError("文件名无效")
                if not SCAN_LOCK.acquire(blocking=False):
                    raise ValueError("正在扫描素材，请稍后重试。")
                try:
                    with FEATURE_LOCK, db() as c:
                        result = LibraryFeatures(c).rename_asset(identifier, path, stem)
                finally:
                    SCAN_LOCK.release()
                return self.reply(result)
            if self.path == "/api/update":
                with FEATURE_LOCK, db() as c:
                    check_selected_paths(c, [int(body["id"])], body.get("expected_paths"))
                    row = c.execute(
                        "SELECT * FROM files WHERE id=?", (int(body["id"]),)
                    ).fetchone()
                    if not row:
                        raise ValueError("素材不存在")
                    actual = row["tags"]
                    if "tags" in body:
                        values = LibraryFeatures(c).set_tags(
                            [
                                (
                                    row["id"],
                                    labels(str(body["tags"])[:2000]),
                                    body.get("base_tags"),
                                )
                            ]
                        )
                        actual = values[row["id"]]
                    if "favorite" in body:
                        c.execute(
                            "UPDATE files SET favorite=? WHERE id=?",
                            (int(bool(body["favorite"])), row["id"]),
                        )
                return self.reply({"ok": True, "tags": actual})
            if self.path == "/api/tags":
                ids = list({int(i) for i in body["ids"]})
                tags = [str(t).strip() for t in body["tags"] if str(t).strip()]
                mode = body.get("mode", "append")
                if not ids or not tags or len(ids) > 5000:
                    raise ValueError("请选择 1 到 5000 个素材，并输入标签")
                if mode not in ("append", "remove"):
                    raise ValueError("不支持此标签操作")
                with FEATURE_LOCK, db() as c:
                    # 大批量编辑仅在这次事务中扩大页缓存，减少重读和中途写回。
                    if len(ids) >= 256:
                        c.execute("PRAGMA cache_size=-16384")
                    check_selected_paths(c, ids, body.get("expected_paths"))
                    actual = LibraryFeatures(c).set_tags(
                        [(fid, tags, None) for fid in ids],
                        append=mode == "append",
                        remove=mode == "remove",
                    )
                return self.reply({"ok": True, "tags": actual})
            if self.path == "/api/rating":
                ids = list(dict.fromkeys(int(value) for value in body["ids"]))
                if not ids or len(ids) > 5000:
                    raise ValueError("请选择 1 到 5000 个素材")
                with FEATURE_LOCK, db() as c:
                    check_selected_paths(c, ids, body.get("expected_paths"))
                    result = LibraryFeatures(c).set_rating(ids, body.get("rating"))
                if result["ratings"]:
                    TAG_NOTIFICATIONS.notify()
                return self.reply(result)
            if self.path in ("/api/reveal", "/api/open"):
                with db() as c:
                    check_selected_paths(c, [int(body["id"])], body.get("expected_paths"))
                    row = c.execute(
                        "SELECT path FROM files WHERE id=?", (int(body["id"]),)
                    ).fetchone()
                if not row or not Path(row["path"]).is_file():
                    raise ValueError("找不到原文件")
                if sys.platform == "win32":
                    if self.path.endswith("reveal"):
                        subprocess.Popen(["explorer.exe", "/select," + row["path"]])
                    else:
                        os.startfile(row["path"])
                elif sys.platform == "darwin":
                    subprocess.Popen(
                        ["open", "-R", row["path"]]
                        if self.path.endswith("reveal")
                        else ["open", row["path"]]
                    )
                else:
                    subprocess.Popen(
                        [
                            "xdg-open",
                            str(Path(row["path"]).parent)
                            if self.path.endswith("reveal")
                            else row["path"],
                        ]
                    )
                return self.reply({"ok": True})
            if self.path == "/api/remove":
                identifier = int(body["id"])
                with FEATURE_LOCK, db() as c:
                    c.execute("DELETE FROM files WHERE root=?", (identifier,))
                    c.execute("DELETE FROM directories WHERE root=?", (identifier,))
                    removed = c.execute("DELETE FROM roots WHERE id=?", (identifier,)).rowcount
                    c.execute("DELETE FROM shared_roots WHERE root=?", (identifier,))
                self.server.trash_snapshots.invalidate({identifier})
                if removed:
                    TAG_NOTIFICATIONS.notify()
                return self.reply({"ok": True})
            self.reply({"error": "Not found"}, 404)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except (PreviewBusy, PreviewTimeout) as e:
            self.reply({"error": str(e) or "正在生成预览", "pending": True}, 429)
        except Exception as e:
            self.reply({"error": str(e)}, 400)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--ready-file")
    parser.add_argument("--fallback-port", action="store_true")
    args = parser.parse_args()
    initialize()
    cache_maintenance.start(DATA)

    def terminate(*args):
        stop_processes()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, terminate)
    try:
        server = LibraryHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError:
        if not args.fallback_port:
            raise
        server = LibraryHTTPServer(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{server.server_port}"
    if args.ready_file:
        ready = Path(args.ready_file)
        temporary = ready.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(
                {"url": url, "app": "sucaiyu", "version": VERSION, "pid": os.getpid()}
            ),
            encoding="utf-8",
        )
        temporary.replace(ready)
    print(f"素材中心已启动：{url}\n关闭此窗口或按 Ctrl+C 退出。", flush=True)
    if not args.no_browser:
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        TAG_NOTIFICATIONS.close()
        server.server_close()
        if args.ready_file:
            Path(args.ready_file).unlink(missing_ok=True)


if __name__ == "__main__":
    main()

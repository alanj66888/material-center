import http.client
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server
import library_features
from catalog_index import CatalogReader
from source_identity import FILE_ATTRIBUTE_REPARSE_POINT, WindowsDirectoryEntry


class LibraryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data = server.DATA
        server.DATA = Path(self.tmp.name) / "data"
        server.initialize()
        self.root = Path(self.tmp.name) / "clips"
        self.root.mkdir()
        (self.root / "sample.mp4").write_bytes(b"0123456789")
        (self.root / "ignore.txt").write_text("ignore")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "still.jpg").write_bytes(b"picture")
        self.reader = CatalogReader()
        reader_patch = patch.object(server, "READER", self.reader)
        reader_patch.start()
        self.addCleanup(reader_patch.stop)
        self.notifications = server.TagNotifications()
        notifications_patch = patch.object(
            server, "TAG_NOTIFICATIONS", self.notifications
        )
        notifications_patch.start()
        self.addCleanup(notifications_patch.stop)
        self.addCleanup(self.notifications.close)
        self.http = server.LibraryHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def tearDown(self):
        self.http.shutdown()
        self.http.server_close()
        if self.reader.connection:
            self.reader.connection.close()
        server.DATA = self.old_data
        self.tmp.cleanup()

    def request(self, method, path, data=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.http.server_port)
        conn.request(
            method, path, json.dumps(data) if data is not None else None, headers or {}
        )
        response = conn.getresponse()
        result = (response.status, dict(response.headers), response.read())
        conn.close()
        return result

    def test_trash_previews_are_read_only_and_stop_after_restore(self):
        server.scan(self.root)
        with server.db() as c:
            file = dict(c.execute("SELECT * FROM files WHERE ext='mp4'").fetchone())
            result = server.LibraryFeatures(c).recycle([file["id"]])
            self.assertEqual(len(result["processed"]), 1)
            item = server.LibraryFeatures(c).trash_entries()[0][0]
        base = f"/trash-preview/{item['root']}/{item['id']}/"
        self.assertEqual(
            self.request("GET", base + "media", headers={"Range": "bytes=2-5"})[2],
            b"2345",
        )
        with patch.object(
            server.MediaSupport, "metadata", return_value={"width": 320, "height": 180}
        ):
            status, _, body = self.request("GET", base + "metadata")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["width"], 320)
        poster = server.DATA / "mock-frame.jpg"
        poster.write_bytes(b"frame-test")
        with patch.object(server.MediaSupport, "frame", return_value=poster) as frame:
            self.assertEqual(
                self.request("GET", base + "frame?position=60")[2], b"frame-test"
            )
            self.assertEqual(frame.call_args.args[1], "60")
            self.assertEqual(frame.call_args.args[0]["path"], item["payload"])
        self.assertTrue(Path(item["payload"]).is_file())
        self.assertFalse(Path(file["path"]).exists())
        self.assertNotEqual(self.request("GET", base + "anything")[0], 200)
        self.assertEqual(
            self.request(
                "POST", "/api/trash-prepare", {"root": item["root"], "id": item["id"]}
            )[0],
            403,
        )
        with server.db() as c:
            server.LibraryFeatures(c).restore(
                [{"root": item["root"], "id": item["id"]}]
            )
        self.assertNotEqual(self.request("GET", base + "media")[0], 200)
        self.assertEqual(Path(file["path"]).read_bytes(), b"0123456789")

    def test_scan_update_rescan_and_missing(self):
        self.assertEqual(server.scan(self.root), 3)
        with server.db() as c:
            f = dict(c.execute("SELECT * FROM files WHERE ext='mp4'").fetchone())
        status, _, _ = self.request(
            "POST",
            "/api/update",
            {"id": f["id"], "favorite": 1, "tags": "风景"},
            {"X-Library-Token": server.TOKEN},
        )
        self.assertEqual(status, 200)
        server.scan(self.root)
        with server.db() as c:
            row = c.execute("SELECT * FROM files WHERE id=?", (f["id"],)).fetchone()
            self.assertEqual((row["favorite"], row["tags"]), (1, "风景"))
        (self.root / "sample.mp4").unlink()
        server.scan(self.root)
        status, _, body = self.request("GET", "/api/library")
        self.assertEqual(len(json.loads(body)["files"]), 2)
        self.assertEqual(self.request("GET", "/media/" + str(f["id"]))[0], 404)

    def test_stale_cross_page_selection_does_not_tag_or_recycle_the_wrong_file(self):
        server.scan(self.root)
        with server.db() as c:
            files = list(c.execute("SELECT id,path FROM files ORDER BY id"))
        first, second = files[:2]
        ids = [first["id"], second["id"]]
        paths = {str(first["id"]): first["path"], str(second["id"]): first["path"]}
        headers = {"X-Library-Token": server.TOKEN}
        for action in ("tags", "recycle"):
            self.assertEqual(
                self.request(
                    "POST",
                    f"/api/{action}",
                    {
                        "ids": ids,
                        "tags": ["批次"],
                        "expected_paths": paths,
                    },
                    headers,
                )[0],
                400,
            )
        self.assertTrue(all(Path(row["path"]).is_file() for row in files))
        with server.db() as c:
            self.assertEqual(
                c.execute("SELECT COUNT(*) FROM files WHERE tags!=''").fetchone()[0], 0
            )

    def test_range_and_request_boundaries(self):
        server.scan(self.root)
        with server.db() as c:
            fid = c.execute("SELECT id FROM files WHERE ext='mp4'").fetchone()[0]
        url = "/media/" + str(fid)
        status, headers, body = self.request("GET", url, headers={"Range": "bytes=2-5"})
        self.assertEqual(
            (status, body, headers["Content-Range"]), (206, b"2345", "bytes 2-5/10")
        )
        self.assertEqual(
            self.request("GET", url, headers={"Range": "bytes=-3"})[2], b"789"
        )
        self.assertEqual(
            self.request("GET", url, headers={"Range": "bytes=20-"})[0], 416
        )
        self.assertEqual(self.request("GET", "/../../etc/passwd")[0], 404)
        self.assertEqual(
            self.request("POST", "/api/scan", {"path": str(self.root)})[0], 403
        )
        self.assertEqual(
            self.request(
                "POST",
                "/api/scan",
                {"path": str(self.root)},
                {"X-Library-Token": server.TOKEN, "Origin": "https://example.com"},
            )[0],
            403,
        )
        self.assertEqual(
            self.request("GET", "/api/library", headers={"Host": "example.com"})[0], 403
        )
        self.assertEqual(
            self.request(
                "GET", "/api/library", headers={"Origin": "https://example.com"}
            )[0],
            403,
        )
        self.assertEqual(
            self.request(
                "POST",
                "/api/scan",
                {},
                {"X-Library-Token": server.TOKEN, "Content-Length": "-1"},
            )[0],
            400,
        )
        self.assertEqual(
            json.loads(self.request("GET", "/api/health")[2])["app"], "sucaiyu"
        )

    def test_scan_failure_keeps_existing_index(self):
        server.scan(self.root)
        with patch(
            "server.scan_directory_entries", side_effect=OSError("simulated NAS read failure")
        ):
            with self.assertRaises(ValueError):
                server.scan(self.root)
        with server.db() as c:
            self.assertEqual(
                c.execute("SELECT COUNT(*) FROM files WHERE missing=0").fetchone()[0], 3
            )

    def test_windows_enumeration_matches_standard_file_metadata(self):
        file = self.root / "带空格的素材 1.txt"
        file.write_bytes(b"sample")
        os.utime(file, ns=(1_234_567_890_123_456_700, 1_850_494_321_123_456_700))
        (self.root / "#snapshot").mkdir()
        (self.root / ".隐藏.txt").touch()
        native = server.windows_directory_entries(self.root)
        if native is None:
            self.skipTest("测试卷不提供目录文件编号")
        with patch("server.os.scandir", side_effect=AssertionError("原生枚举已提供同一份目录数据")):
            actual = {row[0]: row[1:] for row in server.scan_directory_entries(self.root)}
        with patch("server.windows_directory_entries", return_value=None):
            expected = {row[0]: row[1:] for row in server.scan_directory_entries(self.root)}
        self.assertEqual(actual.keys(), expected.keys())
        for name, values in actual.items():
            self.assertEqual(values[:2], expected[name][:2])
            if not values[1]:
                self.assertEqual(values[2:4], expected[name][2:4])
                self.assertEqual(values[3], (self.root / name).stat().st_mtime)

    def test_reparse_point_keeps_standard_directory_fallback(self):
        entries = {"sub": WindowsDirectoryEntry(0, 0, 0, None, FILE_ATTRIBUTE_REPARSE_POINT)}
        with patch("server.windows_directory_entries", return_value=entries):
            paths = {row[0] for row in server.scan_directory_entries(self.root)}
        self.assertEqual(paths, {"sample.mp4", "ignore.txt", "sub"})

    def test_scoped_scan_updates_only_the_requested_subtree(self):
        parent = self.root.resolve() / "sub"
        folder = parent / "带 %_"
        sibling = parent / "带 %_0"
        for directory in (folder, sibling, folder / "旧子目录"):
            directory.mkdir()
        stable = folder / "保留.txt"
        stable.write_text("stable", encoding="utf-8")
        (folder / "旧子目录" / "删除.txt").touch()
        (sibling / "保留.txt").touch()
        server.scan(self.root)
        with server.db() as c:
            c.execute(
                "UPDATE files SET tags='项目', favorite=1 WHERE path=?", (str(stable),)
            )
        (folder / "旧子目录" / "删除.txt").unlink()
        (folder / "旧子目录").rmdir()
        (folder / "新增.txt").touch()
        (sibling / "未刷新.txt").touch()
        (parent / "不读取.txt").touch()
        (folder / "空目录").mkdir()
        real_scan = server.scan_directory_entries

        def scoped_walk(path):
            self.assertTrue(Path(path).is_relative_to(folder))
            return real_scan(path)

        with patch("server.scan_directory_entries", side_effect=scoped_walk):
            self.assertEqual(server.scan(self.root, folder="sub/带 %_"), 2)
        with server.db() as c:
            paths = {row[0] for row in c.execute("SELECT path FROM files WHERE missing=0")}
            self.assertIn(str(folder / "新增.txt"), paths)
            self.assertNotIn(str(folder / "旧子目录" / "删除.txt"), paths)
            self.assertIn(str(sibling / "保留.txt"), paths)
            self.assertNotIn(str(sibling / "未刷新.txt"), paths)
            self.assertNotIn(str(parent / "不读取.txt"), paths)
            directories = {row[0] for row in c.execute("SELECT folder FROM directories")}
            self.assertIn("sub/带 %_/空目录", directories)
            self.assertIn("sub/带 %_0", directories)
            self.assertNotIn("sub/带 %_/旧子目录", directories)
            row = c.execute(
                "SELECT tags,favorite FROM files WHERE path=?", (str(stable),)
            ).fetchone()
            self.assertEqual(tuple(row), ("项目", 1))

        def interrupted_walk(path):
            if Path(path) == folder / "空目录":
                raise PermissionError("模拟 NAS 子目录权限变更")
            return real_scan(path)

        stable.unlink()
        with patch("server.scan_directory_entries", side_effect=interrupted_walk):
            with self.assertRaises(ValueError):
                server.scan(self.root, folder="sub/带 %_")
        with self.assertRaises(ValueError):
            server.scan(self.root, folder="../其他目录")
        with server.db() as c:
            self.assertEqual(
                paths, {row[0] for row in c.execute("SELECT path FROM files WHERE missing=0")}
            )

    def test_recovery_reconciles_only_visible_scope_and_removes_missing_children(self):
        root = self.root.resolve()
        branch = root / "sub"
        stable = branch / "已知"
        removed = branch / "要删除"
        for folder in (stable, removed):
            folder.mkdir()
            (folder / "之前.txt").touch()
        server.scan(root)
        (stable / "稍后可见.txt").touch()
        removed.rename(root / "移到别处")
        (branch / "still.jpg").unlink()
        (branch / "直属新增.txt").touch()
        new = branch / "新增目录" / "深层"
        new.mkdir(parents=True)
        (new / "素材.txt").touch()
        (root / "别处新增.txt").touch()
        real_walk = server.scan_directory_entries

        def scoped_walk(path):
            self.assertTrue(Path(path) == branch or Path(path).is_relative_to(new.parent))
            return real_walk(path)

        with patch("server.scan_directory_entries", side_effect=scoped_walk):
            self.assertEqual(server.scan(root, folder="sub", reconcile=True, recursive=False), 2)
        with server.db() as c:
            paths = {row[0] for row in c.execute("SELECT path FROM files WHERE missing=0")}
            self.assertIn(str(stable / "之前.txt"), paths)
            self.assertIn(str(new / "素材.txt"), paths)
            self.assertIn(str(branch / "直属新增.txt"), paths)
            self.assertNotIn(str(removed / "之前.txt"), paths)
            self.assertNotIn(str(stable / "稍后可见.txt"), paths)
            self.assertNotIn(str(root / "别处新增.txt"), paths)
        stable.rename(root / "又移走了")
        reports = []
        server.scan(
            root, folder="sub/已知", reconcile=True, recursive=True,
            progress=lambda **update: reports.append(update),
        )
        self.assertEqual(reports[-1]["folder"], "sub")
        with server.db() as c:
            self.assertIsNone(c.execute("SELECT 1 FROM directories WHERE folder='sub/已知'").fetchone())
            self.assertIsNotNone(c.execute("SELECT 1 FROM directories WHERE folder='sub/新增目录/深层'").fetchone())

    def test_recovery_follows_confirmed_folders_from_an_old_index(self):
        root = self.root.resolve()
        current = root / "sub" / "当前"
        current.mkdir()
        media = current / "原素材.txt"
        media.touch()
        (root / "空目录").mkdir()
        (root / "同名替换").mkdir()
        with server.db() as c:
            c.execute("DROP INDEX directories_source_identity")
            c.execute("ALTER TABLE directories DROP COLUMN source_identity")
            c.execute("INSERT INTO directories(root,folder) VALUES(1,'旧索引目录')")
        server.initialize()
        with server.db() as c:
            self.assertEqual(tuple(c.execute("SELECT folder,source_identity FROM directories").fetchone()),
                             ("旧索引目录", None))
        server.scan(root)
        with server.db() as c:
            if not c.execute("SELECT source_identity FROM directories WHERE folder='空目录'").fetchone()[0]:
                self.skipTest("此文件系统不提供稳定目录编号")
            before = tuple(c.execute("SELECT id,preview_identity FROM files WHERE path=?", (str(media),)).fetchone())
        (root / "sub").rename(root / "新上级")
        (root / "新上级" / "当前").rename(root / "新上级" / "独立改名")
        (root / "空目录").rename(root / "空目录改名")
        (root / "同名替换").rename(root.parent / "移出库")
        (root / "同名替换").mkdir()
        reports = []
        server.scan(root, folder="sub/当前", reconcile=True, recursive=False, tracked=[str(media)],
                    progress=lambda **update: reports.append(update))
        moved = root / "新上级" / "独立改名" / media.name
        self.assertEqual(reports[-1]["renamed"], {str(media): str(moved)})
        self.assertEqual(reports[-1]["renamed_folders"], {
            "sub": "新上级", "sub/当前": "新上级/独立改名", "空目录": "空目录改名",
        })
        with server.db() as c:
            self.assertEqual(tuple(c.execute("SELECT id,preview_identity FROM files WHERE path=?", (str(moved),)).fetchone()), before)
            self.assertIsNotNone(c.execute("SELECT 1 FROM directories WHERE folder='同名替换'").fetchone())

    def test_recovery_finds_current_folder_inside_an_indexed_sibling(self):
        root = self.root.resolve()
        current = root / "sub" / "正在浏览"
        current.mkdir()
        media = current / "原素材.txt"
        media.write_text("原片", encoding="utf-8")
        destination = root / "归档"
        unrelated = destination / "其他项目"
        unrelated.mkdir(parents=True)
        (unrelated / "继续保留.txt").touch()
        server.scan(root)
        with server.db() as c:
            if not c.execute("SELECT source_identity FROM directories WHERE folder='sub'").fetchone()[0]:
                self.skipTest("此文件系统不提供稳定目录编号")
            before = tuple(c.execute(
                "SELECT id,preview_identity FROM files WHERE path=?", (str(media),)
            ).fetchone())
            c.execute("UPDATE files SET favorite=1,tags='已审' WHERE path=?", (str(media),))
        relocated = destination / "交付归档"
        (root / "sub").rename(relocated)
        (unrelated / "尚未索引.txt").touch()
        real_walk = server.scan_directory_entries

        def scoped_walk(path):
            path = Path(path)
            self.assertTrue(path in (root, destination) or path.is_relative_to(relocated), path)
            return real_walk(path)

        reports = []
        with patch("server.scan_directory_entries", side_effect=scoped_walk):
            server.scan(
                root, folder="sub/正在浏览", reconcile=True, recursive=False,
                tracked=[str(media)], progress=lambda **update: reports.append(update),
            )
        moved = relocated / "正在浏览" / media.name
        self.assertEqual(reports[-1]["renamed"], {str(media): str(moved)})
        self.assertEqual(reports[-1]["renamed_folders"], {"sub": "归档/交付归档"})
        with server.db() as c:
            self.assertEqual(tuple(c.execute(
                "SELECT id,preview_identity,favorite,tags,missing FROM files WHERE path=?", (str(moved),)
            ).fetchone()), (*before, 1, "已审", 0))
            self.assertIsNone(c.execute("SELECT 1 FROM files WHERE path=?", (str(media),)).fetchone())
            self.assertIsNone(c.execute("SELECT 1 FROM files WHERE name='尚未索引.txt'").fetchone())
            self.assertEqual(c.execute("SELECT missing FROM files WHERE name='继续保留.txt'").fetchone()[0], 0)

    def test_notify_refresh_reads_only_changed_files_and_moved_subtrees(self):
        server.scan(self.root)
        root = self.root.resolve()
        featured = root / "ignore.txt"
        with server.db() as c:
            c.execute("UPDATE files SET tags='项目',favorite=1 WHERE path=?", (str(featured),))
        featured.write_text("updated file", encoding="utf-8")
        (root / "new.txt").touch()
        (root / "unreported.txt").touch()
        with patch("server.scan_directory_entries", side_effect=AssertionError("单文件变化不应遍历目录")):
            self.assertTrue(server.refresh_catalog_entries(root, [
                {"path": "ignore.txt", "tree": False},
                {"path": "new.txt", "tree": True},
                {"path": ".material-center/tags-v1/ignored.json", "tree": True},
            ])["changed"])
        self.assertFalse(server.refresh_catalog_entries(root, [{"path": "ignore.txt"}])["changed"])
        renamed = root / "移动 %_目录"
        (root / "sub").rename(renamed)
        real_walk = server.scan_directory_entries

        def walk_only_moved_branch(path):
            self.assertTrue(Path(path).is_relative_to(renamed))
            return real_walk(path)

        with patch("server.scan_directory_entries", side_effect=walk_only_moved_branch):
            self.assertTrue(server.refresh_catalog_entries(root, [
                {"path": "sub", "tree": True},
                {"path": renamed.name, "tree": True},
                {"path": renamed.name + "/still.jpg", "tree": True},
            ])["changed"])
        with server.db() as c:
            indexed = {row["path"]: row for row in c.execute("SELECT * FROM files WHERE missing=0")}
            self.assertIn(str(renamed / "still.jpg"), indexed)
            self.assertNotIn(str(root / "sub" / "still.jpg"), indexed)
            self.assertIn(str(root / "new.txt"), indexed)
            self.assertNotIn(str(root / "unreported.txt"), indexed)
            self.assertEqual(indexed[str(featured)]["size"], len("updated file"))
            self.assertEqual((indexed[str(featured)]["tags"], indexed[str(featured)]["favorite"]), ("项目", 1))

    def test_notify_refresh_keeps_index_on_partial_directory_failure(self):
        server.scan(self.root)
        root = self.root.resolve()
        (root / "ignore.txt").unlink()
        real_walk = server.scan_directory_entries

        def failed_branch(path):
            if Path(path) == root / "sub":
                raise PermissionError("模拟目录短时不可读")
            return real_walk(path)

        with patch("server.scan_directory_entries", side_effect=failed_branch):
            with self.assertRaisesRegex(ValueError, "无法读取"):
                server.refresh_catalog_entries(root, [{"path": "ignore.txt"}, {"path": "sub", "tree": True}])
        with server.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM files WHERE missing=0").fetchone()[0], 3)
        with self.assertRaisesRegex(ValueError, "路径无效"):
            server.refresh_catalog_entries(root, [{"path": "../外部文件"}])

    def test_notify_rename_links_only_verified_files_and_directory_contents(self):
        root = self.root.resolve()
        (root / "空文件夹").mkdir()
        server.scan(root)
        watched = (root / "ignore.txt", root / "sub" / "still.jpg")
        with server.db() as c:
            before = {}
            for path in watched:
                c.execute("UPDATE files SET favorite=1,tags='跟随' WHERE path=?", (str(path),))
                before[str(path)] = c.execute("SELECT id FROM files WHERE path=?", (str(path),)).fetchone()[0]
        intermediate = root / "中间.txt"
        final = root / "最终.txt"
        watched[0].rename(intermediate)
        intermediate.rename(final)
        watched[1].parent.rename(root / "子目录")
        (root / "空文件夹").rename(root / "已改名的空文件夹")
        new_still = root / "子目录" / "still.jpg"
        result = server.refresh_catalog_entries(
            root,
            [{"path": item, "tree": True} for item in
             ("ignore.txt", intermediate.name, final.name, "sub", "子目录", "空文件夹", "已改名的空文件夹")],
            [{"old": "ignore.txt", "new": intermediate.name}, {"old": intermediate.name, "new": final.name},
             {"old": "sub", "new": "子目录"}, {"old": "空文件夹", "new": "已改名的空文件夹"}],
            [str(path) for path in watched],
        )
        self.assertTrue(result["changed"])
        self.assertEqual(result["renamed"], {str(watched[0]): str(final), str(watched[1]): str(new_still)})
        self.assertEqual(result["renamed_folders"], {"sub": "子目录", "空文件夹": "已改名的空文件夹"})
        with server.db() as c:
            for old, new in result["renamed"].items():
                row = c.execute("SELECT id,favorite,tags FROM files WHERE path=? AND missing=0", (new,)).fetchone()
                self.assertEqual(tuple(row), (before[old], 1, "跟随"))

        recreated = final.with_name("另一个文件.txt")
        final.rename(recreated)
        final.write_text("old path now exists again", encoding="utf-8")
        result = server.refresh_catalog_entries(
            root, [{"path": final.name}, {"path": recreated.name}],
            [{"old": final.name, "new": recreated.name}], [str(final)],
        )
        self.assertEqual(result["renamed"], {})
        with server.db() as c:
            self.assertEqual(c.execute("SELECT favorite FROM files WHERE path=?", (str(recreated),)).fetchone()[0], 0)

        occupied = root / "sample.mp4"
        with server.db() as c:
            original_target_id = c.execute("SELECT id FROM files WHERE path=?", (str(occupied),)).fetchone()[0]
            c.execute("UPDATE files SET favorite=1 WHERE path=?", (str(recreated),))
        recreated.replace(occupied)
        result = server.refresh_catalog_entries(
            root, [{"path": recreated.name}, {"path": occupied.name}],
            [{"old": recreated.name, "new": occupied.name}], [str(recreated)],
        )
        self.assertEqual(result["renamed"], {})
        with server.db() as c:
            row = c.execute("SELECT id,favorite FROM files WHERE path=?", (str(occupied),)).fetchone()
            self.assertEqual(tuple(row), (original_target_id, 0))

    def test_paged_catalog_async_scan_and_pending_preview(self):
        import time
        from concurrent.futures import Future

        headers = {"X-Library-Token": server.TOKEN}
        status, _, body = self.request(
            "POST", "/api/scan-start", {"path": str(self.root)}, headers
        )
        self.assertEqual(status, 200)
        job = json.loads(body)
        deadline = time.monotonic() + 5
        while job["running"] and time.monotonic() < deadline:
            time.sleep(0.02)
            job = json.loads(self.request("GET", "/api/scan-status?id=" + job["id"])[2])
        self.assertEqual(job["phase"], "done")
        catalog = json.loads(self.request("GET", "/api/catalog")[2])
        self.assertEqual(catalog["total"], 3)
        self.assertNotIn("files", catalog)
        page = json.loads(self.request("GET", "/api/items?recursive=1&limit=1")[2])
        self.assertEqual(len(page["files"]), 1)
        self.assertEqual(page["total"], 3)
        identifier = next(
            row["id"]
            for row in json.loads(self.request("GET", "/api/library")[2])["files"]
            if row["ext"] == "mp4"
        )
        with patch.object(server.PREVIEWS, "submit", return_value=Future()):
            status, _, body = self.request(
                "GET", f"/preview-image/{identifier}?client=test"
            )
        self.assertEqual(status, 429)
        self.assertTrue(json.loads(body)["pending"])
        self.assertEqual(self.request("GET", "/api/catalog")[0], 200)
        self.assertEqual(self.request("GET", "/catalog.js")[0], 200)
        status, _, body = self.request("POST", "/api/sync-tags", {}, headers)
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["changed"])

    def test_visible_poster_waits_for_first_decode(self):
        from concurrent.futures import Future

        server.scan(self.root)
        with server.db() as c:
            fid = c.execute("SELECT id FROM files WHERE ext='mp4'").fetchone()[0]
        poster = server.DATA / "first-poster.jpg"
        poster.write_bytes(b"poster result")
        future = Future()

        def complete():
            future.set_result(poster)

        timer = threading.Timer(0.2, complete)
        try:
            with patch.object(server.PREVIEWS, "submit", return_value=future):
                timer.start()
                status, _, data = self.request(
                    "GET", f"/preview-image/{fid}?client=test&wait=1"
                )
        finally:
            timer.cancel()
            timer.join()
        self.assertEqual((status, data), (200, b"poster result"))

    def test_wait_tags_returns_on_change_with_no_database_write(self):
        import time
        from concurrent.futures import ThreadPoolExecutor

        headers = {"X-Library-Token": server.TOKEN}
        entered = threading.Event()
        wait = self.notifications.wait

        def waiting(after):
            entered.set()
            return wait(after)

        with (
            patch.object(self.notifications, "wait", side_effect=waiting),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            after = self.notifications.cursor()
            pending = pool.submit(
                self.request, "POST", "/api/wait-tags", {"after": after}, headers
            )
            self.assertTrue(entered.wait(1))
            self.assertFalse(pending.done())
            started = time.monotonic()
            self.notifications.notify()
            status, _, body = pending.result(timeout=1)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"waited": True})
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(
            self.request("POST", "/api/wait-tags", {"after": after})[0], 403
        )

    def test_first_library_wakes_waiting_tag_sync_after_the_index_commits(self):
        from concurrent.futures import ThreadPoolExecutor

        headers = {"X-Library-Token": server.TOKEN}
        status, _, payload = self.request("POST", "/api/sync-tags", {"tags_only": True}, headers)
        self.assertEqual(status, 200)
        before = json.loads(payload)
        self.assertFalse(before["watching"])
        entered = threading.Event()
        wait = self.notifications.wait

        def waiting(after):
            entered.set()
            return wait(after, timeout=5)

        with (
            patch.object(self.notifications, "wait", side_effect=waiting),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            pending = pool.submit(self.request, "POST", "/api/wait-tags", {"after": before["cursor"]}, headers)
            self.assertTrue(entered.wait(1))
            self.assertFalse(pending.done())
            server.scan(self.root)
            self.assertEqual(pending.result(timeout=1)[0], 200)
        after = self.notifications.cursor()
        self.assertGreater(after, before["cursor"])
        status, _, payload = self.request("GET", "/api/catalog")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["roots"][0]["path"], str(self.root.resolve()))
        server.scan(self.root)
        self.assertEqual(self.notifications.cursor(), after)

    def test_recycle_snapshot_cannot_reinsert_a_restored_item(self):
        server.scan(self.root)
        with server.db() as c:
            features = server.LibraryFeatures(c)
            fid = c.execute("SELECT id FROM files WHERE ext='jpg'").fetchone()[0]
            features.recycle([fid])
            item, = features.trash_entries()[0]
        first_read = threading.Event()
        release = threading.Event()
        snapshot = server.LibraryFeatures.sync_trash_snapshot

        def delayed_read(features, *, roots=None):
            result = snapshot(features, roots=roots)
            if not first_read.is_set():
                first_read.set()
                if not release.wait(5):
                    raise AssertionError("测试尚未释放回收站旧快照")
            return result

        with patch.object(server.LibraryFeatures, "sync_trash_snapshot", delayed_read):
            try:
                status, _, data = self.request("GET", "/api/trash")
                self.assertEqual(status, 200)
                self.assertTrue(first_read.is_set())
                self.assertEqual(json.loads(data)["pending_roots"], [item["root"]])
                with self.http.sync_jobs.lock:
                    held = next(iter(self.http.sync_jobs.active.values())).future
                status, _, data = self.request(
                    "POST", "/api/restore", {"items": [{"root": item["root"], "id": item["id"]}]},
                    {"X-Library-Token": server.TOKEN},
                )
                self.assertEqual(status, 200)
                self.assertTrue(json.loads(data)["processed"])
            finally:
                release.set()
            held.result(timeout=3)
        catalog = json.loads(self.request("GET", "/api/catalog")[2])
        self.assertEqual(catalog["trash_count"], 0)
        status, _, data = self.request("GET", "/api/trash")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["items"], [])
        self.assertTrue((self.root / "sub" / "still.jpg").is_file())

    def test_slow_recycle_folder_does_not_delay_another_librarys_list_or_restore(self):
        import time

        fast = Path(self.tmp.name) / "healthy"
        fast.mkdir()
        original = fast / "recover.jpg"
        original.write_bytes(b"healthy library original")
        for directory in (self.root, fast):
            server.scan(directory)
        with server.db() as c:
            features = server.LibraryFeatures(c)
            slow_id, fast_id = [root["id"] for root in features.roots()]
            ids = c.execute(
                "SELECT id FROM files WHERE name IN ('still.jpg', 'recover.jpg')"
            ).fetchall()
            self.assertEqual(len(features.recycle([row[0] for row in ids])["processed"]), 2)
        snapshot = server.LibraryFeatures.sync_trash_snapshot
        release = threading.Event()
        slow_calls = []

        def delay(features, *, roots=None):
            if roots and roots[0]["id"] == slow_id:
                slow_calls.append(roots[0]["id"])
                if not release.wait(6):
                    raise AssertionError("测试尚未释放模拟 NAS")
            return snapshot(features, roots=roots)

        def listing():
            status, _, data = self.request("GET", "/api/trash")
            self.assertEqual(status, 200, data)
            return json.loads(data)

        with patch.object(server.LibraryFeatures, "sync_trash_snapshot", delay):
            try:
                start = time.monotonic()
                initial = listing()
                self.assertLess(time.monotonic() - start, 1.5)
                self.assertEqual(initial["pending_roots"], [slow_id])
                item, = initial["items"]
                self.assertEqual(item["root"], fast_id)
                url = f"/trash-preview/{fast_id}/{item['id']}/media"
                self.assertEqual(self.request("GET", url)[2], b"healthy library original")
                self.assertFalse(original.exists())

                status, _, data = self.request(
                    "POST", "/api/restore", {"items": [{"root": fast_id, "id": item["id"]}]},
                    {"X-Library-Token": server.TOKEN},
                )
                self.assertEqual(status, 200, data)
                self.assertTrue(json.loads(data)["processed"])
                cleared = listing()
                self.assertEqual(cleared["items"], [])
                self.assertEqual(cleared["pending_roots"], [slow_id])
                self.assertEqual(slow_calls, [slow_id])
                self.assertEqual(original.read_bytes(), b"healthy library original")
                self.assertEqual(self.request("GET", url)[0], 404)
                with self.http.sync_jobs.lock:
                    held = next(job.future for key, job in self.http.sync_jobs.active.items()
                                if key[0] == "trash" and key[1][0] == slow_id)
            finally:
                release.set()
            held.result(timeout=3)
            final = listing()
        self.assertFalse(final["pending_roots"])
        self.assertEqual([item["root"] for item in final["items"]], [slow_id])
        self.assertGreater(final["trash_revision"], initial["trash_revision"])
        self.assertEqual(json.loads(self.request("GET", "/api/catalog")[2])["trash_count"], 1)

    def test_slow_nas_and_trash_do_not_block_other_tag_refreshes(self):
        import time
        import uuid

        server.scan(self.root)
        fast = Path(self.tmp.name) / "available"
        fast.mkdir()
        (fast / "ready.jpg").touch()
        server.scan(fast)
        with server.db() as c:
            features = server.LibraryFeatures(c)
            slow_id, fast_id = [root["id"] for root in features.roots()]
            features.enable(slow_id)
            features.enable(fast_id)
            file_id = c.execute("SELECT id FROM files WHERE root=?", (fast_id,)).fetchone()[0]
        held = threading.Event()
        trash_started = threading.Event()
        slow_calls = []
        force_completed = threading.Event()
        synchronize = server.LibraryFeatures.synchronize
        trash_snapshot = server.LibraryFeatures.sync_trash_snapshot

        def wait_for_release():
            if not held.wait(8):
                raise AssertionError("测试尚未释放模拟 NAS")

        def slow_tags(features, root, force=False):
            if root["id"] == slow_id:
                slow_calls.append(force)
                wait_for_release()
            result = synchronize(features, root, force=force)
            if root["id"] == slow_id and force:
                force_completed.set()
            return result

        def slow_trash(features, *, roots=None):
            if roots and roots[0]["id"] == slow_id:
                trash_started.set()
                wait_for_release()
            return trash_snapshot(features, roots=roots)

        def publish(tag, rid=fast_id, path="ready.jpg"):
            with server.db() as c:
                features = server.LibraryFeatures(c)
                features.publish(features.root(rid), {
                    path: {"adds": {uuid.uuid4().hex: tag}, "removes": []}
                })

        headers = {"X-Library-Token": server.TOKEN}

        def sync(force=False, *, tags_only=True):
            status, _, data = self.request(
                "POST", "/api/sync-tags",
                {"tags_only": tags_only, "watch_id": file_id, "force": force},
                headers,
            )
            self.assertEqual(status, 200, data)
            return json.loads(data)

        with (
            patch.object(server.LibraryFeatures, "synchronize", slow_tags),
            patch.object(server.LibraryFeatures, "sync_trash_snapshot", slow_trash),
        ):
            try:
                publish("实时更新")
                started = time.monotonic()
                initial = sync(tags_only=False)
                self.assertLess(time.monotonic() - started, 1.5)
                self.assertTrue(trash_started.is_set())
                self.assertIn(slow_id, initial["pending_tags"])
                self.assertEqual(initial["watched"]["tags"], "实时更新")
                self.assertTrue(initial["changed"])
                self.assertEqual(self.request("GET", "/api/items?recursive=1")[0], 200)
                publish("下一条")
                next_sync = sync()
                self.assertEqual(
                    set(library_features.labels(next_sync["watched"]["tags"])),
                    {"实时更新", "下一条"},
                )
                self.assertIn(slow_id, sync(force=True)["pending_tags"])
                self.assertEqual(slow_calls, [False])
                publish("恢复后读到", slow_id, "sub/still.jpg")
            finally:
                held.set()
            self.assertTrue(force_completed.wait(3))
            with self.http.sync_jobs.lock:
                tasks = [job.future for job in self.http.sync_jobs.active.values()]
            for task in tasks:
                task.result(timeout=3)
            with server.db() as c:
                self.assertEqual(
                    c.execute("SELECT tags FROM files WHERE root=? AND name='still.jpg'", (slow_id,)).fetchone()[0],
                    "恢复后读到",
                )

    def test_pending_sync_cannot_write_into_a_reused_root_id(self):
        server.scan(self.root)
        with server.db() as c:
            old_id = server.LibraryFeatures(c).roots()[0]["id"]
        release = threading.Event()
        reached = threading.Event()
        ensure_shared = server.LibraryFeatures.ensure_shared

        def slow_mount(features, root):
            if root["path"] == old_path:
                reached.set()
                if not release.wait(5):
                    raise AssertionError("测试尚未释放模拟 NAS")
                raise OSError("已移除的共享目录无响应")
            return ensure_shared(features, root)

        with server.db() as c:
            old = server.LibraryFeatures(c).root(old_id)
        old_path = old["path"]
        headers = {"X-Library-Token": server.TOKEN}
        with patch.object(server.LibraryFeatures, "ensure_shared", slow_mount):
            try:
                status, _, data = self.request("POST", "/api/sync-tags", {"tags_only": True}, headers)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(data)["pending_tags"], [old_id])
                self.assertTrue(reached.is_set())
                self.assertEqual(self.request("POST", "/api/remove", {"id": old_id}, headers)[0], 200)
                replacement = Path(self.tmp.name) / "replacement"
                replacement.mkdir()
                (replacement / "new.jpg").touch()
                server.scan(replacement)
                with server.db() as c:
                    features = server.LibraryFeatures(c)
                    new = features.roots()[0]
                    self.assertEqual(new["id"], old_id)
                    features.enable(new["id"])
                with self.http.sync_jobs.lock:
                    running = self.http.sync_jobs.active[("tags", tuple(old))].future
            finally:
                release.set()
            self.assertFalse(running.result(timeout=3))
        with server.db() as c:
            self.assertEqual(c.execute("SELECT error FROM shared_roots").fetchone()[0], "")

    def test_mac_tag_notifications_and_timeout_catch_up_on_the_same_machine(self):
        from contextlib import closing
        import queue
        import sqlite3
        import time

        import tag_notifications

        server.scan(self.root)
        with server.db() as c:
            root_id, file_id = c.execute(
                "SELECT root,id FROM files WHERE ext='jpg'"
            ).fetchone()
            server.LibraryFeatures(c).enable(root_id)
        peer = Path(self.tmp.name) / "peer"
        with patch.object(server, "DATA", peer):
            server.initialize()
            server.scan(self.root)
        watchers = queue.Queue()

        def watch(folder, stop, notify):
            signals = queue.Queue()
            notify()
            watchers.put(signals)
            while not stop.is_set():
                try:
                    signals.get(timeout=0.05)
                except queue.Empty:
                    continue
                if not stop.is_set():
                    notify()

        def publish(tag):
            with closing(sqlite3.connect(peer / "library.sqlite3")) as c:
                c.row_factory = sqlite3.Row
                server.configure_catalog(c)
                with c:
                    identifier = c.execute("SELECT id FROM files WHERE ext='jpg'").fetchone()[0]
                    server.LibraryFeatures(c).set_tags([(identifier, [tag], None)], append=True)

        def call(endpoint, body):
            status, _, data = self.request(
                "POST", "/api/" + endpoint, body, {"X-Library-Token": server.TOKEN}
            )
            self.assertEqual(status, 200, data)
            return json.loads(data)

        def sync():
            return call("sync-tags", {"tags_only": True, "watch_id": file_id})

        with (
            patch.object(tag_notifications, "sys", SimpleNamespace(platform="darwin")),
            patch.object(tag_notifications, "watch_macos", watch),
        ):
            self.assertTrue(sync()["watching"])
            signals = watchers.get(timeout=2)
            baseline = sync()
            publish("正常通知")
            started = time.monotonic()
            signals.put(None)
            self.assertTrue(call("wait-tags", {"after": baseline["cursor"]})["waited"])
            self.assertLess(time.monotonic() - started, 1.5)
            baseline = sync()
            self.assertEqual(baseline["watched"]["tags"], "正常通知")

            cursor = self.notifications.cursor()
            publish("漏报标签")
            wait = self.notifications.wait
            with patch.object(self.notifications, "wait", side_effect=lambda after: wait(after, 0.08)):
                self.assertTrue(call("wait-tags", {"after": cursor})["waited"])
            self.assertEqual(self.notifications.cursor(), cursor)
            baseline = sync()
            self.assertIn("漏报标签", baseline["watched"]["tags"])

            disconnected = self.root.with_name("offline")
            self.root.rename(disconnected)
            try:
                offline = sync()
                self.assertTrue(offline["errors"])
                self.assertFalse(offline["watching"])
                self.assertEqual(offline["watched"], baseline["watched"])
            finally:
                disconnected.rename(self.root)
            self.assertTrue(sync()["watching"])
            signals = watchers.get(timeout=2)
            baseline = sync()
            publish("重连后")
            started = time.monotonic()
            signals.put(None)
            self.assertTrue(call("wait-tags", {"after": baseline["cursor"]})["waited"])
            self.assertLess(time.monotonic() - started, 1.5)
            recovered = sync()
            self.assertFalse(recovered["errors"])
            self.assertEqual(
                set(library_features.labels(recovered["watched"]["tags"])),
                {"正常通知", "漏报标签", "重连后"},
            )
            self.notifications.close()

    def test_network_root_auto_shares_and_light_poll_skips_trash(self):
        server.scan(self.root)
        headers = {"X-Library-Token": server.TOKEN}
        with server.db() as c:
            fid = c.execute("SELECT id FROM files WHERE ext='jpg'").fetchone()[0]
        config = self.root / ".material-center" / "tags-v1" / "config.json"
        with (
            patch.object(library_features, "is_network_root", return_value=True),
            patch.object(
                server.LibraryFeatures,
                "refresh_trash",
                side_effect=AssertionError("标签检查不应遍历回收站"),
            ),
            patch.object(
                server.LibraryFeatures,
                "trash_entries",
                side_effect=AssertionError("标签检查不应枚举回收站"),
            ),
        ):
            status, _, body = self.request(
                "POST", "/api/sync-tags", {"tags_only": True, "watch_id": fid}, headers
            )
        self.assertEqual(status, 200)
        result = json.loads(body)
        self.assertTrue(config.is_file())
        self.assertEqual(result["shared_roots"][0]["enabled"], 1)
        self.assertEqual(result["watched"], {"id": fid, "tags": ""})
        self.assertNotIn("trash_count", result)
        self.assertIn("revision", result)

    def test_network_tag_write_shares_before_first_poll(self):
        server.scan(self.root)
        with server.db() as c:
            fid = c.execute("SELECT id FROM files WHERE ext='jpg'").fetchone()[0]
        with patch.object(library_features, "is_network_root", return_value=True):
            status, _, body = self.request(
                "POST",
                "/api/update",
                {"id": fid, "tags": "待审", "base_tags": ""},
                {"X-Library-Token": server.TOKEN},
            )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["tags"], "待审")
        events = self.root / ".material-center" / "tags-v1" / "events"
        self.assertTrue(list(events.glob("*.json")))

    def test_local_root_does_not_enable_sharing(self):
        server.scan(self.root)
        with patch.object(library_features, "is_network_root", return_value=False):
            status, _, body = self.request(
                "POST",
                "/api/sync-tags",
                {"tags_only": True},
                {"X-Library-Token": server.TOKEN},
            )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["shared_roots"], [])
        self.assertFalse((self.root / ".material-center").exists())

    def test_windows_open_and_reveal(self):
        server.scan(self.root)
        with server.db() as c:
            fid = c.execute("SELECT id FROM files WHERE ext='mp4'").fetchone()[0]
        headers = {"X-Library-Token": server.TOKEN}
        with (
            patch.object(server.sys, "platform", "win32"),
            patch.object(server.os, "startfile", create=True) as startfile,
            patch("server.subprocess.Popen") as popen,
        ):
            self.assertEqual(
                self.request("POST", "/api/open", {"id": fid}, headers)[0], 200
            )
            startfile.assert_called_once_with(str((self.root / "sample.mp4").resolve()))
            self.assertEqual(
                self.request("POST", "/api/reveal", {"id": fid}, headers)[0], 200
            )
            popen.assert_called_once_with(
                ["explorer.exe", "/select," + str((self.root / "sample.mp4").resolve())]
            )

    def test_add_and_batch_tags(self):
        headers = {"X-Library-Token": server.TOKEN}
        status, _, body = self.request(
            "POST", "/api/scan", {"path": str(self.root)}, headers
        )
        self.assertEqual((status, json.loads(body)["count"]), (200, 3))
        with server.db() as c:
            ids = [r[0] for r in c.execute("SELECT id FROM files")]
        for _ in range(2):
            self.assertEqual(
                self.request(
                    "POST", "/api/tags", {"ids": ids, "tags": ["航拍", "风景"]}, headers
                )[0],
                200,
            )
        server.scan(self.root)
        with server.db() as c:
            self.assertEqual(
                [r[0] for r in c.execute("SELECT tags FROM files")], ["航拍, 风景"] * 3
            )
        for _ in range(2):
            self.assertEqual(
                self.request(
                    "POST",
                    "/api/tags",
                    {"ids": ids[:2], "tags": ["航拍", "无匹配"], "mode": "remove"},
                    headers,
                )[0],
                200,
            )
        with server.db() as c:
            self.assertEqual(
                dict(c.execute("SELECT id, tags FROM files")),
                {fid: "风景" if fid in ids[:2] else "航拍, 风景" for fid in ids},
            )
        self.assertEqual(
            self.request("POST", "/api/scan", {"path": "/nonexistent-folder"}, headers)[
                0
            ],
            400,
        )

    def test_browser_folder_picker_returns_windows_path_and_cancel(self):
        headers = {"X-Library-Token": server.TOKEN}
        for path in (r"\\NAS\共享素材\联调 样片", ""):
            with (
                self.subTest(path=path),
                patch("sys.platform", "win32"),
                patch("folder_picker.choose_windows_folder", return_value=path),
            ):
                status, _, body = self.request("POST", "/api/choose", {}, headers)
                self.assertEqual(status, 200, body)
                self.assertEqual(json.loads(body), {"path": path})

    def test_browser_folder_picker_reports_macos_error(self):
        with (
            patch("sys.platform", "darwin"),
            patch(
                "subprocess.run",
                return_value=SimpleNamespace(
                    returncode=1, stderr="picker failed", stdout=""
                ),
            ),
        ):
            status, _, body = self.request(
                "POST", "/api/choose", {}, {"X-Library-Token": server.TOKEN}
            )
        self.assertEqual(status, 400)
        self.assertIn("picker failed", json.loads(body)["error"])

    def test_extended_formats_and_empty_directories(self):
        (self.root / "empty" / "nested").mkdir(parents=True)
        for name in [
            "photo.CR3",
            "drawing.PSD",
            "clip.MXF",
            "font.OTF",
            "project.blend",
            "notes.pdf",
            "pack.7z",
            "unknown.xyz",
            "LICENSE",
        ]:
            (self.root / name).write_bytes(b"test")
        server.scan(self.root)
        with server.db() as c:
            kinds = {
                r["name"]: r["kind"] for r in c.execute("SELECT name,kind FROM files")
            }
            directories = {r[0] for r in c.execute("SELECT folder FROM directories")}
        self.assertEqual(
            [
                kinds[n]
                for n in [
                    "photo.CR3",
                    "drawing.PSD",
                    "clip.MXF",
                    "font.OTF",
                    "project.blend",
                    "notes.pdf",
                    "pack.7z",
                    "unknown.xyz",
                    "LICENSE",
                ]
            ],
            [
                "image",
                "image",
                "video",
                "font",
                "project",
                "document",
                "archive",
                "other",
                "other",
            ],
        )
        self.assertTrue({"empty", "empty/nested"} <= directories)


if __name__ == "__main__":
    unittest.main()

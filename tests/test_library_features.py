from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import errno
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server
from library_features import LibraryFeatures, labels
from catalog_index import CatalogReader


class FeaturesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        self.original_data = server.DATA
        self.nas = self.folder / "共享素材"
        self.nas.mkdir()
        (self.nas / "manifest.json").write_bytes(b"original media bytes")
        self.ids = {}
        for device in ["a", "b"]:
            server.DATA = self.folder / device
            server.initialize()
            server.scan(self.nas)
            with server.db() as c:
                row = c.execute("SELECT * FROM files").fetchone()
                self.ids[device] = (row["root"], row["id"])
        server.DATA = self.original_data

    def tearDown(self):
        server.DATA = self.original_data
        self.tmp.cleanup()

    @contextmanager
    def device(self, name):
        server.DATA = self.folder / name
        with server.db() as c:
            yield LibraryFeatures(c), c

    def test_shared_tags_merge_and_remove_without_clobbering_other_device(self):
        ar, af = self.ids["a"]
        br, bf = self.ids["b"]
        with self.device("a") as (a, c):
            c.execute("UPDATE files SET tags=? WHERE id=?", ("甲", af))
            a.enable(ar)
        with self.device("b") as (b, c):
            c.execute("UPDATE files SET tags=? WHERE id=?", ("乙", bf))
            b.synchronize(b.root(br))
            self.assertEqual(
                set(c.execute("SELECT tags FROM files").fetchone()[0].split(", ")),
                {"甲", "乙"},
            )
        with self.device("a") as (a, c):
            a.synchronize(a.root(ar))
            a.set_tags([(af, ["甲", "乙", "A"], "甲, 乙")])
        with self.device("b") as (b, c):
            b.set_tags([(bf, ["甲", "乙", "B"], "甲, 乙")])
        with self.device("a") as (a, c):
            a.synchronize(a.root(ar))
            tags = c.execute("SELECT tags FROM files").fetchone()[0]
            self.assertEqual(set(tags.split(", ")), {"甲", "乙", "A", "B"})
            a.set_tags([(af, ["乙", "A", "B"], tags)])
        with self.device("b") as (b, c):
            b.synchronize(b.root(br))
            self.assertNotIn("甲", c.execute("SELECT tags FROM files").fetchone()[0])
            b.set_tags([(bf, ["同事新标签"], None)], append=True)
        with self.device("a") as (a, _):
            a.set_tags([(af, ["乙", "B"], None)], remove=True)
        with self.device("b") as (b, c):
            b.synchronize(b.root(br))
            self.assertEqual(
                set(labels(c.execute("SELECT tags FROM files").fetchone()[0])),
                {"A", "同事新标签"},
            )
        for event in (self.nas / ".material-center/tags-v1/events").glob("*.json"):
            self.assertNotIn(str(self.nas), event.read_text())

    def test_batch_rating_sync_rename_and_offline_filter(self):
        ar, af = self.ids["a"]
        br, bf = self.ids["b"]
        old = self.nas.resolve() / "manifest.json"
        other = old.with_name("另一素材.txt")
        other.write_bytes(b"second original")
        for device in ("a", "b"):
            server.DATA = self.folder / device
            server.scan(self.nas)
        with self.device("a") as (a, c):
            second = c.execute("SELECT id FROM files WHERE path=?", (str(other),)).fetchone()[0]
            a.enable(ar)
            a.set_tags([(af, ["审核"], None)])
            self.assertEqual(a.set_rating([af, second], 5), {"ratings": {af: 5, second: 5}, "errors": []})
        with self.device("b") as (b, c):
            self.assertTrue(b.synchronize(b.root(br)))
            self.assertEqual([row[0] for row in c.execute("SELECT rating FROM files ORDER BY id")], [5, 5])
            second = c.execute("SELECT id FROM files WHERE path=?", (str(other),)).fetchone()[0]
            self.assertEqual(b.set_rating([bf], 3)["ratings"], {bf: 3})
            self.assertEqual(b.set_rating([second], 0)["ratings"], {second: 0})
        with self.device("a") as (a, c):
            a.rename_asset(af, str(old), "新名称")
            self.assertEqual(tuple(c.execute("SELECT rating,tags,favorite FROM files WHERE id=?", (af,)).fetchone()),
                             (3, "审核", 0))
        server.DATA = self.folder / "b"
        server.scan(self.nas)
        with self.device("b") as (b, c):
            b.synchronize(b.root(br))
            active = [(row["name"], row["rating"]) for row in c.execute("SELECT name,rating FROM files WHERE missing=0")]
            self.assertCountEqual(active, [("新名称.json", 3), (other.name, 0)])
        self.nas.rename(self.folder / "离线素材")
        with self.device("b") as (b, c):
            latest = c.execute("SELECT id FROM files WHERE missing=0 AND name='新名称.json'").fetchone()[0]
            failed = b.set_rating([latest], 5)
            self.assertFalse(failed["ratings"])
            self.assertEqual(len(failed["errors"]), 1)
        reader = CatalogReader()
        try:
            for rating, expected in (("3+", ["新名称.json"]), ("5", []), ("0", [other.name])):
                page = reader.items(self.folder / "b", {"root": [str(br)], "rating": [rating]})
                self.assertEqual([row["name"] for row in page["files"]], expected)
        finally:
            reader.connection.close()

    def test_reviewed_rating_preserves_peer_update_before_local_sync(self):
        ar, af = self.ids["a"]
        br, bf = self.ids["b"]
        with self.device("a") as (a, _):
            a.enable(ar)
        with self.device("b") as (b, _):
            b.synchronize(b.root(br))
            b.set_rating([bf], 5)
        with self.device("a") as (a, db):
            self.assertEqual(db.execute("SELECT rating FROM files WHERE id=?", (af,)).fetchone()[0], 0)
            result = a.set_rating([af], 4, expected={af: 0})
            self.assertEqual(result, {"ratings": {}, "errors": [], "conflicts": [af]})
            a.synchronize(a.root(ar))
            self.assertEqual(db.execute("SELECT rating FROM files WHERE id=?", (af,)).fetchone()[0], 5)

    def test_shared_tags_apply_to_file_indexed_after_event_was_seen(self):
        ar, _ = self.ids["a"]
        br, _ = self.ids["b"]
        with self.device("a") as (a, _):
            a.enable(ar)
        new_file = self.nas / "后来入库.jpg"
        new_file.touch()
        server.DATA = self.folder / "a"
        server.scan(self.nas)
        with self.device("a") as (a, c):
            fid = c.execute(
                "SELECT id FROM files WHERE name=?", (new_file.name,)
            ).fetchone()[0]
            a.set_tags([(fid, ["待剪辑"], "")])
        with self.device("b") as (b, c):
            b.synchronize(b.root(br))
            self.assertIsNone(
                c.execute(
                    "SELECT id FROM files WHERE name=?", (new_file.name,)
                ).fetchone()
            )
        server.scan(self.nas)
        with self.device("b") as (b, c):
            self.assertTrue(b.synchronize(b.root(br)))
            self.assertEqual(
                c.execute(
                    "SELECT tags FROM files WHERE name=?", (new_file.name,)
                ).fetchone()[0],
                "待剪辑",
            )
        with self.device("b") as (b, _):
            with patch.object(
                b, "states", side_effect=AssertionError("重复读取标签事件")
            ):
                self.assertFalse(b.synchronize(b.root(br)))

    def test_shared_save_cannot_overwrite_a_peer_event_already_merged_by_background_sync(self):
        ar, af = self.ids["a"]
        br, bf = self.ids["b"]
        with server.db(self.folder / "a") as c:
            features = LibraryFeatures(c)
            features.enable(ar)
            features.set_tags([(af, ["原标签"], "")])
        with server.db(self.folder / "b") as c:
            features = LibraryFeatures(c)
            features.synchronize(features.root(br))

        with server.db(self.folder / "a") as writer:
            features = LibraryFeatures(writer)
            read_current = features.current_tag_states

            def race(root, paths):
                snapshot = read_current(root, paths)
                with server.db(self.folder / "b") as peer:
                    LibraryFeatures(peer).set_tags([(bf, ["同事新增"], None)], append=True)
                with server.db(self.folder / "a") as background:
                    other = LibraryFeatures(background)
                    self.assertTrue(other.synchronize(other.root(ar)))
                return snapshot

            with patch.object(features, "current_tag_states", side_effect=race):
                response = features.set_tags([(af, ["原标签"], "原标签")])
            self.assertEqual(set(labels(response[af])), {"原标签", "同事新增"})
        with server.db(self.folder / "a") as c:
            features = LibraryFeatures(c)
            self.assertFalse(features.synchronize(features.root(ar)))
            saved = c.execute("SELECT tags FROM files WHERE id=?", (af,)).fetchone()[0]
            self.assertEqual(set(labels(saved)), {"原标签", "同事新增"})

    def test_simultaneous_shared_drafts_merge_adds_and_removal_with_one_event_scan(self):
        ar, af = self.ids["a"]
        br, bf = self.ids["b"]
        baseline = "原标签, 待删"
        with server.db(self.folder / "a") as c:
            features = LibraryFeatures(c)
            features.enable(ar)
            features.set_tags([(af, labels(baseline), "")])
        with server.db(self.folder / "b") as c:
            features = LibraryFeatures(c)
            features.synchronize(features.root(br))

        ready = threading.Barrier(2, timeout=6)

        def edit(device, fid, requested):
            with server.db(self.folder / device) as c:
                features = LibraryFeatures(c)
                publish = features.publish

                def publish_together(root, changes, **options):
                    ready.wait()
                    return publish(root, changes, **options)

                with (
                    patch.object(features, "tag_event_entries", wraps=features.tag_event_entries) as scan,
                    patch.object(features, "publish", side_effect=publish_together),
                ):
                    features.set_tags([(fid, requested, baseline)])
                    self.assertEqual(scan.call_count, 1)

        with ThreadPoolExecutor(max_workers=2) as pool:
            remove_and_add = pool.submit(edit, "a", af, ["原标签", "甲新增"])
            keep_and_add = pool.submit(edit, "b", bf, ["原标签", "待删", "乙新增"])
            remove_and_add.result(timeout=10)
            keep_and_add.result(timeout=10)

        for device, rid, fid in [("a", ar, af), ("b", br, bf)]:
            with server.db(self.folder / device) as c:
                features = LibraryFeatures(c)
                features.synchronize(features.root(rid))
                saved = c.execute("SELECT tags FROM files WHERE id=?", (fid,)).fetchone()[0]
                self.assertEqual(set(labels(saved)), {"原标签", "甲新增", "乙新增"})

    def test_shared_sync_retries_if_local_transaction_rolls_back(self):
        ar, af = self.ids["a"]
        br, bf = self.ids["b"]
        with self.device("a") as (a, _):
            a.enable(ar)
        with self.device("b") as (b, _):
            b.synchronize(b.root(br))
        with self.device("a") as (a, _):
            a.set_tags([(af, ["已审阅"], "")])
        with self.device("b") as (b, c):
            self.assertTrue(b.synchronize(b.root(br)))
            c.rollback()
            self.assertEqual(
                c.execute("SELECT tags FROM files WHERE id=?", (bf,)).fetchone()[0],
                "",
            )
            self.assertTrue(b.synchronize(b.root(br)))
            self.assertEqual(
                c.execute("SELECT tags FROM files WHERE id=?", (bf,)).fetchone()[0],
                "已审阅",
            )

    def test_incremental_sync_keeps_removals_when_nas_temporarily_hides_event(self):
        ar, af = self.ids["a"]
        br, bf = self.ids["b"]
        events = self.nas / ".material-center" / "tags-v1" / "events"
        with self.device("a") as (a, _):
            a.enable(ar)
            a.set_tags([(af, ["旧标签"], "")])
        with self.device("b") as (b, _):
            self.assertTrue(b.synchronize(b.root(br)))

        before = set(events.glob("*.json"))
        with self.device("a") as (a, _):
            a.set_tags([(af, [], "旧标签")])
        removed_event, = set(events.glob("*.json")) - before
        with self.device("b") as (b, c):
            read = b.states

            def read_delta(root, entries=None, **options):
                incoming = list(entries)
                self.assertEqual([entry.name for entry in incoming], [removed_event.name])
                return read(root, incoming, **options)

            with patch.object(b, "states", side_effect=read_delta):
                self.assertTrue(b.synchronize(b.root(br)))
            self.assertEqual(c.execute("SELECT tags FROM files WHERE id=?", (bf,)).fetchone()[0], "")

        hidden = events / ".待恢复"
        removed_event.rename(hidden)
        try:
            # 两种同步路径都应保留已移除的标签状态。
            for force in (False, True):
                with self.device("b") as (b, c):
                    with self.assertRaisesRegex(ValueError, "记录暂时不完整"):
                        b.synchronize(b.root(br), force=force)
                    self.assertEqual(c.execute("SELECT tags FROM files WHERE id=?", (bf,)).fetchone()[0], "")
        finally:
            hidden.rename(removed_event)

        with self.device("a") as (a, _):
            a.set_tags([(af, ["重连标签"], "")])
        with self.device("b") as (b, c):
            self.assertTrue(b.synchronize(b.root(br)))
            self.assertEqual(c.execute("SELECT tags FROM files WHERE id=?", (bf,)).fetchone()[0], "重连标签")

    def test_incremental_sync_upgrades_empty_legacy_cache_and_normalizes_paths(self):
        source = self.nas / "Cafe\u0301.jpg"
        source.touch()
        for device in ("a", "b"):
            server.DATA = self.folder / device
            server.scan(self.nas)
        ar, _ = self.ids["a"]
        br, _ = self.ids["b"]
        with self.device("a") as (a, c):
            a.enable(ar)
            af = c.execute("SELECT id FROM files WHERE ext='jpg'").fetchone()[0]
            composed = Path(a.root(ar)["path"]) / "Caf\u00e9.jpg"
            c.execute("UPDATE files SET path=? WHERE id=?", (str(composed), af))
        with self.device("b") as (b, c):
            bf = c.execute("SELECT id FROM files WHERE ext='jpg'").fetchone()[0]
            decomposed = Path(b.root(br)["path"]) / source.name
            c.execute("UPDATE files SET path=? WHERE id=?", (str(decomposed), bf))
            b.synchronize(b.root(br))
            # 旧版索引已有空日志的签名，但还没有本机路径映射。
            c.execute("UPDATE shared_roots SET tag_index_ready=0 WHERE root=?", (br,))
            c.execute("DELETE FROM shared_tag_paths WHERE root=?", (br,))
            self.assertFalse(b.synchronize(b.root(br)))
            self.assertEqual(
                c.execute("SELECT tag_index_ready FROM shared_roots WHERE root=?", (br,)).fetchone()[0],
                1,
            )

        with self.device("a") as (a, _):
            a.set_tags([(af, ["已整理"], "")])
        with self.device("b") as (b, c):
            self.assertTrue(b.synchronize(b.root(br)))
            self.assertEqual(
                c.execute("SELECT tags FROM files WHERE id=?", (bf,)).fetchone()[0],
                "已整理",
            )

    def test_sync_defers_when_another_local_request_applies_a_newer_snapshot(self):
        ar, af = self.ids["a"]
        br, bf = self.ids["b"]
        with self.device("a") as (a, _):
            a.enable(ar)
        with self.device("b") as (b, _):
            b.synchronize(b.root(br))
        with self.device("a") as (a, _):
            a.set_tags([(af, ["甲"], "")])

        with self.device("b") as (b, c):
            scan_entries = b.tag_event_entries

            def list_before_peer_sync(root):
                entries = scan_entries(root)
                with self.device("a") as (a, _):
                    a.set_tags([(af, ["乙"], None)], append=True)
                with self.device("b") as (other, _):
                    self.assertTrue(other.synchronize(other.root(br)))
                return entries

            with patch.object(b, "tag_event_entries", side_effect=list_before_peer_sync):
                self.assertFalse(b.synchronize(b.root(br)))
            tags = c.execute("SELECT tags FROM files WHERE id=?", (bf,)).fetchone()[0]
            self.assertEqual(set(labels(tags)), {"甲", "乙"})

    def test_two_concurrent_writers_merge_their_changes(self):
        ar, _ = self.ids["a"]
        br, _ = self.ids["b"]
        with self.device("a") as (a, _):
            a.enable(ar)
        with self.device("b") as (b, _):
            b.synchronize(b.root(br))

        ready_to_publish = threading.Barrier(2, timeout=8)
        publish = LibraryFeatures.publish

        def publish_together(features, root, changes, **options):
            ready_to_publish.wait()
            return publish(features, root, changes, **options)

        def edit_device(device, tag):
            _, fid = self.ids[device]
            with closing(sqlite3.connect(self.folder / device / "library.sqlite3")) as c:
                c.row_factory = sqlite3.Row
                server.configure_catalog(c)
                with c:
                    LibraryFeatures(c).set_tags([(fid, [tag], "")])

        with (
            patch.object(LibraryFeatures, "publish", publish_together),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            edits = [executor.submit(edit_device, device, tag) for device, tag in (("a", "甲"), ("b", "乙"))]
            for result in edits:
                result.result(timeout=12)

        for device in ("a", "b"):
            rid, fid = self.ids[device]
            with self.device(device) as (features, c):
                self.assertTrue(features.synchronize(features.root(rid)))
                tags = c.execute("SELECT tags FROM files WHERE id=?", (fid,)).fetchone()[0]
                self.assertEqual(set(labels(tags)), {"甲", "乙"})

    def observe_move(self, device, previous, current):
        server.DATA = self.folder / device
        return server.refresh_catalog_entries(
            self.nas,
            [{"path": previous}, {"path": current}],
            [{"old": previous, "new": current}],
            [str(self.nas.resolve() / previous)],
        )

    def test_external_move_preserves_peer_tags_and_the_new_path_labels(self):
        ar, af = self.ids["a"]
        br, bf = self.ids["b"]
        with self.device("a") as (a, _):
            a.enable(ar)
            a.set_tags([(af, ["原标签"], "")])
        with self.device("b") as (b, _):
            b.synchronize(b.root(br))
            b.set_tags([(bf, ["同事新增"], None)], append=True)
            b.publish(b.root(br), {"改名.json": {
                "adds": {"9" * 32: "目标已有"}, "removes": [],
            }})
        source = self.nas.resolve() / "manifest.json"
        target = source.with_name("改名.json")
        source.rename(target)
        result = self.observe_move("a", source.name, target.name)
        self.assertEqual(result["renamed"], {str(source): str(target)})
        with self.device("a") as (a, c):
            self.assertEqual(a.root(ar)["id"], ar)
            self.assertEqual(tuple(c.execute("SELECT id,path,tags FROM files WHERE missing=0").fetchone()),
                             (af, str(target), "原标签"))
            self.assertEqual(c.execute("SELECT COUNT(*) FROM pending_tag_moves").fetchone()[0], 1)

        server.DATA = self.folder / "b"
        server.scan(self.nas)
        with self.device("a") as (a, _):
            self.assertTrue(server.sync_shared_root(self.folder / "a", a.root(ar), False, server.TagNotifications()))
        with self.device("b") as (b, c):
            b.synchronize(b.root(br))
            tags = c.execute("SELECT tags FROM files WHERE missing=0").fetchone()[0]
            self.assertEqual(set(labels(tags)), {"原标签", "同事新增", "目标已有"})
            self.assertEqual(b.live(b.states(b.root(br))[source.name]), [])
        self.assertEqual(target.read_bytes(), b"original media bytes")

    def test_recovery_scan_matches_original_file_and_synchronizes_tags(self):
        ar, af = self.ids["a"]
        br, bf = self.ids["b"]
        base = self.nas.resolve()
        old = base / "manifest.json"
        updated = base / "新项目" / "改名.json"
        with self.device("a") as (a, c):
            if not c.execute("SELECT source_identity FROM files WHERE id=?", (af,)).fetchone()[0]:
                self.skipTest("此测试卷不提供批量读取的文件编号")
            a.enable(ar)
            a.set_tags([(af, ["已审核"], "")])
            c.execute("UPDATE files SET favorite=1 WHERE id=?", (af,))
        with self.device("b") as (b, _):
            b.synchronize(b.root(br))
            b.set_tags([(bf, ["同事备注"], None)], append=True)

        updated.parent.mkdir()
        old.rename(updated)
        for device in ("a", "b"):
            server.DATA = self.folder / device
            reports = []
            self.assertEqual(server.scan(
                base, reconcile=True, recursive=False, tracked=(str(old), str(base / "不存在.json")),
                progress=lambda **status: reports.append(status)
            ), 1)
            self.assertEqual(reports[-1]["renamed"], {str(old): str(updated)})
        with self.device("a") as (a, c):
            self.assertEqual(
                tuple(c.execute("SELECT id,path,favorite FROM files WHERE missing=0").fetchone()),
                (af, str(updated), 1),
            )
            root = a.root(ar)
        server.sync_shared_root(self.folder / "a", root, False, server.TagNotifications())
        with self.device("b") as (b, c):
            b.synchronize(b.root(br))
            current = c.execute("SELECT id,path,tags FROM files WHERE missing=0").fetchone()
            self.assertEqual((current["id"], current["path"]), (bf, str(updated)))
            self.assertEqual(set(labels(current["tags"])), {"已审核", "同事备注"})
            self.assertEqual(b.live(b.states(b.root(br))[old.name]), [])

    def test_recovery_scan_distinguishes_equal_size_and_timestamp_and_ambiguous_links(self):
        ar, af = self.ids["a"]
        base = self.nas.resolve()
        old = base / "manifest.json"
        with self.device("a") as (a, c):
            identity = c.execute("SELECT source_identity FROM files WHERE id=?", (af,)).fetchone()[0]
            if not identity:
                self.skipTest("此测试卷不提供批量读取的文件编号")
            a.enable(ar)
            a.set_tags([(af, ["只属于原文件"], "")])
        copied = base / "另外的原文件.json"
        copied.write_bytes(b"another media item")
        server.DATA = self.folder / "a"
        server.scan(base)
        with self.device("a") as (a, c):
            copied_id = c.execute("SELECT id FROM files WHERE path=?", (str(copied),)).fetchone()[0]
            a.set_tags([(copied_id, ["保留在原位"], "")])
        copy = base / "仅有复制件.json"
        copy.write_bytes(copied.read_bytes())
        recorded = copied.stat()
        os.utime(copy, ns=(recorded.st_atime_ns, recorded.st_mtime_ns))
        copied.unlink()

        stamp = old.stat()
        duplicate = base / "同大小同时间.json"
        duplicate.write_bytes(old.read_bytes())
        os.utime(duplicate, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        moved = base / "移动.json"
        old.rename(moved)
        os.link(moved, base / "硬链接.json")

        server.DATA = self.folder / "a"
        server.scan(base)
        with self.device("a") as (a, c):
            self.assertEqual(c.execute("SELECT COUNT(*) FROM pending_tag_moves").fetchone()[0], 0)
            self.assertEqual(
                {row[0] for row in c.execute("SELECT tags FROM files WHERE missing=0")},
                {""},
            )
            self.assertEqual(a.live(a.states(a.root(ar))[old.name]), ["只属于原文件"])

    def test_late_duplicate_external_move_does_not_restore_removed_tag(self):
        ar, af = self.ids["a"]
        br, bf = self.ids["b"]
        with self.device("a") as (a, _):
            a.enable(ar)
            a.set_tags([(af, ["已审核"], "")])
        old = self.nas.resolve() / "manifest.json"
        new = old.with_name("新版.json")
        old.rename(new)
        self.observe_move("a", old.name, new.name)
        self.observe_move("b", old.name, new.name)

        with self.device("b") as (b, c):
            root = b.root(br)
            rows = c.execute("SELECT *,file AS current_id FROM pending_tag_moves").fetchall()
            delayed = b.watched_tag_changes(root, rows)
            self.assertEqual(list(delayed[new.name]["adds"].values()), ["已审核"])
        with self.device("a") as (a, _):
            root = a.root(ar)
        server.sync_shared_root(self.folder / "a", root, False, server.TagNotifications())
        with self.device("b") as (b, c):
            root = b.root(br)
            b.synchronize(root)
            self.assertEqual(c.execute("SELECT tags FROM files WHERE id=?", (bf,)).fetchone()[0], "已审核")
            b.set_tags([(bf, ["已审核"], None)], remove=True)
            b.publish(root, delayed)
        with self.device("a") as (a, c):
            a.synchronize(a.root(ar))
            self.assertEqual(c.execute("SELECT tags FROM files WHERE id=?", (af,)).fetchone()[0], "")

    def test_pending_external_move_retries_readonly_and_follows_a_second_move(self):
        ar, af = self.ids["a"]
        br, _ = self.ids["b"]
        with self.device("a") as (a, _):
            a.enable(ar)
            a.set_tags([(af, ["原标签"], "")])
        folder = self.nas.resolve()
        (folder / "manifest.json").rename(folder / "中间.json")
        self.observe_move("a", "manifest.json", "中间.json")
        (folder / "中间.json").rename(folder / "最终.json")
        self.observe_move("a", "中间.json", "最终.json")
        with self.device("a") as (a, c):
            self.assertEqual(
                {Path(row[0]).name for row in c.execute("SELECT new_path FROM pending_tag_moves")},
                {"最终.json"},
            )
            root = a.root(ar)
        with patch.object(LibraryFeatures, "publish", side_effect=PermissionError("模拟共享管理目录只读")):
            server.sync_shared_root(self.folder / "a", root, False, server.TagNotifications())
        with self.device("a") as (a, c):
            self.assertEqual(c.execute("SELECT COUNT(*) FROM pending_tag_moves").fetchone()[0], 2)
            self.assertEqual(c.execute("SELECT error FROM shared_roots").fetchone()[0], "")
            self.assertEqual(a.live(a.states(a.root(ar))["manifest.json"]), ["原标签"])
        server.sync_shared_root(self.folder / "a", root, False, server.TagNotifications())
        with self.device("a") as (_, c):
            self.assertEqual(c.execute("SELECT COUNT(*) FROM pending_tag_moves").fetchone()[0], 0)
        server.DATA = self.folder / "b"
        server.scan(self.nas)
        with self.device("b") as (b, c):
            b.synchronize(b.root(br))
            self.assertEqual(tuple(c.execute("SELECT name,tags FROM files WHERE missing=0").fetchone()),
                             ("最终.json", "原标签"))

    def test_external_move_keeps_old_tags_if_destination_was_replaced_before_sync(self):
        ar, af = self.ids["a"]
        with self.device("a") as (a, _):
            a.enable(ar)
            a.set_tags([(af, ["保留标签"], "")])
        old = self.nas.resolve() / "manifest.json"
        new = old.with_name("实际新名字.json")
        old.rename(new)
        self.observe_move("a", old.name, new.name)
        new.write_bytes(b"a physically different file")
        with self.device("a") as (a, _):
            root = a.root(ar)
        server.sync_shared_root(self.folder / "a", root, False, server.TagNotifications())
        with self.device("a") as (a, c):
            states = a.states(root)
            self.assertEqual(a.live(states[old.name]), ["保留标签"])
            self.assertNotIn(new.name, states)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM pending_tag_moves").fetchone()[0], 0)

    def test_rename_keeps_local_identity_and_migrates_shared_tags(self):
        ar, af = self.ids["a"]
        br, _ = self.ids["b"]
        source = self.nas.resolve() / "manifest.json"
        target = source.with_name("新素材.json")
        with self.device("a") as (a, c):
            a.enable(ar)
            a.set_tags([(af, ["项目"], "")])
            c.execute("UPDATE files SET favorite=1 WHERE id=?", (af,))
        with self.device("a") as (a, c):
            self.assertEqual(a.rename_asset(af, str(source), "新素材"), {"path": str(target)})
            item = c.execute(
                "SELECT id, path, name, favorite, tags FROM files WHERE missing=0"
            ).fetchone()
            self.assertEqual(tuple(item), (af, str(target), target.name, 1, "项目"))
            with self.assertRaisesRegex(ValueError, "已移动"):
                a.rename_asset(af, str(source), "旧索引")
        self.assertFalse(source.exists())
        self.assertEqual(target.read_bytes(), b"original media bytes")
        with self.device("b") as (b, _):
            b.synchronize(b.root(br))
        server.scan(self.nas)
        with self.device("b") as (b, c):
            b.synchronize(b.root(br))
            item = c.execute("SELECT name,favorite,tags FROM files WHERE missing=0").fetchone()
            self.assertEqual(tuple(item), (target.name, 0, "项目"))

    def test_renaming_in_app_and_a_delayed_watch_use_the_same_move_tokens(self):
        ar, af = self.ids["a"]
        br, bf = self.ids["b"]
        old = self.nas.resolve() / "manifest.json"
        new = old.with_name("新版.json")
        delayed = None
        with self.device("a") as (a, _):
            a.enable(ar)
            a.set_tags([(af, ["已审核"], "")])
        with self.device("b") as (b, _):
            b.synchronize(b.root(br))

        with self.device("a") as (a, _):
            publish = a.publish

            def delayed_watcher(root, changes):
                nonlocal delayed
                self.observe_move("b", old.name, new.name)
                with server.db(self.folder / "b") as c:
                    peer = LibraryFeatures(c)
                    rows = c.execute("SELECT *,file AS current_id FROM pending_tag_moves").fetchall()
                    delayed = peer.watched_tag_changes(peer.root(br), rows)
                publish(root, changes)

            with patch.object(a, "publish", side_effect=delayed_watcher):
                a.rename_asset(af, str(old), new.stem)
        self.assertEqual(list(delayed[new.name]["adds"].values()), ["已审核"])
        with self.device("b") as (b, _):
            root = b.root(br)
            b.synchronize(root)
            b.set_tags([(bf, ["已审核"], None)], remove=True)
            b.publish(root, delayed)
        with self.device("a") as (a, c):
            a.synchronize(a.root(ar))
            self.assertEqual(c.execute("SELECT tags FROM files WHERE id=?", (af,)).fetchone()[0], "")

    def test_stale_shared_draft_cannot_follow_an_old_path_to_replacement_media(self):
        ar, af = self.ids["a"]
        br, bf = self.ids["b"]
        old = self.nas.resolve() / "manifest.json"
        with self.device("a") as (a, _):
            a.enable(ar)
            a.set_tags([(af, ["原素材"], "")])
        with self.device("b") as (b, _):
            b.synchronize(b.root(br))
        with self.device("a") as (a, _):
            a.rename_asset(af, str(old), "实际改名")

        old.write_bytes(b"the new contents on the old path")
        events = self.nas / ".material-center" / "tags-v1" / "events"
        before = set(events.iterdir())
        with self.device("b") as (b, _):
            with self.assertRaisesRegex(ValueError, "原文件"):
                b.set_tags([(bf, ["原素材", "旧窗口未保存"], "原素材")])
        self.assertEqual(set(events.iterdir()), before)
        with self.device("a") as (a, _):
            states = a.states(a.root(ar))
            self.assertEqual(a.live(states[old.name]), [])
            self.assertEqual(a.live(states["实际改名.json"]), ["原素材"])

    def test_app_rename_carries_peer_tag_committed_at_the_old_path_before_move(self):
        ar, af = self.ids["a"]
        br, bf = self.ids["b"]
        source = self.nas.resolve() / "manifest.json"
        with self.device("a") as (a, _):
            a.enable(ar)
            a.set_tags([(af, ["原标签"], "")])
        with self.device("b") as (b, _):
            b.synchronize(b.root(br))

        def move(previous, target):
            with server.db(self.folder / "b") as c:
                LibraryFeatures(c).set_tags([(bf, ["同事抢先保存"], None)], append=True)
            previous.rename(target)

        with self.device("a") as (a, c):
            with patch("library_features.rename_without_replacing", side_effect=move):
                a.rename_asset(af, str(source), "新名称")
            states = a.states(a.root(ar))
            self.assertEqual(a.live(states["新名称.json"]), sorted(["原标签", "同事抢先保存"]))
            self.assertEqual(a.live(states[source.name]), [])
            saved = c.execute("SELECT tags FROM files WHERE id=?", (af,)).fetchone()[0]
            self.assertEqual(set(labels(saved)), {"原标签", "同事抢先保存"})

    def test_shared_save_rechecks_path_after_staging_the_tag_event(self):
        ar, af = self.ids["a"]
        source = self.nas / "manifest.json"
        with self.device("a") as (a, _):
            a.enable(ar)
            a.set_tags([(af, ["原标签"], "")])
        events = self.nas / ".material-center" / "tags-v1" / "events"
        before = set(events.iterdir())
        flush = os.fsync

        def move_before_publication(descriptor):
            flush(descriptor)
            source.rename(source.with_name("同事改名.json"))

        with self.device("a") as (a, c):
            with patch("library_features.os.fsync", side_effect=move_before_publication):
                with self.assertRaisesRegex(ValueError, "原文件已移动"):
                    a.set_tags([(af, ["原标签", "未提交"], "原标签")])
            self.assertEqual(c.execute("SELECT tags FROM files WHERE id=?", (af,)).fetchone()[0], "原标签")
        self.assertEqual(set(events.iterdir()), before)

    def test_rename_never_overwrites_and_rolls_back_shared_write_failure(self):
        ar, af = self.ids["a"]
        source = self.nas.resolve() / "manifest.json"
        target = source.with_name("碰撞.json")
        target.write_bytes(b"other file")
        with self.device("a") as (a, _):
            a.enable(ar)
            a.set_tags([(af, ["原标签"], "")])
        for stem in ("../路径", "CON", "AUX.backup", ".隐藏", "结尾."):
            with self.subTest(stem=stem):
                with self.assertRaisesRegex(ValueError, "文件名无效"):
                    with self.device("a") as (a, _):
                        a.rename_asset(af, str(source), stem)
        with self.assertRaisesRegex(ValueError, "已有同名"):
            with self.device("a") as (a, _):
                a.rename_asset(af, str(source), "碰撞")
        self.assertEqual(target.read_bytes(), b"other file")
        with self.assertRaisesRegex(ValueError, "已恢复原文件名"):
            with self.device("a") as (a, _):
                with patch.object(a, "publish", side_effect=PermissionError("模拟 NAS 只读")):
                    a.rename_asset(af, str(source), "其他名称")
        self.assertEqual(source.read_bytes(), b"original media bytes")
        self.assertFalse(source.with_name("其他名称.json").exists())
        with self.device("a") as (_, c):
            self.assertEqual(
                tuple(c.execute("SELECT path,tags FROM files WHERE id=?", (af,)).fetchone()),
                (str(source), "原标签"),
            )

    def test_recycle_restore_across_devices_and_keep_filename_manifest(self):
        root, fid = self.ids["a"]
        with self.device("a") as (a, c):
            c.execute("UPDATE files SET tags=?,favorite=1 WHERE id=?", ("重要", fid))
            result = a.recycle([fid])
            self.assertFalse(result["errors"])
            self.assertFalse((self.nas / "manifest.json").exists())
            entries, errors = a.trash_entries()
            self.assertFalse(errors)
            self.assertEqual(
                Path(entries[0]["payload"]).read_bytes(), b"original media bytes"
            )
            selected = {"root": self.ids["b"][0], "id": entries[0]["id"]}
        with self.device("b") as (b, c):
            self.assertTrue(b.refresh_trash())
            self.assertEqual(c.execute("SELECT missing FROM files").fetchone()[0], 1)
            with patch(
                "library_features.rename_without_replacing",
                side_effect=OSError(errno.EOPNOTSUPP, "unsupported"),
            ):
                restored = b.restore([selected])
                self.assertFalse(restored["errors"])
            self.assertEqual(
                (self.nas / "manifest.json").read_bytes(), b"original media bytes"
            )
        with self.device("a") as (a, c):
            a.refresh_trash()
            row = c.execute("SELECT tags,favorite,missing FROM files").fetchone()
            self.assertEqual(tuple(row), ("重要", 1, 0))

    def test_restore_keeps_payload_if_intent_cannot_be_saved(self):
        with self.device("a") as (a, _):
            a.recycle([self.ids["a"][1]])
            item = a.trash_entries()[0][0]
            selected = {"root": item["root"], "id": item["id"]}
            with patch("library_features.atomic_json", side_effect=OSError("模拟断线")):
                self.assertTrue(a.restore([selected])["errors"])
            self.assertFalse((self.nas / item["name"]).exists())
            self.assertEqual(
                Path(item["payload"]).read_bytes(), b"original media bytes"
            )
            self.assertFalse(a.restore([selected])["errors"])

    def test_interrupted_restore_is_reconciled_on_other_device(self):
        with self.device("a") as (a, _):
            a.recycle([self.ids["a"][1]])
            item = a.trash_entries()[0][0]
        with self.device("b") as (b, _):
            self.assertTrue(b.refresh_trash())

        move = LibraryFeatures.move_restore

        def move_then_disconnect(source, target):
            move(source, target)
            raise OSError(errno.EIO, "模拟文件移动后断线")

        with self.device("a") as (a, _):
            with patch.object(a, "move_restore", side_effect=move_then_disconnect):
                result = a.restore([{"root": item["root"], "id": item["id"]}])
                self.assertTrue(result["errors"])
            self.assertFalse(Path(item["payload"]).exists())
            self.assertEqual(
                (self.nas / item["name"]).read_bytes(), b"original media bytes"
            )

        with self.device("b") as (b, c):
            self.assertTrue(b.refresh_trash())
            self.assertEqual(c.execute("SELECT missing FROM files").fetchone()[0], 0)
            self.assertFalse(b.trash_entries()[0])

    def restore_concurrently(self, identifiers):
        move = LibraryFeatures.move_restore
        find = LibraryFeatures.find_trash
        record = LibraryFeatures.record_restore
        barrier = threading.Barrier(2, timeout=5)
        manifest_lock = threading.Lock()

        def find_item(features, rid, identifier):
            with manifest_lock:
                return find(features, rid, identifier)

        def save_record(item, state, stamp):
            with manifest_lock:
                record(item, state, stamp)

        def simultaneous_move(source, target):
            barrier.wait()
            move(source, target)

        def restore(name):
            with closing(sqlite3.connect(self.folder / name / "library.sqlite3")) as c:
                c.row_factory = sqlite3.Row
                server.configure_catalog(c)
                with c:
                    return LibraryFeatures(c).restore(
                        [{"root": self.ids[name][0], "id": identifiers[name]}]
                    )

        # 让两个请求都完成清单读写，再同时竞争文件目标。
        with (
            patch.object(
                LibraryFeatures, "find_trash", autospec=True, side_effect=find_item
            ),
            patch.object(LibraryFeatures, "record_restore", side_effect=save_record),
            patch.object(
                LibraryFeatures, "move_restore", side_effect=simultaneous_move
            ),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            return list(pool.map(restore, ("a", "b")))

    def test_simultaneous_restore_of_same_item_leaves_one_complete_file(self):
        with self.device("a") as (a, _):
            a.recycle([self.ids["a"][1]])
            item = a.trash_entries()[0][0]
        results = self.restore_concurrently({"a": item["id"], "b": item["id"]})
        self.assertTrue(any(result["processed"] for result in results))
        self.assertFalse(Path(item["payload"]).exists())
        self.assertEqual(
            (self.nas / item["name"]).read_bytes(), b"original media bytes"
        )

    def test_simultaneous_restore_of_two_versions_keeps_losing_payload(self):
        with self.device("a") as (a, _):
            a.recycle([self.ids["a"][1]])
            first = a.trash_entries()[0][0]
        target = self.nas / first["name"]
        target.write_bytes(b"another version")
        server.DATA = self.folder / "b"
        server.scan(self.nas)
        with self.device("b") as (b, _):
            b.recycle([self.ids["b"][1]])
            second = next(
                item for item in b.trash_entries()[0] if item["id"] != first["id"]
            )

        results = self.restore_concurrently({"a": first["id"], "b": second["id"]})
        self.assertEqual(sum(len(result["processed"]) for result in results), 1)
        self.assertEqual(sum(len(result["errors"]) for result in results), 1)
        remaining = [Path(item["payload"]) for item in (first, second)]
        remaining = [path for path in remaining if path.is_file()]
        self.assertEqual(len(remaining), 1)
        self.assertEqual(
            {target.read_bytes(), remaining[0].read_bytes()},
            {b"original media bytes", b"another version"},
        )

    def test_restore_retries_a_short_windows_sharing_violation(self):
        _, fid = self.ids["a"]
        with self.device("a") as (a, _):
            a.recycle([fid])
            item, = a.trash_entries()[0]
            from library_features import rename_without_replacing

            busy = PermissionError(errno.EACCES, "模拟缩略图仍占用回收站文件")
            busy.winerror = 32
            calls = []

            def rename(source, target):
                calls.append(target)
                if len(calls) == 1:
                    raise busy
                rename_without_replacing(source, target)

            with patch("library_features.rename_without_replacing", side_effect=rename):
                result = a.restore([{"root": item["root"], "id": item["id"]}])
            self.assertEqual(len(result["processed"]), 1)
            self.assertEqual(result["errors"], [])
            self.assertEqual(len(calls), 2)
            self.assertEqual((self.nas / "manifest.json").read_bytes(), b"original media bytes")

    def test_file_created_during_restore_is_not_overwritten(self):
        with self.device("a") as (a, _):
            a.recycle([self.ids["a"][1]])
            item = a.trash_entries()[0][0]
            selected = {"root": item["root"], "id": item["id"]}
            move = a.move_restore

            def create_collision(source, target):
                target.write_bytes(b"another user's media")
                move(source, target)

            with patch.object(a, "move_restore", side_effect=create_collision):
                self.assertTrue(a.restore([selected])["errors"])
            self.assertEqual(
                (self.nas / item["name"]).read_bytes(), b"another user's media"
            )
            self.assertEqual(
                Path(item["payload"]).read_bytes(), b"original media bytes"
            )

    def test_retry_finishes_interrupted_hardlink_restore(self):
        with self.device("a") as (a, _):
            a.recycle([self.ids["a"][1]])
            item = a.trash_entries()[0][0]
            selected = {"root": item["root"], "id": item["id"]}

            def link_then_disconnect(source, target):
                os.link(source, target)
                raise OSError(errno.EIO, "模拟硬链接发布后断线")

            with patch.object(a, "move_restore", side_effect=link_then_disconnect):
                self.assertTrue(a.restore([selected])["errors"])
            self.assertTrue(Path(item["payload"]).exists())
            self.assertFalse(a.restore([selected])["errors"])
            self.assertFalse(Path(item["payload"]).exists())
            self.assertEqual(
                (self.nas / item["name"]).read_bytes(), b"original media bytes"
            )

    def test_unsupported_restore_preserves_recycled_file(self):
        with self.device("a") as (a, _):
            a.recycle([self.ids["a"][1]])
            item = a.trash_entries()[0][0]
            selected = {"root": item["root"], "id": item["id"]}
            unsupported = OSError(errno.EOPNOTSUPP, "unsupported")
            with (
                patch(
                    "library_features.rename_without_replacing", side_effect=unsupported
                ),
                patch("library_features.os.link", side_effect=unsupported),
            ):
                result = a.restore([selected])
            self.assertIn("不支持安全还原", result["errors"][0]["error"])
            self.assertFalse((self.nas / item["name"]).exists())
            self.assertEqual(
                Path(item["payload"]).read_bytes(), b"original media bytes"
            )

    def test_restore_collision_and_confirmed_purge_only_inside_bin(self):
        with self.device("a") as (a, c):
            a.recycle([self.ids["a"][1]])
            item = a.trash_entries()[0][0]
            selected = {"root": item["root"], "id": item["id"]}
            (self.nas / "manifest.json").write_bytes(b"new same-name media")
            self.assertTrue(a.restore([selected])["errors"])
            self.assertEqual(
                (self.nas / "manifest.json").read_bytes(), b"new same-name media"
            )
            with self.assertRaises(ValueError):
                a.purge([selected], "")
            self.assertTrue(Path(item["payload"]).is_file())
            self.assertEqual(
                len(a.purge([selected], "PERMANENTLY_DELETE")["processed"]), 1
            )
            self.assertEqual(
                (self.nas / "manifest.json").read_bytes(), b"new same-name media"
            )

    def test_corrupt_or_traversing_manifest_is_not_deleted(self):
        outside = self.folder / "outside.txt"
        outside.write_text("keep")
        with self.device("a") as (a, c):
            a.recycle([self.ids["a"][1]])
            item = a.trash_entries()[0][0]
            manifest = Path(item["directory"]) / "manifest.json"
            record = json.loads(manifest.read_text())
            record["relative"] = "../outside.txt"
            manifest.write_text(json.dumps(record))
            self.assertTrue(a.trash_entries()[1])
            self.assertTrue(
                a.purge(
                    [{"root": item["root"], "id": item["id"]}], "PERMANENTLY_DELETE"
                )["errors"]
            )
        self.assertEqual(outside.read_text(), "keep")

    def test_shared_metadata_and_recycle_files_are_not_rescanned(self):
        with self.device("a") as (a, c):
            a.enable(self.ids["a"][0])
            a.recycle([self.ids["a"][1]])
        server.DATA = self.folder / "a"
        self.assertEqual(server.scan(self.nas), 0)


if __name__ == "__main__":
    unittest.main()

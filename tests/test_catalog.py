"""Correctness and failure-isolation checks for large-library infrastructure."""

import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server
from catalog_index import CatalogReader, CatalogChanged, filter_query, name_key, query_counts
from preview_jobs import PreviewJobs, PreviewBusy
from cache_maintenance import pin, trim


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data = server.DATA
        server.DATA = Path(self.tmp.name) / "data"
        server.initialize()
        self.root = Path(self.tmp.name) / "media"
        self.root.mkdir()
        (self.root / "sub").mkdir()
        for index in range(245):
            folder = self.root if index < 5 else self.root / "sub"
            (folder / f"风光_{index:04}.txt").write_text(str(index))
        server.scan(self.root)
        self.reader = CatalogReader()

    def tearDown(self):
        if self.reader.connection:
            self.reader.connection.close()
        server.DATA = self.old_data
        self.tmp.cleanup()

    def items(self, query="recursive=1", **extra):
        params = parse_qs(query, keep_blank_values=True)
        params.update({key: [str(value)] for key, value in extra.items()})
        return self.reader.items(server.DATA, params)

    def test_search_merge_upgrade_preserves_existing_matches(self):
        asset = self.items(sort="name", limit=1)["files"][0]
        with server.db() as db:
            db.execute("UPDATE files SET tags='保留搜索词' WHERE id=?", (asset["id"],))
            db.execute("INSERT INTO file_search(file_search,rank) VALUES('automerge',4)")
            db.execute("DELETE FROM catalog_schema WHERE version=6")
        before = self.items(search="保留搜索词", snapshot="browse")
        server.initialize()
        server.initialize()
        self.assertEqual(self.items(search="保留搜索词", snapshot="browse"), before)
        with server.db() as db:
            self.assertEqual(db.execute("SELECT v FROM file_search_config WHERE k='automerge'").fetchone()[0], 12)
            db.execute("UPDATE files SET tags='' WHERE id=?", (asset["id"],))
        self.assertEqual(self.items(search="保留搜索词")["total"], 0)

    def test_affinity_upgrade_reclassifies_existing_rows_without_a_scan(self):
        for name in ("插画.af", "海报.afpub"):
            (self.root / name).write_bytes(b"\x00\xffKA")
        server.scan(self.root)
        with server.db() as db:
            db.execute("UPDATE files SET kind='other',tags='归档' WHERE ext IN ('af','afpub')")
            before = [tuple(row) for row in db.execute("SELECT id,path,tags FROM files WHERE ext IN ('af','afpub') ORDER BY id")]
            db.execute("DELETE FROM catalog_schema WHERE version=12")
        server.initialize()
        with server.db() as db:
            after = [tuple(row) for row in db.execute(
                "SELECT id,path,tags FROM files WHERE ext IN ('af','afpub') AND kind='project' ORDER BY id"
            )]
        self.assertEqual(len(before), 2)
        self.assertEqual(after, before)

    def test_format_upgrade_preserves_assets_and_updates_kinds_without_a_scan(self):
        formats = {"pdd": "image", "ivf": "video", "h265": "video", "wv": "audio", "indt": "project",
                   "psdt": "image", "ait": "image", "epsf": "image", "iff": "image", "sgi": "image",
                   "pam": "image", "pfm": "image", "266": "video", "h266": "video", "vvc": "video",
                   "fla": "project", "xfl": "project"}
        for ext in formats:
            (self.root / f"样本.{ext}").touch()
        server.scan(self.root)
        with server.db() as db:
            db.execute("UPDATE files SET kind='other',tags='归档',favorite=1 WHERE name LIKE '样本.%'")
            before = [tuple(row) for row in db.execute(
                "SELECT id,path,tags,favorite FROM files WHERE name LIKE '样本.%' ORDER BY id"
            )]
            db.execute("DELETE FROM catalog_schema WHERE version IN (18,19,20,21)")
        server.initialize()
        with server.db() as db:
            rows = db.execute("SELECT id,path,tags,favorite,ext,kind FROM files WHERE name LIKE '样本.%' ORDER BY id").fetchall()
        self.assertEqual(len(rows), len(formats))
        self.assertEqual([tuple(row)[:4] for row in rows], before)
        self.assertEqual({row["ext"]: row["kind"] for row in rows}, formats)

    def test_scan_sort_key_upgrade_preserves_legacy_tags_and_direct_file_inserts(self):
        asset = self.items(sort="name", limit=1)["files"][0]
        with server.db() as db:
            db.execute("UPDATE files SET tags='保留检索标签',favorite=1 WHERE id=?", (asset["id"],))
            db.execute("DELETE FROM catalog_schema WHERE version=7")
            db.execute("DROP TRIGGER catalog_insert")
            db.execute("""CREATE TRIGGER catalog_insert AFTER INSERT ON files BEGIN
                UPDATE files SET name_key=catalog_name_key(NEW.name) WHERE id=NEW.id;
                INSERT INTO file_search(rowid,name,path,tags) VALUES(NEW.id,NEW.name,NEW.path,NEW.tags);
            END""")
        server.initialize()
        scanned = self.root / "重庆拍摄_12.txt"
        scanned.write_text("新增扫描素材", encoding="utf-8")
        server.scan(self.root)
        with server.db() as db:
            self.assertEqual(db.execute("SELECT name_key FROM files WHERE path=?", (str(scanned.resolve()),)).fetchone()[0],
                             name_key(scanned.name))
            db.execute("""INSERT INTO files(root,path,name,folder,kind,ext,size,modified,tags)
                        VALUES(1,?,? ,'.','other','txt',1,1,'还原后可检索')""",
                       (str(self.root / "银行采访_2.txt"), "银行采访_2.txt"))
            restored = db.execute("SELECT id,name_key FROM files WHERE name='银行采访_2.txt'").fetchone()
            self.assertEqual(restored["name_key"], name_key("银行采访_2.txt"))
            self.assertEqual(db.execute("SELECT tag FROM file_tags WHERE file_id=?", (restored["id"],)).fetchone()[0],
                             "还原后可检索")
        results = self.items(search="保留检索标签")["files"]
        self.assertEqual([(row["id"], row["favorite"]) for row in results], [(asset["id"], 1)])
        self.assertEqual(self.items(search="还原后可检索")["total"], 1)

    def test_short_search_reuses_ordered_matches_and_refreshes_after_edits(self):
        original = self.items(limit=3, sort="name")["files"]
        with server.db() as db:
            for asset in original:
                db.execute("UPDATE files SET tags='A%' WHERE id=?", (asset["id"],))
            db.execute("UPDATE files SET tags='AX' WHERE id=?", (original[-1]["id"],))
        first = self.items(search="a%", sort="name", limit=1, snapshot="browse")
        query = dict(search="a%", sort="name", limit=1, revision=first["revision"], snapshot="browse")
        trace = []
        self.reader.connection.set_trace_callback(trace.append)
        try:
            second = self.items(offset=1, **query)
            self.assertEqual(self.items(offset=9, **query)["files"], [])
        finally:
            self.reader.connection.set_trace_callback(None)
        self.assertEqual(first["total"], 2)
        self.assertEqual(first["size"], sum(asset["size"] for asset in original[:2]))
        self.assertEqual([first["files"][0]["id"], second["files"][0]["id"]], [asset["id"] for asset in original[:2]])
        self.assertFalse(any(" LIKE " in sql for sql in trace))
        with server.db() as db:
            db.execute("UPDATE files SET tags='' WHERE id=?", (original[0]["id"],))
        with self.assertRaises(CatalogChanged):
            self.items(**query)
        self.assertEqual(self.items(search="a%", sort="name")["total"], 1)

    def test_short_search_over_cache_limit_still_returns_deep_results(self):
        with patch("catalog_index.SHORT_RESULT_LIMIT", 5):
            page = self.items(search="风光", sort="name", limit=5, offset=20)
        expected = self.items(sort="name", limit=5, offset=20)
        self.assertEqual(page["total"], expected["total"])
        self.assertEqual(page["files"], expected["files"])

    def test_chinese_name_order_keeps_phrase_readings_and_natural_numbers(self):
        samples = (
            ("银行 Ａ－１０ 🎥.jpg", "yinhang a-10 🎥.jpg"),
            ("重庆—银行02.mov", "chongqing—yinhang02.mov"),
            ("银行01.mov", "yinhang01.mov"),
            ("银行2.mov", "yinhang2.mov"),
        )
        for name, pinyin in samples:
            with self.subTest(name=name):
                self.assertEqual(name_key(name), name_key(pinyin))
        self.assertLess(name_key("重庆航拍2.mov"), name_key("重庆航拍10.mov"))

    def test_recursive_directory_totals_use_indexed_folder_aggregates(self):
        children = {
            "现场%_/近景/一.txt": b"123", "现场%_/根层.txt": b"12345",
            "现场%_外/二.txt": b"123456789", "现场aa/三.txt": b"a",
        }
        for relative, contents in children.items():
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(contents)
        server.scan(self.root)
        args = {"root": ["1"], "folder": ["现场%_"], "recursive": ["1"]}
        where, parameters, _ = filter_query(args)
        with server.db() as db:
            trace = []
            db.set_trace_callback(trace.append)
            self.assertEqual(tuple(query_counts(db, where, parameters)), (2, 8))
            self.assertTrue(any("FROM catalog_folder_totals" in sql for sql in trace))
            self.assertFalse(any("FROM files" in sql for sql in trace))
        page = self.reader.items(server.DATA, args)
        self.assertEqual({file["name"] for file in page["files"]}, {"一.txt", "根层.txt"})
        self.assertEqual((page["total"], page["size"]), (2, 8))

    def test_multiple_search_terms_across_name_folder_and_tags(self):
        with server.db() as connection:
            connection.execute("UPDATE files SET tags='航拍镜头, 航拍 现场' WHERE name='风光_0009.txt'")
        self.assertEqual(self.items(search="镜头  sub  风光_0009")["total"], 1)
        self.assertEqual(self.items(search="sub 风光_0009 镜头")["total"], 1)
        self.assertEqual(self.items(search='“航拍 现场” 风光_0009')["total"], 1)
        self.assertEqual(self.items(search='"航拍 镜头" 风光_0009')["total"], 0)
        self.assertEqual(self.items(search="镜头 不存在")["total"], 0)

    def test_relevance_prefers_exact_name_then_name_tags_and_path(self):
        ranked_folder = self.root / "航拍镜头"
        ranked_folder.mkdir()
        names = ["航拍镜头.txt", "航拍镜头花絮.txt", "标签素材.txt", "路径素材.txt"]
        for index, name in enumerate(names):
            folder = ranked_folder if index == 3 else self.root
            (folder / name).write_text(name, encoding="utf-8")
        server.scan(self.root)
        with server.db() as connection:
            connection.execute("UPDATE files SET tags='航拍镜头',modified=100 WHERE name=?", (names[2],))
            connection.execute("UPDATE files SET modified=1 WHERE name=?", (names[0],))
        params = {"recursive": ["1"], "search": ["航拍镜头"], "sort": ["relevance"], "snapshot": ["browse"]}
        full = self.reader.items(server.DATA, params)
        self.assertEqual([row["name"] for row in full["files"]], names)

        for cache in (True, False):
            self.reader.search_results.clear()
            with patch("catalog_index.SHORT_RESULT_LIMIT", 131_072 if cache else 0):
                for index, asset in enumerate(full["files"]):
                    page = self.reader.items(server.DATA, params | {"offset": [str(index)], "limit": ["1"]})
                    self.assertEqual(page["files"][0]["id"], asset["id"])
                    result = self.reader.asset_location(server.DATA, asset["id"], asset["path"], "relevance",
                        parameters=params | {"revision": [full["revision"]]})
                    self.assertEqual(result["position"], index)

        refined = params | {"search": [""], "refine": [json.dumps([{"search": "航拍镜头"}])]}
        self.assertEqual([row["name"] for row in self.reader.items(server.DATA, refined)["files"]], names)

    def test_pagination_scopes_tags_search_and_invalidation(self):
        summary = self.reader.catalog(server.DATA)
        self.assertEqual(summary["total"], 245)
        self.assertEqual(self.items()["total"], 245)
        self.assertEqual(len(self.items()["files"]), 160)
        self.assertEqual(len(self.items(offset=240)["files"]), 5)
        self.assertEqual(len(self.items(limit=99999)["files"]), 200)
        self.assertEqual(self.items("")["total"], 0)
        self.assertEqual(self.items("root=1")["total"], 5)
        self.assertEqual(self.items("root=1&folder=sub")["total"], 240)
        self.assertEqual(self.items("recursive=1&search=风光_000")["total"], 10)
        self.assertEqual(self.items("recursive=1&search=%25")["total"], 0)
        with server.db() as c:
            c.execute("UPDATE files SET tags='风景, 风景区',favorite=1 WHERE id=1")
        with self.assertRaises(CatalogChanged):
            self.items(revision=summary["revision"])
        self.assertEqual(self.items("recursive=1&tag=风景")["total"], 1)
        self.assertEqual(self.items("recursive=1&tag=风")["total"], 0)
        self.assertEqual(self.items("view=favorite")["total"], 1)
        latest = self.reader.catalog(server.DATA)
        self.assertEqual(latest["favorites"], 1)
        self.assertNotEqual(latest["revision"], summary["revision"])
        self.assertEqual(
            self.reader.catalog(server.DATA)["revision"], latest["revision"]
        )

    def test_background_analysis_keeps_plain_pages_valid(self):
        plain = self.items(snapshot="browse")
        color = self.items("recursive=1&colors=red", snapshot="browse")
        shape = self.items("recursive=1&shape=landscape", snapshot="browse")
        with server.db() as connection:
            connection.execute("INSERT INTO file_colors VALUES(1,'red')")
            connection.execute("INSERT INTO file_color_analysis VALUES(1)")
        self.assertEqual(self.items(snapshot="browse", revision=plain["revision"], offset=160)["total"], 245)
        self.assertEqual(self.items("recursive=1&shape=landscape", snapshot="browse", revision=shape["revision"])["total"], 0)
        with self.assertRaises(CatalogChanged):
            self.items("recursive=1&colors=red", snapshot="browse", revision=color["revision"])
        self.assertEqual(self.items("recursive=1&colors=red", snapshot="browse")["total"], 1)
        with server.db() as connection:
            connection.execute("INSERT INTO file_dimensions(file_id,width,height) VALUES(1,320,180)")
        self.assertEqual(self.items(snapshot="browse", revision=plain["revision"], offset=0)["total"], 245)
        query = {"recursive": ["1"], "snapshot": ["browse"], "revision": [plain["revision"]]}
        selected = self.reader.selection(server.DATA, query, [1])
        self.assertEqual(selected[1]["id"], 1)
        location = self.reader.asset_location(server.DATA, 1, selected[1]["path"], "modified", parameters=query)
        self.assertEqual(location["revision"], plain["revision"])
        with self.assertRaises(CatalogChanged):
            self.items("recursive=1&shape=landscape", snapshot="browse", revision=shape["revision"])
        self.assertEqual(self.items("recursive=1&shape=landscape", snapshot="browse")["total"], 1)
        with server.db() as connection:
            connection.execute("UPDATE files SET tags='团队标签' WHERE id=1")
        with self.assertRaises(CatalogChanged):
            self.items(snapshot="browse", revision=plain["revision"], offset=160)

    def test_asset_location_matches_unfiltered_folder_sort(self):
        with server.db() as c:
            c.execute("UPDATE files SET modified=5 WHERE id%2=0")
            c.execute("UPDATE files SET size=NULL,modified=NULL WHERE id%5=0")
        for sort in ("name", "size", "modified"):
            for folder, offset in (("", 3), ("sub", 193), ("sub", 239)):
                with self.subTest(sort=sort, folder=folder, offset=offset):
                    page = self.items(
                        f"root=1&folder={folder}", sort=sort, offset=offset, limit=1
                    )
                    asset = page["files"][0]
                    self.assertEqual(
                        self.reader.asset_location(
                            server.DATA, asset["id"], asset["path"], sort
                        ),
                        {
                            "source": str(self.root.resolve()),
                            "folder": folder,
                            "position": offset,
                            "revision": page["revision"],
                        },
                    )
        self.assertEqual(
            self.reader.asset_location(
                server.DATA, asset["id"], asset["path"] + ".bak", "name"
            ),
            {},
        )
        with server.db() as c:
            c.execute("UPDATE files SET missing=1 WHERE id=?", (asset["id"],))
        self.assertEqual(
            self.reader.asset_location(server.DATA, asset["id"], asset["path"], "name"),
            {},
        )

    def test_kind_counts_backfill_and_follow_asset_changes(self):
        for name, size in (("片段.mp4", 23), ("照片.jpg", 11), ("录音.wav", 7)):
            (self.root / "sub" / name).write_bytes(bytes(size))
        other = self.root.parent / "另一个素材库"
        other.mkdir()
        (other / "录音.wav").write_bytes(bytes(17))
        server.scan(self.root)
        server.scan(other)
        with server.db() as c:
            c.execute("DELETE FROM catalog_schema WHERE version=5")
            for change in ("insert", "update", "delete"):
                c.execute(f"DROP TRIGGER catalog_kind_totals_{change}")
            c.execute("DROP TABLE catalog_kind_totals")
            c.execute(
                """CREATE TABLE catalog_kind_totals(
                    root INTEGER NOT NULL, kind TEXT NOT NULL, count INTEGER NOT NULL,
                    PRIMARY KEY(root,kind)
                ) WITHOUT ROWID"""
            )
            c.execute(
                """INSERT INTO catalog_kind_totals SELECT root,kind,COUNT(*) FROM files
                   WHERE missing=0 GROUP BY root,kind"""
            )
        server.initialize()

        def media_counts(summary):
            return [summary["kind_counts"].get(kind, 0) for kind in ("video", "image", "audio")]

        def totals(query, **params):
            result = self.items(query, **params)
            return result["total"], result["size"]

        summary = self.reader.catalog(server.DATA)
        self.assertEqual(media_counts(summary), [1, 1, 2])
        roots = {row["path"]: row for row in summary["roots"]}
        first_root = roots[str(self.root.resolve())]
        self.assertEqual(media_counts(first_root), [1, 1, 1])
        other_root = roots[str(other.resolve())]
        self.assertEqual(media_counts(other_root), [0, 0, 1])
        online = f"{first_root['id']},{other_root['id']}"
        self.assertEqual(totals("view=audio"), (2, 24))
        self.assertEqual(totals("view=audio&kind=audio", available_roots=online), (2, 24))
        self.assertEqual(totals("view=audio", available_roots=other_root["id"]), (1, 17))
        self.assertEqual(totals("view=audio", available_roots=""), (0, 0))
        self.assertEqual(totals("view=audio&kind=image", available_roots=online), (0, 0))
        self.assertEqual(totals("view=audio&min_size=10", available_roots=online), (1, 17))
        self.assertEqual(totals("view=audio&folder=sub", root=first_root["id"]), (1, 7))

        with server.db() as c:
            c.execute("UPDATE files SET missing=1 WHERE name='照片.jpg'")
            c.execute("UPDATE files SET root=?,kind='image' WHERE name='片段.mp4'", (other_root["id"],))
            c.execute("DELETE FROM files WHERE root=? AND name='录音.wav'", (other_root["id"],))
            c.execute("UPDATE files SET size=51 WHERE name='录音.wav'")
            c.execute(
                "INSERT INTO files(path,name,kind,size) VALUES('/legacy.wav','legacy.wav','audio',13)"
            )
        updated = self.reader.catalog(server.DATA)
        self.assertEqual(media_counts(updated), [0, 1, 1])
        self.assertEqual(media_counts(next(row for row in updated["roots"] if row["id"] == other_root["id"])), [0, 1, 0])
        self.assertEqual(totals("view=image", available_roots=other_root["id"]), (1, 23))
        self.assertEqual(totals("view=audio", available_roots=online), (1, 51))
        self.assertEqual(totals("view=audio"), (2, 64))

    def test_asset_location_uses_current_filters_across_pages(self):
        with server.db() as c:
            c.execute("UPDATE files SET favorite=1 WHERE id>25")
        query = "root=1&recursive=1&view=favorite&search=风光&sort=name"
        page = self.items(query, offset=192, limit=1)
        asset = page["files"][0]
        params = parse_qs(query)
        params["revision"] = [page["revision"]]
        location = self.reader.asset_location(
            server.DATA, asset["id"], asset["path"], "name", parameters=params
        )
        self.assertEqual(location["position"], 192)
        self.assertEqual(location["folder"], "sub")
        params["search"] = ["不匹配"]
        self.assertEqual(
            self.reader.asset_location(
                server.DATA, asset["id"], asset["path"], "name", parameters=params
            ),
            {},
        )
        with server.db() as c:
            c.execute("UPDATE files SET favorite=0 WHERE id=?", (asset["id"],))
        with self.assertRaises(CatalogChanged):
            self.reader.asset_location(
                server.DATA, asset["id"], asset["path"], "name", parameters=params
            )

    def test_advanced_filters_share_pagination_counts_and_selection(self):
        with server.db() as c:
            c.executemany(
                "UPDATE files SET ext=?,size=?,modified=? WHERE id=?",
                [
                    ("jpeg", 100, 1000, 1),
                    ("png", 300, 1999.9, 2),
                    ("png", 250, 2000, 3),
                    ("jpeg", 99, 1500, 4),
                    ("jpeg", 301, 1500, 5),
                ],
            )
        filters = dict(
            extensions="JPEG,.PNG",
            min_size=100,
            max_size=300,
            modified_after=1000,
            modified_before=2000,
            sort="size",
        )
        first = self.items("", limit=1, **filters)
        self.assertEqual((first["total"], first["size"]), (2, 400))
        self.assertEqual([row["id"] for row in first["files"]], [2])
        self.assertEqual(
            [row["id"] for row in self.items("", offset=1, **filters)["files"]], [1]
        )
        params = {key: [str(value)] for key, value in filters.items()}
        params["revision"] = [first["revision"]]
        self.assertEqual(
            set(self.reader.selection(server.DATA, params, range(1, 6))), {1, 2}
        )
        for invalid in (
            {"extensions": "png,*"},
            {"min_size": 5, "max_size": 4},
            {"modified_after": 1, "modified_before": 1},
        ):
            with self.assertRaises(ValueError):
                self.items("", **invalid)

    def test_connected_sources_limit_aggregate_without_hiding_offline_folder(self):
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        (other / "离线样本.txt").write_text("索引应保留", encoding="utf-8")
        server.scan(other)
        second = next(
            row["id"]
            for row in self.reader.catalog(server.DATA)["roots"]
            if row["path"] == str(other.resolve())
        )

        self.assertEqual(self.items()["total"], 246)
        self.assertEqual(self.items(available_roots="")["total"], 0)
        self.assertEqual(self.items(available_roots="1")["total"], 245)
        self.assertEqual(self.items(available_roots=f"1,{second},1")["total"], 246)
        self.assertEqual(self.items(root=second, available_roots="1")["total"], 1)

    def test_catalog_totals_follow_index_changes_and_rollback(self):
        with server.db() as c:
            c.execute(
                "UPDATE files SET tags='待审, 成片, 成片',size=50,favorite=1 WHERE id=1"
            )
            c.execute("UPDATE files SET tags='成片' WHERE id=2")
        summary = self.reader.catalog(server.DATA)
        self.assertEqual(
            summary["tags"], [{"tag": "待审", "count": 1}, {"tag": "成片", "count": 2}]
        )
        self.assertEqual(summary["favorites"], 1)
        with server.db() as c:
            c.execute("UPDATE files SET missing=1 WHERE id=1")
            c.execute("UPDATE files SET folder='sub' WHERE id=2")
        summary = self.reader.catalog(server.DATA)
        self.assertEqual(summary["total"], 244)
        self.assertEqual(summary["favorites"], 0)
        self.assertEqual(summary["tags"], [{"tag": "成片", "count": 1}])
        self.assertEqual(self.items("root=1")["total"], 3)
        self.assertEqual(self.items("root=1&folder=sub")["total"], 241)
        with server.db() as c:
            c.execute("UPDATE files SET missing=0 WHERE id=1")
            c.execute("DELETE FROM files WHERE id=2")
            c.rollback()
        self.assertEqual(self.reader.catalog(server.DATA), summary)
        with server.db() as c:
            c.execute("UPDATE files SET missing=0 WHERE id=1")
            c.execute("DELETE FROM files WHERE id=2")
        self.assertEqual(
            self.reader.catalog(server.DATA)["tags"],
            [{"tag": "待审", "count": 1}, {"tag": "成片", "count": 1}],
        )

    def test_deep_page_preserves_order_and_filters(self):
        with server.db() as c:
            c.execute(
                """WITH RECURSIVE ids(n) AS (
                     VALUES(1) UNION ALL SELECT n+1 FROM ids WHERE n<4500
                   )
                   INSERT INTO files(root,path,name,folder,kind,ext,size,modified,tags)
                   SELECT 1,'/fixture/'||n,'test'||n,'.','image','png',n%3,n%5,'深页'
                   FROM ids"""
            )
            c.commit()
            for sort, order in (
                ("name", "name_key,id"),
                ("size", "size DESC,id"),
                ("modified", "modified DESC,id"),
            ):
                expected = [
                    row[0]
                    for row in c.execute(
                        "SELECT id FROM files WHERE root=1 AND kind='image' "
                        "ORDER BY " + order + " LIMIT 160 OFFSET 4200"
                    )
                ]
                actual = self.items(
                    "root=1&recursive=1&kind=image&tag=深页", sort=sort, offset=4200
                )
                self.assertEqual(actual["total"], 4500)
                self.assertEqual([row["id"] for row in actual["files"]], expected)

    def test_browsing_cached_index_never_stats_nas(self):
        real_stat = Path.stat

        def guarded(path, *args, **kwargs):
            if str(path).startswith(str(self.root)):
                raise AssertionError("Browsing should not contact NAS")
            return real_stat(path, *args, **kwargs)

        with patch.object(Path, "stat", guarded):
            self.assertEqual(self.reader.catalog(server.DATA)["total"], 245)
            self.assertEqual(self.items()["total"], 245)
            row = self.items()["files"][0]
            server.MediaSupport(server.DATA).folder(row)

    def test_scan_walk_does_not_lock_readers_or_tag_writer(self):
        entered, release = threading.Event(), threading.Event()
        failures = []
        real_scan = server.scan_directory_entries
        (self.root / "new.txt").write_text("new")

        def paused(path):
            if Path(path) == self.root.resolve():
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("test stalled")
            return real_scan(path)

        def run():
            try:
                server.scan(self.root)
            except Exception as error:
                failures.append(error)

        with patch.object(server, "scan_directory_entries", paused):
            worker = threading.Thread(target=run)
            worker.start()
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(self.items()["total"], 245)
                with server.db() as c:
                    c.execute(
                        "UPDATE files SET tags='扫描中修改',favorite=1 WHERE id=1"
                    )
                self.assertEqual(self.items("recursive=1&tag=扫描中修改")["total"], 1)
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(self.items()["total"], 246)
        self.assertEqual(self.items("recursive=1&tag=扫描中修改")["total"], 1)

    def test_no_change_rescan_does_not_invalidate_catalog(self):
        before = self.reader.catalog(server.DATA)["revision"]
        server.scan(self.root)
        self.assertEqual(self.reader.catalog(server.DATA)["revision"], before)

    def test_upgrade_legacy_index_preserves_tags_and_favorites(self):
        import sqlite3

        server.DATA = Path(self.tmp.name) / "legacy"
        server.DATA.mkdir()
        c = sqlite3.connect(server.DATA / "library.sqlite3")
        c.executescript(
            """CREATE TABLE roots(id INTEGER PRIMARY KEY,path TEXT UNIQUE);
          CREATE TABLE files(id INTEGER PRIMARY KEY,root INTEGER,path TEXT UNIQUE,name TEXT,folder TEXT,ext TEXT,kind TEXT,size INTEGER,modified REAL,favorite INTEGER DEFAULT 0,tags TEXT DEFAULT '',missing INTEGER DEFAULT 0);
          CREATE TABLE shared_roots(root INTEGER PRIMARY KEY,enabled INTEGER DEFAULT 0,bootstrapped INTEGER DEFAULT 0,error TEXT DEFAULT '');
          INSERT INTO shared_roots VALUES(5,1,1,'旧同步状态');
          INSERT INTO roots VALUES(5,'/offline/legacy');
          INSERT INTO files VALUES(7,5,'/offline/legacy/子目录/图像10.jpg','图像10.jpg','子目录','jpg','image',100,100,1,'旧标签',0);"""
        )
        c.commit()
        c.close()
        server.initialize()
        self.assertEqual(self.items("view=favorite")["total"], 1)
        self.assertEqual(self.items("recursive=1&tag=旧标签")["files"][0]["id"], 7)
        summary = self.reader.catalog(server.DATA)
        self.assertEqual(summary["total"], 1)
        self.assertEqual(
            (summary["roots"][0]["shared_tags"], summary["roots"][0]["sync_error"]),
            (1, "旧同步状态"),
        )
        self.assertEqual(
            self.reader.catalog(server.DATA)["directories"][0]["folder"], "子目录"
        )

    def test_natural_name_order(self):
        values = ["file10", "file2", "file1", "FILE3"]
        self.assertEqual(
            sorted(values, key=name_key), ["file1", "file2", "FILE3", "file10"]
        )


class ResourceBoundsTests(unittest.TestCase):
    def test_preview_queue_coalesces_bounds_and_skips_obsolete_work(self):
        queue = PreviewJobs(workers=1, pending=1)
        entered, release = threading.Event(), threading.Event()

        def active():
            entered.set()
            release.wait(4)
            return "done"

        first = queue.submit("first", 1, active)
        self.assertTrue(entered.wait(2))
        self.assertIs(first, queue.submit("first", 1, lambda: None))
        ran = []
        queue.focus("client", [2])
        obsolete = queue.submit("second", 2, lambda: ran.append(2), client="client")
        with self.assertRaises(PreviewBusy):
            queue.submit("third", 3, lambda: None)
        queue.focus("client", [])
        release.set()
        self.assertEqual(first.result(timeout=3), "done")
        with self.assertRaises(PreviewBusy):
            obsolete.result(timeout=3)
        self.assertEqual(ran, [])

    def test_reserved_preview_can_open_while_two_regular_decodes_are_stuck(self):
        queue = PreviewJobs(workers=2, reserve_interactive=True)
        entered = [threading.Event(), threading.Event()]
        release = threading.Event()

        def stalled(index):
            entered[index].set()
            release.wait(4)

        blockers = [queue.submit(str(index), index, lambda i=index: stalled(i)) for index in range(2)]
        try:
            self.assertTrue(all(event.wait(1) for event in entered))
            waiting = queue.submit("new-preview", 3, lambda: "preview", client="gallery")
            self.assertFalse(waiting.done())
            opened = queue.submit(
                "new-preview", 3, lambda: self.fail("预览已排队，无需再次解码"),
                client="inspector", interactive=True,
            )
            self.assertIs(opened, waiting)
            self.assertEqual(opened.result(timeout=1), "preview")
            self.assertFalse(any(future.done() for future in blockers))
        finally:
            release.set()
            for future in blockers:
                future.result(timeout=2)

    def test_opening_queued_thumbnail_promotes_same_decode(self):
        queue = PreviewJobs(workers=1, pending=2)
        entered, release = threading.Event(), threading.Event()
        order = []

        def busy():
            entered.set()
            release.wait(4)

        active = queue.submit("active", 0, busy)
        try:
            self.assertTrue(entered.wait(2))
            background = queue.submit(
                "background", 1, lambda: order.append("background")
            )
            image = queue.submit(
                "image", 2, lambda: order.append("opened"), client="grid"
            )
            opened = queue.submit(
                "image",
                2,
                lambda: self.fail("重复解码"),
                client="detail",
                interactive=True,
                priority=0,
            )
            self.assertIs(opened, image)
        finally:
            release.set()
        for future in (active, opened, background):
            future.result(timeout=3)
        self.assertEqual(order, ["opened", "background"])

    def test_opening_when_queue_is_full_replaces_only_background_work(self):
        queue = PreviewJobs(workers=1, pending=2)
        entered, release = threading.Event(), threading.Event()

        def busy():
            entered.set()
            release.wait(4)

        active = queue.submit("active", 0, busy)
        try:
            self.assertTrue(entered.wait(2))
            queued = queue.submit("thumbnail", 1, lambda: self.fail("应当让位"))
            earlier = queue.submit(
                "earlier", 2, lambda: 2, interactive=True, priority=0
            )
            opened = queue.submit("opened", 3, lambda: 3, interactive=True, priority=0)
            with self.assertRaises(PreviewBusy):
                queue.submit("extra", 4, lambda: None, interactive=True, priority=0)
            with self.assertRaises(PreviewBusy):
                queued.result(timeout=1)
        finally:
            release.set()
        active.result(timeout=3)
        self.assertEqual(earlier.result(timeout=3), 2)
        self.assertEqual(opened.result(timeout=3), 3)

    def test_old_preview_returns_to_background_after_switch(self):
        queue = PreviewJobs(workers=1, pending=1)
        entered, release = threading.Event(), threading.Event()

        def active():
            entered.set()
            release.wait(4)

        running = queue.submit("active", 0, active)
        try:
            self.assertTrue(entered.wait(2))
            queue.focus("detail", [1])
            old = queue.submit("old", 1, lambda: 1, client="grid")
            queue.submit("old", 1, lambda: 1, client="detail", interactive=True)
            queue.focus("detail", [2])
            new = queue.submit("new", 2, lambda: 2, client="detail", interactive=True)
            with self.assertRaises(PreviewBusy):
                old.result(timeout=1)
        finally:
            release.set()
        running.result(timeout=3)
        self.assertEqual(new.result(timeout=3), 2)

    def test_shared_preview_remains_wanted_when_one_client_leaves(self):
        queue = PreviewJobs(workers=1, pending=1)
        entered, release = threading.Event(), threading.Event()

        def active():
            entered.set()
            release.wait(4)

        queue.focus("a", [1])
        queue.focus("b", [1])
        first = queue.submit("same", 1, active, client="a", interactive=True)
        try:
            self.assertTrue(entered.wait(2))
            second = queue.submit("same", 1, active, client="b", interactive=True)
            self.assertIs(first, second)
            queue.focus("a", [])
            self.assertTrue(queue.wanted("same"))
            queue.focus("b", [])
            self.assertFalse(queue.wanted("same"))
        finally:
            release.set()
        first.result(timeout=3)

    def test_cache_quota_retains_pinned_and_original_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            data = Path(temporary)
            cache = data / "preview-cache"
            cache.mkdir()
            original = data / "original.txt"
            original.write_text("keep")
            a, b = cache / ("a" * 64), cache / ("b" * 64)
            for folder in [a, b]:
                folder.mkdir()
                (folder / "poster.jpg").write_bytes(b"1" * 100)
            with pin(a):
                result = trim(data, limit=50, min_age=0)
                self.assertEqual(result["removed"], 1)
                self.assertTrue(a.is_dir())
                self.assertFalse(b.exists())
            self.assertEqual(original.read_text(), "keep")


if __name__ == "__main__":
    unittest.main()

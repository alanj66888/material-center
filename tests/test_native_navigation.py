"""导航身份与目录搜索不依赖桌面控件，也不访问素材原文件。"""

from dataclasses import replace
import unittest

from desktop.native_folders import FOLDER_SEARCH_LIMIT, search_folders
from desktop.native_filters import AssetFilters
from desktop.native_navigation import MEDIA_VIEWS, BrowseHistory, BrowseState, HISTORY_LIMIT, SmartFolder, restore_smart_folders


class NavigationTest(unittest.TestCase):
    def test_history_remembers_position_then_discards_forward_branch(self):
        history = BrowseHistory()
        first = BrowseState(search="风景", top=120, selected=((17, "素材/一.jpg"),))
        second = BrowseState(mode="favorite")
        history.visit(first)
        history.visit(second)
        self.assertEqual(history.go(-1), first)
        self.assertTrue(history.can_go(1))
        updated = replace(first, top=180)
        history.update(updated)
        history.visit(BrowseState(search="海岸"))
        self.assertFalse(history.can_go(1))
        self.assertEqual(history.go(-1).top, 180)
        for n in range(100):
            history.visit(BrowseState(search=str(n)))
        self.assertEqual(len(history.entries), HISTORY_LIMIT)

    def test_history_resolves_source_path_instead_of_reused_database_id(self):
        state = BrowseState(mode="folder", source="NAS/项目甲", folder="原始/已移除")
        summary = {
            "roots": [
                {"id": 7, "path": "NAS/项目乙"},
                {"id": 19, "path": "NAS/项目甲"},
            ],
            "directories": [{"root": 19, "folder": "原始"}],
            "tags": [],
        }
        self.assertEqual(state.scope(summary), ("folder", 19, "原始"))
        self.assertIsNone(state.scope(summary, exact=True))
        summary["roots"].pop()
        self.assertEqual(state.scope(summary), ("all", None, ""))
        self.assertIsNone(state.scope(summary, exact=True))

    def test_smart_folder_names_and_queries_round_trip_without_viewport_data(self):
        rule = BrowseState(mode="folder", source="NAS/项目", folder="交付", search="已审", filters=AssetFilters(("mov",)))
        folder = SmartFolder("rule-1", "筛选成片", rule)
        duplicate = SmartFolder("rule-2", folder.name, replace(rule, search="采访"))
        data = [folder.save(), duplicate.save(), {"Name": "损坏记录"}]
        self.assertEqual(restore_smart_folders(data, {"all"}, {"modified"}), {folder.id: folder})
        self.assertNotIn("Top", data[0]["Rule"])
        history = BrowseHistory()
        history.visit(rule)
        saved_view = replace(rule, smart_id=folder.id)
        history.visit(saved_view)
        self.assertEqual(history.current, saved_view)
        self.assertEqual(history.go(-1), rule)

    def test_media_views_round_trip_through_history_and_smart_folders(self):
        summary = {"roots": [], "directories": [], "tags": []}
        history = BrowseHistory()
        definitions = {}
        for mode, label in MEDIA_VIEWS.items():
            state = BrowseState(mode=mode)
            self.assertTrue(state.has_filter)
            history.visit(state)
            definitions[mode] = SmartFolder(mode, label, state)
        self.assertEqual(history.go(-1).scope(summary), ("image", None, ""))
        self.assertEqual(history.go(1).scope(summary), ("audio", None, ""))
        saved = [folder.save() for folder in definitions.values()]
        self.assertEqual(restore_smart_folders(saved, {"all"}, {"modified"}), definitions)

    def test_folder_search_keeps_ancestors_current_context_and_bounds_results(self):
        roots = [{"id": 1, "path": "NAS/项目"}, {"id": 2, "path": "NAS/其他"}]
        directories = [
            {"root": 1, "folder": path}
            for path in (".", "来源", "来源/视频", "未匹配", "未匹配/当前")
        ]
        matches = search_folders(
            roots, directories, "视频", ("folder", 1, "未匹配/当前")
        )
        self.assertEqual(matches.count, 1)
        self.assertEqual([root["id"] for root in matches.roots], [1])
        self.assertEqual(
            {row["folder"] for row in matches.directories},
            {".", "来源", "来源/视频", "未匹配", "未匹配/当前"},
        )
        self.assertIn((1, "来源"), matches.expanded)
        many = [{"root": 1, "folder": f"视频{n}"} for n in range(500)]
        matches = search_folders(roots, many, "视频", ("all", None, ""))
        self.assertEqual(matches.count, 500)
        self.assertEqual(len(matches.directories), FOLDER_SEARCH_LIMIT)

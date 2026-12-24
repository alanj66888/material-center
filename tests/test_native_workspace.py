"""验证当前素材库的探测在网络请求较慢时仍能被调度。"""

import json
from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
import unittest
from unittest.mock import patch

from desktop.native_navigation import BrowseState
from desktop.native_filters import AssetFilters, parse_extensions, parse_size
from desktop.native_workspace import RootAvailability, restore_browse_position, save_browse_position


class RootAvailabilityTest(unittest.TestCase):
    def test_active_root_checks_on_a_shorter_interval(self):
        focused, other = {"id": 1, "path": "项目甲"}, {"id": 2, "path": "项目乙"}
        a, b = (1, "项目甲"), (2, "项目乙")
        monitor = RootAvailability(lambda: None)
        monitor.update([focused, other])
        monitor.focus(focused)
        for available, active_due, background_due in ((True, 102, 112), (False, 100.75, 105)):
            with self.subTest(available=available):
                monitor.results.put((a, None, available))
                monitor.results.put((b, None, available))
                with patch("desktop.native_workspace.time.monotonic", return_value=100):
                    self.assertTrue(monitor.poll())
                self.assertEqual(monitor.states[a], [available, active_due])
                self.assertEqual(monitor.states[b], [available, background_due])
        monitor.update([other])
        self.assertIsNone(monitor.focused)

    def test_a_slow_background_queue_keeps_room_for_the_current_library(self):
        roots = [{"id": number, "path": f"素材库 {number}"} for number in range(10)]
        monitor = RootAvailability(lambda: None)
        monitor.update(roots)
        with patch("desktop.native_workspace.threading.Thread") as thread:
            monitor.start_due(now=100)
            self.assertEqual(thread.call_count, 7)
            self.assertNotIn((9, "素材库 9"), monitor.running)
            monitor.focus(roots[9])
            monitor.start_due(now=100)
            self.assertEqual(thread.call_count, 8)
            self.assertIn((9, "素材库 9"), monitor.running)


class WorkspacePositionTest(unittest.TestCase):
    def test_saved_asset_identities_are_rebased_to_the_same_share(self):
        old = Path.cwd() / "上次挂载"
        new = Path.cwd() / "当前挂载"
        anchor, selected = str(old / "交付" / "片头.mov"), str(old / "交付" / "预告.mov")
        original = BrowseState(
            mode="folder", source=str(old), folder="交付", search="片头",
            kind="video", top=321, top_path=anchor, top_id=13, selected=((17, selected),),
            active=(17, selected), active_index=322,
            filters=AssetFilters(("mov",), 1, 2**30, date(2025, 5, 1), date(2025, 5, 3)),
        )
        root = {"path": str(new), "id": 81, "smb_address": "smb://nas/共享"}
        prefs = {
            "scope": {"mode": "folder", "source": str(old), "folder": "交付", "smb_address": root["smb_address"]},
            "browse_position": json.loads(json.dumps(save_browse_position(original))),
        }
        current = BrowseState(mode="folder", source=str(new), folder="交付")
        restored = restore_browse_position(prefs, current, root, {"all", "video"})
        self.assertEqual((restored.top, restored.top_id, restored.top_path), (321, 13, str(new / "交付" / "片头.mov")))
        self.assertEqual(restored.selected, ((17, str(new / "交付" / "预告.mov")),))
        self.assertEqual(restored.active, restored.selected[0])
        self.assertEqual((restored.search, restored.kind), ("片头", "video"))
        self.assertEqual(restored.filters, original.filters)
        other = {**root, "smb_address": "smb://nas/另一个共享"}
        self.assertIs(restore_browse_position(prefs, current, other, {"all", "video"}), current)

    def test_invalid_saved_rows_do_not_restore_an_unrelated_asset(self):
        base = Path.cwd() / "素材库"
        root = {"path": str(base), "id": 81}
        current = BrowseState(mode="folder", source=str(base), folder="交付")
        invalid = [17, str(base / ".." / "另外的文件.mov")]
        prefs = {
            "scope": {"mode": "folder", "source": str(base), "folder": "交付"},
            "browse_position": {
                "top": 2**50, "kind": ["video"], "anchor": invalid,
                "selected": [invalid, [True, str(base / "替身.mov")]], "active": invalid,
            },
        }
        restored = restore_browse_position(prefs, current, root, {"all", "video"})
        self.assertEqual(restored, current)

    def test_advanced_filter_input_and_restored_bounds(self):
        self.assertEqual(parse_extensions(" .JPG、png PNG , h+ "), ("h+", "jpg", "png"))
        self.assertEqual(parse_size("0.000001", ROUND_CEILING), 2)
        self.assertEqual(parse_size("0.000001", ROUND_FLOOR), 1)
        self.assertFalse(AssetFilters.restore({"MinSize": 9, "MaxSize": 1}))
        self.assertFalse(AssetFilters.restore({"Extensions": ["jpg"]}))

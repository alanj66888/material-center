import errno
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import tag_notifications


class MacNotificationSimulation(unittest.TestCase):
    def setUp(self):
        self.folder = Path("tags-v1")
        self.events = self.folder / "events"
        self.stop = threading.Event()
        self.notify = Mock()
        self.queue = Mock()
        self.native = SimpleNamespace(
            kqueue=Mock(return_value=self.queue),
            kevent=Mock(),
            KQ_FILTER_VNODE=-4,
            KQ_EV_ADD=1,
            KQ_EV_CLEAR=32,
            KQ_EV_EOF=32768,
            KQ_EV_ERROR=16384,
            KQ_NOTE_DELETE=1,
            KQ_NOTE_WRITE=2,
            KQ_NOTE_EXTEND=4,
            KQ_NOTE_ATTRIB=8,
            KQ_NOTE_LINK=16,
            KQ_NOTE_RENAME=32,
            KQ_NOTE_REVOKE=64,
        )
        self.files = Mock(
            O_EVTONLY=1, O_DIRECTORY=2, O_NOFOLLOW=4, path=os.path
        )
        self.files.open.return_value = 31

    def run_watcher(self):
        with (
            patch.object(tag_notifications, "select", self.native),
            patch.object(tag_notifications, "os", self.files),
        ):
            tag_notifications.watch_macos(self.folder, self.stop, self.notify)

    def test_first_event_directory_reopens_watcher_from_parent(self):
        self.files.open.side_effect = [FileNotFoundError(), 31]
        self.files.stat.return_value = SimpleNamespace(st_mode=stat.S_IFDIR)
        self.queue.control.side_effect = [
            [],
            [SimpleNamespace(flags=0, fflags=self.native.KQ_NOTE_WRITE)],
        ]
        self.run_watcher()
        self.assertEqual(
            [call.args[0] for call in self.files.open.call_args_list],
            [self.events, self.folder],
        )
        self.files.stat.assert_called_once_with(self.events, follow_symlinks=False)
        self.notify.assert_called_once()
        self.queue.close.assert_called_once()
        self.files.close.assert_called_once_with(31)

    def test_parent_watch_promotes_after_a_missed_directory_creation(self):
        self.files.open.side_effect = [FileNotFoundError(), 31]
        self.files.stat.return_value = SimpleNamespace(st_mode=stat.S_IFDIR)
        self.queue.control.side_effect = [[], []]
        clock = SimpleNamespace(monotonic=Mock(side_effect=[0, 2, 2]))
        with patch.object(tag_notifications, "time", clock):
            self.run_watcher()
        self.files.stat.assert_called_once_with(self.events, follow_symlinks=False)
        self.files.close.assert_called_once_with(31)

    def test_smb_child_rename_wakes_sync_and_revoked_mount_releases_handle(self):
        identity = SimpleNamespace(st_dev=2, st_ino=100)
        self.files.fstat.return_value = self.files.stat.return_value = identity
        self.queue.control.side_effect = [
            [],
            [SimpleNamespace(flags=0, fflags=self.native.KQ_NOTE_RENAME)],
            [SimpleNamespace(flags=0, fflags=self.native.KQ_NOTE_REVOKE)],
        ]
        with self.assertRaises(OSError) as failure:
            self.run_watcher()
        self.assertEqual(failure.exception.errno, errno.ENXIO)
        self.assertEqual(self.notify.call_count, 3)
        self.files.open.assert_called_once_with(self.events, 7)
        self.queue.close.assert_called_once()
        self.files.close.assert_called_once_with(31)

    def test_replaced_event_directory_releases_stale_handle(self):
        self.files.fstat.return_value = SimpleNamespace(st_dev=2, st_ino=100)
        self.files.stat.return_value = SimpleNamespace(st_dev=2, st_ino=200)
        self.queue.control.side_effect = [
            [],
            [SimpleNamespace(flags=0, fflags=self.native.KQ_NOTE_RENAME)],
        ]
        self.run_watcher()
        self.notify.assert_called_once()
        self.queue.close.assert_called_once()
        self.files.close.assert_called_once_with(31)


@unittest.skipUnless(sys.platform == "win32", "需要 Windows 的目录通知")
class WindowsNotificationIntegration(unittest.TestCase):
    def test_watcher_only_wakes_for_tags_and_allows_root_rename(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "素材"
            tags = root / ".material-center" / "tags-v1"
            tags.mkdir(parents=True)
            stop, notify = threading.Event(), threading.Event()
            watcher = threading.Thread(target=tag_notifications.watch_windows, args=(tags, stop, notify.set), daemon=True)
            watcher.start()
            try:
                self.assertTrue(notify.wait(2), "需要真实目录监听注册完成")
                notify.clear()
                (root / "普通素材.txt").touch()
                self.assertFalse(notify.wait(0.2), "普通文件不触发标签同步")
                moved = root.rename(root.with_name("暂时断开"))
                moved.rename(root)
                events = tags / "events"
                events.mkdir()
                self.assertTrue(notify.wait(2), "根目录改名恢复后仍能收到目录变更")
                notify.clear()
                (events / "标签.json").touch()
                self.assertTrue(notify.wait(2), "后续发布的标签记录也应唤醒同步")
            finally:
                stop.set()
                watcher.join(3)
            self.assertFalse(watcher.is_alive(), "停止监听应释放 Windows 目录句柄")


@unittest.skipUnless(sys.platform == "darwin", "需要 macOS 的目录通知")
class MacNotificationIntegration(unittest.TestCase):
    def test_native_watch_wakes_for_first_event_and_subsequent_publishes(self):
        with tempfile.TemporaryDirectory() as directory:
            tags = Path(directory) / "tags-v1"
            tags.mkdir()
            events = tags / "events"
            notifications = tag_notifications.TagNotifications()
            try:
                cursor = notifications.cursor()
                self.assertTrue(notifications.update([tags]))
                self.assert_wakes(notifications, cursor)

                cursor = notifications.cursor()
                events.mkdir()
                self.assert_wakes(notifications, cursor)

                # 子目录上的原子发布应唤醒同步，父目录的直接监听收不到它。
                cursor = notifications.cursor()
                temporary = events / ".pending"
                temporary.write_text("{}", encoding="utf-8")
                temporary.replace(events / "published.json")
                self.assert_wakes(notifications, cursor)
            finally:
                notifications.close()

    def assert_wakes(self, notifications, cursor):
        self.assertTrue(notifications.wait(cursor, timeout=3))
        self.assertGreater(notifications.cursor(), cursor)


if __name__ == "__main__":
    unittest.main()

"""验证 SMB 地址与本机素材索引的重连边界。"""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import server
from desktop.native_backend import LocalService
from desktop.native_smb import mounted_folder, smb_address
from desktop.native_workspace import startup_scope


class NativeSMBTests(unittest.TestCase):
    def test_addresses_are_normalized_and_credentials_stay_out(self):
        address = smb_address("SMB://NAS.LOCAL:445/素材 2026/交付")
        self.assertEqual(address.url, "smb://nas.local/%E7%B4%A0%E6%9D%90%202026/%E4%BA%A4%E4%BB%98")
        self.assertEqual(address.volume.parts, ("素材 2026",))
        self.assertEqual(smb_address("smb://user:pw@nas.local/素材 2026/交付", system=True), address)
        for value in (
            "smb://user:pw@nas.local/素材",
            "smb://nas.local/",
            "smb://nas.local/素材/%2e%2e",
            "smb://nas.local/素材/a%2fb",
            "smb://nas.local/素材/a%5cb",
            "smb://nas.local/素材/%00",
            "smb://nas.local/素材?other=1",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                smb_address(value)

    def test_mounted_folder_stays_within_the_selected_share(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "SMB"
            directory = root / "项目"
            directory.mkdir(parents=True)
            self.assertEqual(mounted_folder(root, ("项目",)), str(directory.resolve()))
            with self.assertRaises(ValueError):
                mounted_folder(root, ("..",))

    def test_startup_uses_saved_share_after_mount_path_changes(self):
        address = "smb://nas.local/project"
        summary = {
            "roots": [
                {"id": 1, "path": "/Volumes/项目", "smb_address": None},
                {"id": 2, "path": "/Volumes/项目-1", "smb_address": address},
            ],
            "directories": [{"root": 2, "folder": "交付"}],
        }
        scope, recursive = startup_scope(
            {"scope": {"mode": "folder", "source": "/Volumes/项目", "folder": "交付",
                       "smb_address": address}, "include_children": True},
            summary,
        )
        self.assertEqual(scope, ("folder", 2, "交付"))
        self.assertTrue(recursive)

    def test_conflicting_mount_path_keeps_both_local_indexes(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(server, "DATA", Path(temporary) / "index"):
            server.initialize()
            old, target = Path(temporary) / "原挂载", Path(temporary) / "已索引的挂载"
            address = smb_address("smb://nas.local/project")
            for folder in (old, target):
                folder.mkdir()
                (folder / "素材.txt").write_text("素材", encoding="utf-8")
                with patch("desktop.native_smb.require_saved_share"):
                    server.scan(folder, smb=(address, address) if folder == old else None)
            old, target = str(old.resolve()), str(target.resolve())
            service = LocalService.__new__(LocalService)
            service.backend = server
            with server.db() as connection:
                root = dict(connection.execute("SELECT * FROM roots WHERE path=?", (old,)).fetchone())
                before = [tuple(row) for row in connection.execute("SELECT id,path,root FROM files ORDER BY id")]
            with patch("desktop.native_smb.require_saved_share"), self.assertRaisesRegex(ValueError, "其他素材库"):
                service.rebind_smb(root, target, address)
            with server.db() as connection:
                self.assertEqual(
                    [tuple(row) for row in connection.execute("SELECT id,path,root FROM files ORDER BY id")],
                    before,
                )
                self.assertEqual(
                    connection.execute("SELECT path FROM roots WHERE id=?", (root["id"],)).fetchone()[0],
                    old,
                )

    def test_tags_only_see_published_mount_identity_and_assets_together(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source = base / "挂载"
            source.mkdir()
            (source / "素材.txt").write_text("素材", encoding="utf-8")
            address = smb_address("smb://nas.local/Team")
            location = smb_address("smb://nas.local/实际共享")
            with patch.object(server, "DATA", base / "index"), patch("desktop.native_smb.require_saved_share") as verify:
                server.initialize()
                verify.side_effect = [None, ValueError("挂载位置已变化")]
                with patch.object(server.TAG_NOTIFICATIONS, "notify") as notify:
                    with self.assertRaisesRegex(ValueError, "挂载位置"):
                        server.scan(source, smb=(address, location))
                    notify.assert_not_called()
                    with server.db() as connection:
                        self.assertEqual(connection.execute("SELECT COUNT(*) FROM roots").fetchone()[0], 0)

                def read_committed():
                    with server.db() as connection:
                        root = connection.execute("SELECT * FROM roots").fetchone()
                        self.assertEqual((root["smb_address"], root["smb_location"]), (address.url, location.url))
                        self.assertEqual(connection.execute("SELECT root FROM files").fetchone()[0], root["id"])

                verify.side_effect = None
                with patch.object(server.TAG_NOTIFICATIONS, "notify", side_effect=read_committed) as notify:
                    self.assertEqual(server.scan(source, smb=(address, location)), 1)
                    notify.assert_called_once()

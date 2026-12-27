import json
from pathlib import Path

from PIL import Image

from desktop.native_workspace import Workspace
from desktop.winui_service import Bridge


def test_swiftui_workspace_preserves_legacy_library_and_uses_shared_edits(tmp_path):
    data = tmp_path / "索引"
    original = tmp_path / "素材库"
    folder = original / "拍摄"
    folder.mkdir(parents=True)
    path = folder / "画面.png"
    Image.new("RGB", (96, 64), "blue").save(path)
    bridge = Bridge(data, workspace_name="swiftui")
    try:
        service = bridge.service
        service.backend.scan(original)
        snapshot = bridge.dispatch("catalog", {})
        root = snapshot["roots"][0]["id"]
        scope = {"mode": "folder", "source": str(original), "folder": "拍摄"}
        browse = {"search": "画面", "kind": "image", "filters": {"Rating": "3+"}, "top": 17}
        legacy = {
            "last_library": str(original), "scope": scope, "browse_position": browse,
            "library_tabs": [{"scope": scope, "browse_position": browse, "include_children": True}],
            "pinned_folders": [{"Source": str(original), "Folder": "拍摄"}],
            "smart_folders": [{"Id": "saved", "Name": "最近拍摄", "Rule": {"Mode": "folder", "Source": str(original),
                              "Folder": "拍摄", "Recursive": True, "Filters": {"Colors": "blue"}}}],
            "background_thumbnails": False, "organizer_model": "fixture", "organizer_limit": 0,
        }
        previous = Workspace(data)
        previous.write(legacy)

        workspace = bridge.dispatch("workspace", {})
        tab = workspace["tabs"][0]
        assert workspace["active"] == tab["id"] and workspace["lastRoot"] == root
        assert tab["first"] == 17 and tab["route"]["search"] == "画面" and tab["route"]["filters"]["rating"] == "3+"
        assert workspace["pinned"][0]["route"]["folder"] == "拍摄"
        assert workspace["smart"][0]["route"]["filters"]["colors"] == ["blue"]
        assert workspace["preferences"]["backgroundThumbnails"] is False and workspace["preferences"]["budget"] == 0
        assert bridge.dispatch("workspace", {"state": workspace}) == {"ok": True}
        assert (data / "swiftui-workspace.json").exists() and previous.read() == legacy

        request = {"root": str(root), "recursive": "1", "snapshot": "browse", "poster_keys": True}
        asset = bridge.dispatch("items", dict(request))["files"][0]
        assert Path(asset["path"]) == path and asset["poster_cache_key"]
        poster = bridge.dispatch("poster", {"id": asset["id"], "path": asset["path"], "grid": True})
        assert Path(poster["path"]).is_file()
        bridge.dispatch("action", {"action": "rating", "ids": [asset["id"]], "rating": 4})
        result = bridge.dispatch("items", {**request, "rating": "4+"})
        assert result["total"] == 1 and result["files"][0]["rating"] == 4
        assert json.loads((data / "swiftui-workspace.json").read_text(encoding="utf-8")) == workspace
    finally:
        bridge.close()

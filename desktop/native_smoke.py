"""用隔离的临时素材库验证原生窗口和本地服务。"""

import json
import os
import shutil
import sqlite3
import threading
import time
import traceback
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import date
from pathlib import Path

import wx
import wx.dataview as dv
import library_features
from desktop import native_gallery
from desktop.native_catalog import CHUNK, MAX_CHUNKS
from desktop.native_hover import poster_key
from desktop.native_selection import rectangle_indices
from desktop.native_information import card_lines, information_key


def mouse(widget, event_type, position, *, down=False, additive=False):
    event = wx.MouseEvent(event_type.typeId)
    event.SetEventObject(widget)
    event.SetPosition(wx.Point(*position))
    event.SetLeftDown(down)
    event.SetControlDown(additive)
    event.SetMetaDown(additive)
    widget.GetEventHandler().ProcessEvent(event)


def drag_sash(splitter, position):
    for event_type in (
        wx.EVT_SPLITTER_SASH_POS_CHANGING,
        wx.EVT_SPLITTER_SASH_POS_CHANGED,
    ):
        event = wx.SplitterEvent(event_type.typeId, splitter)
        event.SetEventObject(splitter)
        event.SetSashPosition(position)
        splitter.GetEventHandler().ProcessEvent(event)
        position = event.GetSashPosition()
        splitter.SetSashPosition(position)


def side_width(splitter, right=False):
    pixels = splitter.GetSashPosition()
    if right:
        pixels = splitter.GetClientSize().width - splitter.GetSashSize() - pixels
    return splitter.ToDIP(pixels)


def verify_marquee(window):
    gallery = window.gallery
    a, b, c = (gallery.rect(i) for i in range(3))
    assert gallery.columns >= 2
    margin = max(2, gallery.gap // 3)
    start = (b.GetRight() + margin, b.GetBottom() + margin)
    end = (a.x + margin, a.y + margin)
    assert gallery.hit(wx.Point(*start)) < 0
    mouse(gallery, wx.EVT_LEFT_DOWN, start, down=True)
    mouse(gallery, wx.EVT_MOTION, end, down=True)
    assert gallery.marquee_box() and gallery.marquee.started
    mouse(gallery, wx.EVT_LEFT_UP, end)
    assert gallery.marquee is None and not gallery.HasCapture()
    assert window.files.positions() == {0, 1}, window.files.positions()
    start = (c.x - margin, c.y - margin)
    end = (c.x + margin + 3, c.y + margin + 3)
    mouse(gallery, wx.EVT_LEFT_DOWN, start, down=True, additive=True)
    mouse(gallery, wx.EVT_MOTION, end, down=True, additive=True)
    mouse(gallery, wx.EVT_LEFT_UP, end, additive=True)
    assert window.files.positions() == {0, 1, 2}
    # 从空隙起拖，拖到下边沿；取消后应保留原来的多选。
    edge = (a.x + 14, gallery.GetClientSize().height + gallery.FromDIP(12))
    start = (a.x - margin, a.y - margin)
    mouse(gallery, wx.EVT_LEFT_DOWN, start, down=True)
    mouse(gallery, wx.EVT_MOTION, edge, down=True)
    old = gallery.scroll_top()
    gallery.scroll_marquee()
    assert gallery.scroll_top() > old
    escape = wx.KeyEvent(wx.EVT_KEY_DOWN.typeId)
    escape.SetKeyCode(wx.WXK_ESCAPE)
    gallery.GetEventHandler().ProcessEvent(escape)
    assert gallery.marquee is None and not gallery.HasCapture()
    assert window.files.positions() == {0, 1, 2}
    gallery.ensure_visible(0)
    drag = gallery.drag
    picked = []
    gallery.drag = lambda index, parent: picked.append(index)
    try:
        area = gallery.rect(0)
        start = (area.x + 10, max(0, area.y) + 10)
        mouse(gallery, wx.EVT_LEFT_DOWN, start, down=True)
        mouse(
            gallery,
            wx.EVT_MOTION,
            (start[0] + gallery.FromDIP(14), start[1]),
            down=True,
        )
        assert picked == [0] and gallery.marquee is None
    finally:
        gallery.drag = drag


def select_tree_row(window, row):
    item = window.tree.item(row)
    window.tree.Select(item)
    event = dv.DataViewEvent(dv.wxEVT_DATAVIEW_SELECTION_CHANGED, window.tree, item)
    window.tree.GetEventHandler().ProcessEvent(event)


def run_pin_command(window, scope, label):
    menu = window.make_folder_menu(scope)
    try:
        item = next(item for item in menu.GetMenuItems() if item.GetItemLabelText() == label)
        assert menu.ProcessEvent(wx.CommandEvent(wx.EVT_MENU.typeId, item.GetId()))
    finally:
        menu.Destroy()


def install(window, result_path):
    if mode := os.environ.get("SUCAIYU_SMOKE_ORGANIZER"):
        install_organizer(window, result_path, mode)
        return
    if os.environ.get("SUCAIYU_SMOKE_PROGRESSIVE"):
        install_progressive_playback(window, result_path)
        return
    if mode := os.environ.get("SUCAIYU_SMOKE_THUMBNAIL_CACHE"):
        install_thumbnail_cache(window, result_path, mode)
        return
    if os.environ.get("SUCAIYU_SMOKE_SYSTEM_DROP"):
        install_system_drop(window, result_path)
        return
    if os.environ.get("SUCAIYU_SMOKE_DRAG_DROP"):
        install_drag_drop(window, result_path)
        return
    if mode := os.environ.get("SUCAIYU_SMOKE_SMB_CONNECT"):
        install_smb_connect(window, result_path, mode)
        return
    if opened := os.environ.get("SUCAIYU_SMOKE_SOURCE_WATCH"):
        install_source_watch(window, result_path, opened)
        return
    if parent := os.environ.get("SUCAIYU_SMOKE_NAVIGATION"):
        install_navigation(window, result_path, Path(parent))
        return
    if os.environ.get("SUCAIYU_SMOKE_EDITING"):
        install_editing(window, result_path)
        return
    if os.environ.get("SUCAIYU_SMOKE_INFORMATION"):
        install_information(window, result_path)
        return
    if os.environ.get("SUCAIYU_SMOKE_CONTINUOUS"):
        install_continuous(window, result_path)
        return
    if mode := os.environ.get("SUCAIYU_SMOKE_RESUME_VIEW"):
        install_resume_view(window, result_path, mode)
        return
    if mode := os.environ.get("SUCAIYU_SMOKE_FILTERS"):
        install_advanced_filters(window, result_path, mode)
        return
    if mode := os.environ.get("SUCAIYU_SMOKE_SMART_FOLDERS"):
        install_smart_folders(window, result_path, mode)
        return
    if mode := os.environ.get("SUCAIYU_SMOKE_WORKSPACE"):
        install_workspace(window, result_path, mode)
        return
    from PIL import Image

    started = time.perf_counter()
    timings = {}
    phase = "start"
    phase_started = started
    media = os.environ.get("SUCAIYU_SMOKE_PLAYBACK")
    first_hover = None
    gallery_anchor = None
    cached_covers = ()
    cross_page = []
    retained_scroll = None
    video_bounds = None
    video_position = None
    thumb_calls = Counter()
    cache_limit = native_gallery.BITMAP_LIMIT
    window.scan_source = result_path.parent / "冒烟素材"
    window.scan_source.mkdir()
    # 复用真实共享协议，用本地目录模拟操作系统已挂载的 NAS。
    is_network_root = library_features.is_network_root
    library_features.is_network_root = lambda path: (
        path == str(window.scan_source.resolve()) or is_network_root(path)
    )
    Image.new("RGB", (640, 400), "#39797b").save(window.scan_source / "样张.jpg")
    for index in range(160):
        if index >= 150:
            Image.new("RGB", (200, 124), "#8ba99b").save(
                window.scan_source / f"清单{index:03}.jpg"
            )
        else:
            (window.scan_source / f"清单{index:03}.txt").write_text(
                "素材", encoding="utf-8"
            )
    (window.scan_source / "子目录").mkdir()
    (window.scan_source / "子目录" / "目录说明.txt").write_text(
        "目录", encoding="utf-8"
    )
    timer = wx.Timer(window)

    def advance(next_phase):
        nonlocal phase, phase_started
        now = time.perf_counter()
        timings[phase] = round((now - phase_started) * 1000, 1)
        phase = next_phase
        phase_started = now

    def finish(error=None):
        timer.Stop()
        result_path.write_text(
            json.dumps(
                {
                    "ok": error is None,
                    "phase": phase,
                    "error": str(error) if error else None,
                    "timings_ms": timings,
                    "platform": wx.Platform,
                    "pid": os.getpid(),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        window.Close()

    def step(event):
        nonlocal \
            first_hover, \
            gallery_anchor, \
            cached_covers, \
            retained_scroll, \
            video_bounds, \
            video_position
        try:
            assert time.perf_counter() - phase_started < 25, (
                window.quick_preview.playback.view.note.GetLabel()
                if window.quick_preview and window.quick_preview.playback.row
                else window.GetStatusBar().GetStatusText()
            )
            if (
                phase == "start"
                and window.summary
                and window.current_page
                and not window.loading_catalog
            ):
                assert window.summary["total"] == 0
                assert window.files.IsVirtual()
                assert not window.edit.IsEnabled()
                assert window.empty_connect.IsShownOnScreen()
                assert not window.files.IsShownOnScreen()
                # 缩小测试用的闲置缓存，让普通分辨率也能覆盖首屏超出上限的情况。
                native_gallery.BITMAP_LIMIT = 2
                thumbnail = window.service.thumbnail

                def counted(row, **options):
                    thumb_calls[row["id"]] += 1
                    return thumbnail(row, **options)

                window.service.thumbnail = counted
                window.Maximize()
                window.scan_path(str(window.scan_source))
                advance("scan")
            elif (
                phase == "scan"
                and window.summary["total"] == 162
                and len(window.files.rows) == 162
                and not window.scan_id
                and window.summary["roots"][0]["shared_tags"]
            ):
                assert window.files.GetItemCount() == 162
                assert window.gallery.IsShownOnScreen()
                assert not window.files.IsShownOnScreen()
                assert 0 < len(window.gallery.visible()) <= len(window.files.rows)
                assert not window.empty_connect.IsShownOnScreen()
                assert window.zoom.IsShownOnScreen()
                advance("maximized_gallery")
            elif phase == "maximized_gallery":
                visible_images = [
                    row
                    for i in window.gallery.visible()
                    if (row := window.gallery.rows.get(i)) and row["kind"] == "image"
                ]
                assert len(visible_images) > 2
                assert max(thumb_calls.values(), default=0) <= 1, (
                    "最大化后仍在屏幕上的缩略图被重复请求"
                )
                if not all(
                    window.gallery.bitmaps.get(poster_key(row))
                    for row in visible_images
                ):
                    return
                assert not window.gallery.loading
                cached_covers = tuple(poster_key(row) for row in visible_images)
                window.Maximize(False)
                advance("prepare_scroll_anchor")
            elif (
                phase == "prepare_scroll_anchor"
                and time.perf_counter() - phase_started >= 0.2
            ):
                window.gallery.ensure_visible(120)
                gallery_anchor = next(iter(window.gallery.visible()))
                assert gallery_anchor > 0
                window.Maximize()
                advance("maximize_scroll_anchor")
            elif (
                phase == "maximize_scroll_anchor"
                and time.perf_counter() - phase_started >= 0.2
            ):
                assert gallery_anchor in window.gallery.visible()
                window.Maximize(False)
                advance("restore_scroll_anchor")
            elif (
                phase == "restore_scroll_anchor"
                and time.perf_counter() - phase_started >= 0.2
            ):
                assert next(iter(window.gallery.visible())) == gallery_anchor
                window.gallery.ensure_visible(0)
                advance("restore_visible_covers")
            elif phase == "restore_visible_covers" and all(
                window.gallery.bitmaps.get(key)
                for key in cached_covers
                if key
                in {
                    poster_key(row)
                    for i in window.gallery.visible()
                    if (row := window.gallery.rows.get(i))
                }
            ):
                assert max(thumb_calls.values(), default=0) <= 1
                native_gallery.BITMAP_LIMIT = cache_limit
                root = next(iter(window.root_items.values()))
                window.tree.Expand(window.tree.item(root))
                assert len(window.tree.model.children_of(root)) == 1
                window.gallery.ensure_visible(159)
                assert 159 in window.gallery.visible()
                window.gallery.ensure_visible(0)
                verify_marquee(window)
                window.gallery.choose(0)
                window.gallery.choose(1, extend=True)
                assert window.files.positions() == {0, 1}
                window.open_index(0)
                assert window.quick_preview.IsShown()
                window.move_quick_preview(1)
                assert window.quick_preview.asset == window.files.rows.get(1)
                assert window.selected == window.files.rows.get(0)
                assert len(window.chosen.rows) == 2
                window.quick_preview.Close()
                window.gallery_select({0, 1}, 1)
                window.toggle_view()
                assert window.files.IsShownOnScreen()
                assert window.files.positions() == {0, 1}
                window.toggle_view()
                window.add_tags(
                    [window.files.rows.get(i)["id"] for i in (0, 1)], "批次，精选"
                )
                advance("batch")
            elif (
                phase == "batch"
                and not window.loading_catalog
                and all(
                    {"批次", "精选"}
                    <= set(window.files.rows.get(i)["tags"].split(", "))
                    for i in (0, 1)
                )
            ):
                assert window.files.positions() == {0, 1}
                window.gallery.ensure_visible(160)
                advance("scroll_across_chunk")
            elif (
                phase == "scroll_across_chunk"
                and window.files.rows.get(160)
                and not window.loading_catalog
            ):
                assert 160 in window.gallery.visible()
                assert len(window.chosen.rows) == 2 and window.files.positions() == {
                    0,
                    1,
                }
                assert window.edit.IsEnabled()
                window.gallery.choose(160, toggle=True)
                assert len(window.chosen.rows) == 3 and window.files.positions() == {
                    0,
                    1,
                    160,
                }
                cross_page.extend(window.files.rows.get(index) for index in (159, 160))
                window.gallery.choose(159)
                window.gallery.choose(160, extend=True)
                advance("range_cross_page")
            elif phase == "range_cross_page" and not window.range_loading:
                assert set(window.chosen.rows) == {row["id"] for row in cross_page}
                assert window.files.positions() == {159, 160}
                assert "已选 2 项" in window.browse_text.GetLabel()
                window.toggle_view()
                assert window.files.IsShownOnScreen() and window.files.positions() == {
                    159,
                    160,
                }
                window.toggle_view()

                window.edit_tags()
                window.tag_editor.input.SetValue("跨页批次")
                window.tag_editor.save()
                advance("cross_page_tags")
            elif (
                phase == "cross_page_tags"
                and not window.loading_catalog
                and any(
                    "跨页批次" in row["tags"] for _, row in window.files.rows.indexed()
                )
            ):
                assert len(window.chosen.rows) == 2
                assert all(
                    "跨页批次" in row["tags"] for row in window.chosen.rows.values()
                )
                advance("open_page_boundary")
            elif (
                phase == "open_page_boundary"
                and window.files.rows.get(159)
                and not window.loading_catalog
            ):
                window.gallery.ensure_visible(159)
                retained_scroll = window.gallery.GetViewStart()
                window.open_index(159)
                assert window.quick_preview.following.IsEnabled()
                assert window.quick_preview.position.GetLabel() == "160 / 162"
                window.move_quick_preview(1)
                advance("preview_cross_page")
            elif phase == "preview_cross_page" and not (
                window.quick_reading or window.loading_catalog
            ):
                assert window.quick_preview.asset["id"] == cross_page[1]["id"]
                assert window.quick_preview.position.GetLabel() == "161 / 162"
                assert window.gallery.GetViewStart() == retained_scroll
                assert len(window.chosen.rows) == 2
                window.move_quick_preview(-1)
                advance("preview_return")
            elif phase == "preview_return" and not (
                window.quick_reading or window.loading_catalog
            ):
                assert window.quick_preview.asset["id"] == cross_page[0]["id"]
                window.quick_preview.Close()
                assert window.gallery.GetViewStart() == retained_scroll
                select_tree_row(window, window.trash_item)
                advance("trash_navigation")
            elif (
                phase == "trash_navigation"
                and window.trash_active
                and not window.trash.busy
            ):
                assert (
                    window.trash.IsShownOnScreen()
                    and not window.browse_area.IsShownOnScreen()
                )
                assert wx.GetTopLevelParent(window.trash) is window
                window.return_to_browse()
                advance("trash_return_browse")
            elif phase == "trash_return_browse" and not (
                window.trash_active or window.loading_catalog
            ):
                assert (
                    window.browse_area.IsShownOnScreen()
                    and not window.trash.IsShownOnScreen()
                )
                assert len(window.chosen.rows) == 2 and 159 in window.gallery.visible()
                window.select_all()
                advance("select_entire_scope")
            elif phase == "select_entire_scope" and not window.range_loading:
                assert len(window.chosen.rows) == 162
                window.search.SetValue("样张")
                advance("search")
            elif phase == "search" and len(window.files.rows) == 1:
                assert not window.chosen.rows
                row = window.files.rows.get(0)
                assert row["name"] == "样张.jpg"
                window.gallery.choose(0)
                advance("preview")
            elif (
                phase == "preview"
                and window.picture.GetBitmap().IsOk()
                and window.gallery.bitmaps.get(poster_key(window.selected))
            ):
                assert window.edit.IsEnabled()
                assert not window.picture.hint.IsShownOnScreen()
                row = window.selected
                assert row["name"] == "样张.jpg"
                window.show_selected_preview()
                assert window.quick_preview.picture.GetBitmap().IsOk()
                if window.quick_preview.picture.motion:
                    assert window.quick_preview.picture.clock.IsRunning()
                window.quick_preview.Close()
                commands = window.make_row_menu()
                try:
                    assert [item.GetId() for item in commands.GetMenuItems()] == [
                        window.command_ids[key]
                        for key in (
                            "quick",
                            "open",
                            "locate",
                            "reveal",
                            "rename",
                            "tags",
                            "favorite",
                            "copy",
                            "recycle",
                        )
                    ]
                finally:
                    commands.Destroy()
                # 通过原生菜单事件触发收藏，再验证服务和当前选择。
                window.ProcessEvent(
                    wx.CommandEvent(wx.EVT_MENU.typeId, window.command_ids["favorite"])
                )
                advance("favorite")
            elif (
                phase == "favorite" and window.selected and window.selected["favorite"]
            ):
                window.perform(
                    "update", id=window.selected["id"], base_tags="", tags="已审"
                )
                advance("tags")
            elif (
                phase == "tags"
                and window.selected
                and window.selected["tags"] == "已审"
            ):
                assert window.selected["name"] == "样张.jpg"
                events = (window.scan_source / library_features.META / "tags-v1").rglob(
                    "*.json"
                )
                assert any(path.name != "config.json" for path in events)
                asset = window.selected["id"]
                backend = window.service.backend

                def other_client():
                    # 独立索引代表第二个客户端，使用真实的 NAS 写入协议。
                    with (
                        backend.db() as source,
                        closing(sqlite3.connect(":memory:")) as replica,
                    ):
                        replica.row_factory = sqlite3.Row
                        backend.configure_catalog(replica)
                        source.backup(replica)
                        library_features.LibraryFeatures(replica).set_tags(
                            [(asset, ["同事标签"], None)], append=True
                        )

                window.actions.submit(
                    other_client, lambda result, error: finish(error) if error else None
                )
                advance("remote_tags")
            elif (
                phase == "remote_tags"
                and window.selected
                and "同事标签" in window.selected["tags"]
            ):
                assert set(window.selected["tags"].split(", ")) == {"已审", "同事标签"}
                window.perform("recycle", ids=[window.selected["id"]])
                advance("recycle")
            elif (
                phase == "recycle"
                and not window.files.rows
                and not (window.scan_source / "样张.jpg").exists()
            ):
                window.show_trash()
                advance("trash")
            elif phase == "trash" and window.trash.items.rows:
                assert window.trash.items.rows[0]["name"] == "样张.jpg"
                assert window.trash_item.count == 1 and window.trash_item.label == "回收站"
                assert wx.GetTopLevelParent(window.trash) is window
                assert not window.search.GetValue()
                window.search.SetValue("没有这份素材")
                window.search_changed()
                assert not window.trash.items.rows
                window.search.SetValue("样张")
                window.search_changed()
                assert len(window.trash.items.rows) == 1
                # 原位置存在同名文件，预览仍应读取回收站保存的那份。
                Image.new("RGB", (640, 400), "red").save(
                    window.scan_source / "样张.jpg"
                )
                window.trash.items.Select(0)
                advance("trash_inspector")
            elif (
                phase == "trash_inspector"
                and window.trash.inspect.picture.GetBitmap().IsOk()
            ):
                assert "样张.jpg" in window.trash.inspect.origin.GetLabel()
                assert window.trash.inspect.image.GetGreen(
                    0, 0
                ) > window.trash.inspect.image.GetRed(0, 0)
                window.trash.preview_selected()
                advance("trash_image")
            elif (
                phase == "trash_image"
                and window.trash.peek
                and window.trash.peek.picture.GetBitmap().IsOk()
            ):
                stored = window.trash.image
                assert stored.GetGreen(0, 0) > stored.GetRed(0, 0)
                assert not window.trash.peek.open_original.IsShown()
                window.trash.restore()
                advance("trash_conflict")
            elif (
                phase == "trash_conflict"
                and not window.trash.busy
                and "已还原 0" in window.trash.message.GetLabel()
            ):
                with Image.open(window.scan_source / "样张.jpg") as original:
                    assert original.getpixel((0, 0))[0] > original.getpixel((0, 0))[1]
                assert len(window.trash.items.rows) == 1
                (window.scan_source / "样张.jpg").unlink()
                window.trash.items.Select(0)
                window.trash.restore()
                advance("restore")
            elif phase == "restore" and (
                window.files.rows
                and not window.trash.items.rows
                and (window.scan_source / "样张.jpg").is_file()
            ):
                window.return_to_browse()
                assert window.search.GetValue() == "样张"
                assert set(window.files.rows.get(0)["tags"].split(", ")) == {
                    "已审",
                    "同事标签",
                }
                if media:
                    for sample in Path(media).iterdir():
                        shutil.copyfile(sample, window.scan_source / sample.name)
                    window.scan_path(str(window.scan_source))
                    window.search.ChangeValue("")
                    window.filter_changed()
                    advance("media_scan")
                else:
                    advance("done")
                    finish()
            elif (
                phase == "media_scan"
                and window.summary["total"] == 164
                and not window.scan_id
                and not window.loading_catalog
                and any(
                    row["kind"] == "video" for _, row in window.files.rows.indexed()
                )
            ):
                window.quick_preview.playback.view.volume.SetValue(0)
                index = next(
                    i
                    for i, row in window.files.rows.indexed()
                    if row["kind"] == "video"
                )
                window.gallery.ensure_visible(index)
                advance("hover_settle")
            elif (
                phase == "hover_settle"
                and not window.loading_catalog
                and time.perf_counter() - phase_started >= 0.15
            ):
                index = next(
                    i
                    for i, row in window.files.rows.indexed()
                    if row["kind"] == "video"
                )
                area = window.gallery.rect(index)
                window.gallery.scrub_at(wx.Point(area.x + 1, area.y + 8))
                advance("hover_start")
            elif (
                phase == "hover_start"
                and not window.loading_catalog
                and window.gallery.hover.sheet
            ):
                first_hover = window.gallery.hover.sheet[0].ConvertToImage().GetData()
                index = next(
                    i
                    for i, row in window.files.rows.indexed()
                    if row["kind"] == "video"
                )
                assert window.gallery.hover.key == poster_key(window.files.rows.get(index))
                area = window.gallery.rect(index)
                for part in (0.3, 0.65, 0.9):
                    window.gallery.scrub_at(
                        wx.Point(area.x + round(area.width * part), area.y + 8)
                    )
                advance("hover_end")
            elif (
                phase == "hover_end"
                and not window.loading_catalog
                and window.gallery.hover.sheet
                and window.gallery.hover.sheet[2] == 72
            ):
                assert (
                    first_hover
                    != window.gallery.hover.sheet[0].ConvertToImage().GetData()
                )
                assert len(window.gallery.hover.cache) == 2
                index = next(
                    i
                    for i, row in window.files.rows.indexed()
                    if row["kind"] == "video"
                )
                area = window.gallery.rect(index)
                window.gallery.scrub_at(wx.Point(area.x + 1, area.y + 8))
                assert (
                    window.gallery.hover.sheet[2] == 0
                    and not window.gallery.hover.pending
                )
                window.gallery.scrub_at(wx.Point(0, 0))
                assert (
                    not window.gallery.hover.sheet and window.gallery.hover.key is None
                )
                window.gallery_select({index}, index)
                assert (
                    window.inline.armed and window.inline.view.play_button.IsShownOnScreen()
                ), (
                    window.loading_catalog,
                    window.trash_active,
                    window.list_active,
                    window.inline.row,
                )
                assert not window.quick_preview.IsShown()
                window.inline.view.volume.SetValue(0)
                play = window.inline.view.play_button
                play.ProcessWindowEvent(
                    wx.CommandEvent(wx.EVT_BUTTON.typeId, play.GetId())
                )
                advance("inline_video")
            elif (
                phase in {"hover_start", "hover_end"}
                and not window.loading_catalog
                and not window.gallery.hover.sheet
                and not window.gallery.hover.pending
            ):
                index = next(
                    (
                        i
                        for i, row in window.files.rows.indexed()
                        if row["kind"] == "video"
                    ),
                    None,
                )
                if index is not None:
                    window.gallery.ensure_visible(index)
                    area = window.gallery.rect(index)
                    point = area.x + (
                        1 if phase == "hover_start" else round(area.width * 0.9)
                    )
                    window.gallery.scrub_at(wx.Point(point, area.y + 8))
            elif phase == "inline_video":
                if window.inline.ready and window.inline.last_position >= 200:
                    assert (
                        window.inline_stage.IsShownOnScreen()
                        and not window.picture.IsShown()
                    )
                    assert not window.quick_preview.IsShown()
                    window.inline.toggle()
                    advance("inline_pause")
            elif phase == "inline_pause" and not window.inline.player.playing():
                window.inline.view.seekbar.SetValue(550)
                window.inline.seek_action()
                advance("inline_seek")
            elif (
                phase == "inline_seek"
                and 2000 <= window.inline.player.position() <= 2450
            ):
                window.open_index(window.list_active)
                assert window.inline.player is None and window.quick_preview.IsShown()
                advance("video")
            elif phase == "video":
                playback = window.quick_preview.playback
                if playback.ready and playback.last_position >= 300:
                    assert window.quick_preview.video_surface.IsShownOnScreen()
                    assert playback.duration >= 3900
                    window.Maximize()
                    window.quick_preview.Maximize()
                    advance("maximize_video")
            elif (
                phase == "maximize_video"
                and time.perf_counter() - phase_started >= 0.35
            ):
                video_bounds = window.quick_preview.video_surface.GetScreenRect()
                video_position = window.quick_preview.playback.last_position
                advance("maximized_playback")
            elif (
                phase == "maximized_playback"
                and time.perf_counter() - phase_started >= 0.3
            ):
                playback = window.quick_preview.playback
                assert (
                    window.quick_preview.video_surface.GetScreenRect() == video_bounds
                )
                assert playback.last_position > video_position
                window.quick_preview.Maximize(False)
                window.Maximize(False)
                playback.toggle()
                advance("pause_video")
            elif phase == "pause_video":
                playback = window.quick_preview.playback
                if playback.player and not playback.player.playing():
                    playback.view.seekbar.SetValue(550)
                    playback.seek_action()
                    advance("seek_video")
            elif phase == "seek_video":
                playback = window.quick_preview.playback
                if 2000 <= playback.player.position() <= 2450:
                    if wx.Platform == "__WXMSW__":
                        playback.try_compatible("模拟系统不支持原编码")
                        advance("compatible_video")
                    else:
                        advance("audio_open")
            elif phase == "compatible_video":
                playback = window.quick_preview.playback
                if playback.ready and playback.last_position >= 250:
                    assert playback.proxy
                    advance("audio_open")
            elif phase == "audio_open":
                index = next(
                    i
                    for i, row in window.files.rows.indexed()
                    if row["kind"] == "audio"
                )
                window.open_index(index)
                advance("audio")
            elif phase == "audio":
                playback = window.quick_preview.playback
                if playback.ready and playback.last_position >= 300:
                    assert playback.duration >= 3900
                    assert not window.quick_preview.video_surface.IsShown()
                    if wx.Platform == "__WXMSW__":
                        playback.try_compatible("模拟不兼容音频")
                        advance("compatible_audio")
                    else:
                        advance("close_media")
            elif phase == "compatible_audio":
                playback = window.quick_preview.playback
                if playback.ready and playback.last_position >= 250:
                    assert playback.proxy
                    advance("close_media")
            elif phase == "close_media":
                window.quick_preview.Close()
                assert not window.quick_preview.playback.player
                assert not window.quick_preview.playback.clock.IsRunning()
                assert window.inline.row["kind"] == "audio" and window.inline.armed
                window.inline.toggle()
                advance("inline_audio")
            elif (
                phase == "inline_audio"
                and not window.loading_catalog
                and window.inline.ready
                and window.inline.last_position >= 200
            ):
                assert not window.inline_stage.IsShown()
                assert not window.quick_preview.IsShown()
                index, video = next(
                    (i, row)
                    for i, row in window.files.rows.indexed()
                    if row["kind"] == "video"
                )
                window.gallery_select({index}, index)
                assert window.inline.player is None and window.inline.armed
                window.perform("recycle", ids=[video["id"]])
                advance("recycle_video")
            elif phase == "recycle_video" and (
                window.summary["total"] == 163
                and not (window.scan_source / "测试视频.mp4").exists()
            ):
                window.show_trash()
                advance("trash_video")
            elif phase == "trash_video" and window.trash.items.rows:
                trash = window.trash
                assert trash.items.rows[0]["name"] == "测试视频.mp4"
                trash.items.Select(0)
                advance("trash_inline_ready")
            elif phase == "trash_inline_ready" and window.trash.inspect.playback.armed:
                playback = window.trash.inspect.playback
                assert Path(playback.row["path"]) == Path(
                    window.trash.items.rows[0]["payload"]
                )
                playback.view.volume.SetValue(0)
                playback.toggle()
                advance("trash_inline_video")
            elif (
                phase == "trash_inline_video"
                and window.trash.inspect.playback.last_position >= 250
            ):
                trash = window.trash
                assert trash.inspect.stage.IsShownOnScreen()
                trash.preview_selected()
                assert trash.inspect.playback.player is None
                advance("play_trash_video")
            elif (
                phase == "play_trash_video"
                and window.trash.peek.playback.last_position >= 250
            ):
                trash = window.trash
                assert trash.peek.video_surface.IsShownOnScreen()
                assert Path(trash.peek.playback.row["path"]) == Path(
                    trash.items.rows[0]["payload"]
                )
                trash.restore()
                assert trash.peek.playback.player is None
                advance("restore_video")
            elif phase == "restore_video" and not window.trash.items.rows:
                assert (window.scan_source / "测试视频.mp4").is_file()
                advance("done")
                finish()
        except Exception:
            finish(traceback.format_exc())

    window.Bind(wx.EVT_TIMER, step, timer)
    timer.Start(25)


def install_navigation(window, result_path, parent):
    source = (result_path.parent / "团队项目").resolve()
    second = source.with_name("独立音视频库")
    second_opened = str(parent / second.name)
    offline = second.with_name("暂时离线的音视频库")
    videos = source / "第一项目" / "原始" / "视频"
    videos.mkdir(parents=True)
    for n in range(230):
        (videos / f"镜头{n:04}.txt").write_text("样例", encoding="utf-8")
    references = source / "第二项目" / "参考"
    references.mkdir(parents=True)
    for n in range(2):
        (references / f"参考{n}.txt").write_text("参考", encoding="utf-8")
    archive = source / "旧稿" / "过往"
    archive.mkdir(parents=True)
    (archive / "旧稿.txt").write_text("旧稿", encoding="utf-8")
    phase, since = "启动", time.monotonic()
    timer = wx.Timer(window)
    root_id = None
    initial = None
    deep = None
    missing = None
    locate_path = str(videos / "镜头0210.txt")
    checked = []

    def advance(message, next_phase):
        nonlocal phase, since
        checked.append(message)
        phase, since = next_phase, time.monotonic()

    def finish(error=None):
        timer.Stop()
        if offline.exists():
            offline.rename(second)
        result_path.write_text(
            json.dumps(
                {
                    "ok": error is None,
                    "phase": phase,
                    "error": error,
                    "checked": checked,
                    "history_entries": len(window.history.entries),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        window.Close()

    def click_command(key):
        window.ProcessEvent(
            wx.CommandEvent(wx.EVT_MENU.typeId, window.command_ids[key])
        )

    def nav(mode):
        return window.nav_items[(mode, None, "")]

    def counts():
        return tuple(window.tree.model.GetValue(window.tree.item(nav(mode)), 1)
                     for mode in ("all", "video", "image", "audio"))

    def step(event):
        nonlocal root_id, initial, deep, missing
        try:
            assert time.monotonic() - since < 18, (
                phase,
                window.scope,
                window.search.GetValue(),
                window.GetStatusBar().GetStatusText(),
            )
            if phase == "启动" and window.current_page and not window.loading_catalog:
                window.scan_path(str(source))
                advance("连接隔离素材库", "扫描")
            elif (
                phase == "扫描"
                and len(window.files.rows) == 233
                and not (window.loading_catalog or window.scan_id)
            ):
                root_id = next(iter(window.root_items))
                window.gallery.choose(20)
                window.gallery.scroll_to(45)
                initial = (window.selected["id"], window.browse_top())
                before = window.gallery.GetViewStart()
                window.folder_search.SetValue("视频")
                window.folder_search_changed()
                assert (root_id, "第一项目/原始/视频") in window.directory_items
                assert (root_id, "第二项目") not in window.directory_items
                assert window.scope[0] == "all" and len(window.files.rows) == 233
                assert window.gallery.GetViewStart() == before
                assert window.selected["id"] == initial[0]
                select_tree_row(
                    window,
                    window.directory_items[(root_id, "第一项目/原始/视频")]
                )
                advance("只筛目录并展开匹配项祖先，不改变素材或当前选择", "进入视频")
            elif (
                phase == "进入视频"
                and not window.loading_catalog
                and len(window.files.rows) == 230
            ):
                assert window.scope == ("folder", root_id, "第一项目/原始/视频")
                assert window.location.GetLabel() == "团队项目 / 第一项目/原始/视频"
                assert window.back_button.IsEnabled() and window.up_button.IsEnabled()
                window.folder_search.ChangeValue("绝对不存在的目录")
                window.folder_search_changed()
                assert window.folder_search_note.GetLabel().startswith("0 个匹配")
                assert (root_id, "第一项目/原始/视频") in window.directory_items
                assert len(window.files.rows) == 230
                window.folder_search.ChangeValue("视频")
                window.folder_search_changed()
                window.search.ChangeValue("镜头")
                window.filter_changed()
                advance("左侧匹配项可直接进入，位置栏显示完整层级", "搜索")
            elif (
                phase == "搜索"
                and not window.loading_catalog
                and window.current_page.query["search"] == "镜头"
            ):
                window.sort.SetSelection(1)
                window.filter_changed()
                advance("素材搜索与目录查找分别工作", "排序")
            elif (
                phase == "排序"
                and not window.loading_catalog
                and window.current_page.query["sort"] == "name"
            ):
                window.gallery.scroll_to(177)
                advance("按名称排序后滚动到下一索引分段", "深处")
            elif (
                phase == "深处"
                and window.files.rows.get(177)
                and not window.loading_catalog
            ):
                position = (
                    178 if window.files.rows.get(177)["id"] == initial[0] else 177
                )
                window.gallery.choose(position)
                deep = (window.selected["id"], window.browse_top())
                missing = Path(window.selected["path"])
                window.search.ChangeValue("不存在的镜头")
                window.filter_changed()
                advance("离开前保存滚动位置和选择", "空搜索")
            elif (
                phase == "空搜索"
                and not window.loading_catalog
                and not window.files.rows
            ):
                click_command("back")
                advance("空结果也可以后退", "恢复深处")
            elif phase == "恢复深处" and not window.loading_catalog and window.selected:
                assert window.search.GetValue() == "镜头"
                assert window.current_page.query["sort"] == "name"
                assert window.selected["id"] == deep[0]
                assert deep[1] in window.gallery.visible()
                assert window.forward_button.IsEnabled()
                click_command("back")
                click_command("forward")
                advance(
                    "后退恢复筛选、排序、跨段滚动与选中项；快速前进后退", "快速导航"
                )
            elif phase == "快速导航" and not window.loading_catalog and window.selected:
                assert window.selected["id"] == deep[0]
                assert window.search.GetValue() == "镜头"
                assert deep[1] in window.gallery.visible()
                click_command("up")
                advance("连续点击时旧请求没有覆盖最后的位置", "上一级")
            elif (
                phase == "上一级"
                and not window.loading_catalog
                and window.scope[2] == "第一项目/原始"
            ):
                assert window.search.GetValue() == ""
                assert not window.files.rows
                click_command("back")
                advance("返回上级清空素材关键词，保持目录层级", "再次恢复")
            elif phase == "再次恢复" and not window.loading_catalog and window.selected:
                assert window.selected["id"] == deep[0]
                window.folder_search.SetValue("")
                window.folder_search_changed()
                window.navigate_scope(("folder", root_id, "第二项目/参考"))
                advance("可从上级返回原来的选择", "分支")
            elif (
                phase == "分支"
                and not window.loading_catalog
                and len(window.files.rows) == 2
            ):
                assert not window.history.can_go(1), "新导航应该丢弃原来的前进分支"
                missing.unlink()
                window.scan_path(str(source))
                advance("新目录导航建立新分支，模拟素材被同事移走", "重扫")
            elif (
                phase == "重扫"
                and not (window.loading_catalog or window.scan_id)
                and window.summary["total"] == 232
            ):
                click_command("back")
                advance("更新索引后恢复旧历史", "过期选择")
            elif (
                phase == "过期选择"
                and not window.loading_catalog
                and window.scope[2] == "第一项目/原始/视频"
            ):
                assert not window.chosen.rows and window.selected is None, (
                    "不能恢复已经移走的素材"
                )
                while window.history.can_go(-1):
                    window.go_back()
                advance("历史中的过期素材已被剔除", "回到全部")
            elif phase == "回到全部" and not window.loading_catalog and window.selected:
                assert window.scope[0] == "all" and window.selected["id"] == initial[0]
                assert initial[1] in window.gallery.visible()
                assert not window.back_button.IsEnabled()
                assert window.forward_button.IsEnabled()
                window.search.ChangeValue("镜头0210")
                window.sort.SetSelection(1)
                window.filter_changed()
                advance("恢复最初的全部素材位置与选择", "定位前搜索")
            elif (
                phase == "定位前搜索"
                and not window.loading_catalog
                and len(window.files.rows) == 1
            ):
                window.gallery.choose(0)
                assert window.selected["path"] == locate_path
                menu = window.make_row_menu()
                try:
                    command = menu.FindItemById(window.command_ids["locate"])
                    assert command and command.IsEnabled()
                finally:
                    menu.Destroy()
                click_command("locate")
                advance("素材右键菜单提供索引内定位", "定位到原目录")
            elif (
                phase == "定位到原目录"
                and not window.loading_catalog
                and window.scope == ("folder", root_id, "第一项目/原始/视频")
                and window.selected
                and window.current_root()
                and window.root_monitor.status(window.current_root()) is True
            ):
                assert window.selected["path"] == locate_path and not window.search.GetValue()
                assert window.list_active >= 160 and window.list_active in window.gallery.visible()
                (videos / "外部新增.txt").write_text("新素材", encoding="utf-8")
                (references / "另一个目录新增.txt").write_text("其他目录", encoding="utf-8")
                click_command("rescan")
                advance("定位清空筛选、滚动到跨分段的原素材并选中", "刷新当前文件夹")
            elif (
                phase == "刷新当前文件夹"
                and not (window.scan_pending or window.scan_id or window.loading_catalog)
                and len(window.files.rows) == 230
            ):
                assert window.summary["total"] == 233 and window.selected["path"] == locate_path
                menu = window.make_folder_menu(("folder", root_id, "第二项目/参考"))
                try:
                    command = menu.GetMenuItems()[0]
                    assert command.IsEnabled()
                    menu.ProcessEvent(wx.CommandEvent(wx.EVT_MENU.typeId, command.GetId()))
                finally:
                    menu.Destroy()
                advance("刷新当前文件夹只扫描这个分支并保留选择", "刷新侧栏文件夹")
            elif (
                phase == "刷新侧栏文件夹"
                and not (window.scan_pending or window.scan_id or window.loading_catalog)
                and window.summary["total"] == 234
            ):
                assert window.scope[2] == "第一项目/原始/视频" and window.selected["path"] == locate_path
                click_command("back")
                advance("侧栏刷新另一个目录后继续留在当前目录", "返回搜索")
            elif phase == "返回搜索" and not window.loading_catalog and window.selected:
                assert window.scope[0] == "all" and window.search.GetValue() == "镜头0210"
                assert window.selected["path"] == locate_path and len(window.files.rows) == 1
                from PIL import Image

                for number in range(31):
                    (references / f"子目录{number:02}").mkdir()
                Image.new("RGB", (120, 72), "#476b91").save(references / "子目录00" / "缓存封面.png")
                window.scan_path(str(source), folder="第二项目/参考", refresh=True)
                advance("后退恢复搜索和选中的素材", "写入子目录索引")
            elif (
                phase == "写入子目录索引"
                and not (window.loading_catalog or window.scan_pending or window.scan_id)
                and window.summary["total"] == 235
            ):
                with window.service.backend.db() as connection:
                    row = connection.execute("SELECT * FROM files WHERE name='缓存封面.png'").fetchone()
                path = window.service.media.poster_path(row)
                path.parent.mkdir(parents=True, exist_ok=True)
                from PIL import Image

                Image.new("RGB", (120, 72), "#476b91").save(path)
                window.navigate_scope(("folder", root_id, "第二项目/参考"))
                advance("准备 31 个文件夹和已有的本机封面", "中央文件夹网格")
            elif phase == "中央文件夹网格" and not window.loading_catalog and len(window.gallery.folders) == 31:
                gallery = window.gallery
                assert len(window.files.rows) == 3 and window.files.GetItemCount() == 34
                assert gallery.folder_rect(30).y > gallery.folder_rect(0).y
                assert gallery.rect(0).y > gallery.folder_rect(30).GetBottom()
                assert not gallery.visible()
                first = gallery.folders[0]
                if not gallery.folder_covers.get(first.cover_key):
                    return
                gallery.set_thumbnail_size(142)
                assert len(gallery.folders) == 31 and gallery.GetVirtualSize().width <= gallery.GetClientSize().width
                gallery.set_thumbnail_size(258)
                assert len(gallery.folders) == 31
                gallery.ensure_area_visible(gallery.folder_rect(30))
                final_card = gallery.folder_rect(30)
                assert final_card.y < gallery.GetClientSize().height and gallery.folder_hit(final_card.GetPosition()) == 30
                gallery.scroll_to(0)
                assert 0 in gallery.visible() and gallery.rect(0).y >= 0
                gallery.Scroll(0, 0)
                point = gallery.folder_rect(1).GetPosition() + wx.Point(8, 8)
                mouse(gallery, wx.EVT_LEFT_DOWN, point, down=True)
                mouse(gallery, wx.EVT_LEFT_UP, point)
                assert window.selected_folder == gallery.folders[1] and window.scope[2] == "第二项目/参考"
                assert window.name.GetLabel() == "子目录01"
                mouse(gallery, wx.EVT_LEFT_DCLICK, point, down=True)
                advance("放大缩小均显示全部目录并能读本机封面，区分单击和双击", "打开空文件夹")
            elif phase == "打开空文件夹" and not window.loading_catalog and window.scope[2].endswith("子目录01"):
                assert not window.files.rows
                window.go_back()
                advance("双击从同一滚动视图打开空文件夹", "恢复文件夹选择")
            elif phase == "恢复文件夹选择" and not window.loading_catalog and window.selected_folder:
                assert window.selected_folder.name == "子目录01"
                assert window.gallery.folder_covers.get(window.gallery.folders[0].cover_key)
                window.toggle_view()
                assert not window.view_grid and window.files.folder_at(window.files.GetFirstSelected()) == window.selected_folder
                event = wx.KeyEvent(wx.EVT_KEY_DOWN.typeId)
                event.SetKeyCode(wx.WXK_RETURN)
                window.files.GetEventHandler().ProcessEvent(event)
                advance("返回恢复文件夹选择，列表同样显示文件夹与素材", "列表打开文件夹")
            elif phase == "列表打开文件夹" and not window.loading_catalog and window.scope[2].endswith("子目录01"):
                assert counts() == ("235", "0", "1", "0")
                second.mkdir()
                for name in ("样片甲.mp4", "样片乙.mov", "录音.wav"):
                    (second / name).touch()
                window.scan_path(second_opened)
                advance("列表中按 Enter 打开文件夹，侧栏显示空分类的 0", "多个在线库")
            elif phase == "多个在线库" and not window.loading_catalog and counts() == ("238", "2", "1", "1"):
                select_tree_row(window, nav("video"))
                advance("分类数量从所有在线库汇总", "打开视频分类")
            elif phase == "打开视频分类" and not window.loading_catalog and window.scope[0] == "video":
                assert len(window.files.rows) == 2 and window.current_page.query["view"] == "video"
                assert window.heading.GetLabel() == "视频素材"
                assert all(row["kind"] == "video" for _, row in window.files.rows.indexed())
                select_tree_row(window, nav("image"))
                advance("点击视频分类可浏览多库中的视频", "打开图片分类")
            elif phase == "打开图片分类" and not window.loading_catalog and window.scope[0] == "image":
                assert len(window.files.rows) == 1 and window.files.rows.get(0)["kind"] == "image"
                assert window.heading.GetLabel() == "图片素材"
                window.go_back()
                advance("切换到图片分类只列出图片", "恢复视频分类")
            elif phase == "恢复视频分类" and not window.loading_catalog and window.scope[0] == "video":
                assert len(window.files.rows) == 2 and window.current_page.query["view"] == "video"
                assert window.tree.GetSelection() == window.tree.item(nav("video"))
                select_tree_row(window, nav("audio"))
                advance("后退恢复视频分类和侧栏选择", "打开音频分类")
            elif phase == "打开音频分类" and not window.loading_catalog and window.scope[0] == "audio":
                assert len(window.files.rows) == 1 and window.files.rows.get(0)["kind"] == "audio"
                assert window.heading.GetLabel() == "音频素材"
                second.rename(offline)
                window.root_monitor.recheck(second_opened)
                advance("点击音频分类可直接浏览音频", "分类库离线")
            elif phase == "分类库离线" and not window.loading_catalog and counts() == ("235", "0", "1", "0"):
                assert window.scope[0] == "audio" and not window.files.rows
                offline.rename(second)
                window.root_monitor.recheck(second_opened)
                advance("离线库从分类和全部素材的数量中扣除", "分类库重连")
            elif phase == "分类库重连" and not window.loading_catalog and counts() == ("238", "2", "1", "1"):
                assert window.scope[0] == "audio" and len(window.files.rows) == 1
                ask = window.smart_folder_name
                try:
                    window.smart_folder_name = lambda _: "待听音频"
                    window.save_smart_folder()
                finally:
                    window.smart_folder_name = ask
                advance("重连后恢复数量和当前分类列表", "保存分类")
            elif phase == "保存分类" and not window.loading_catalog and window.smart_id:
                saved = window.smart_folders[window.smart_id]
                assert saved.rule.mode == "audio" and window.heading.GetLabel() == "待听音频"
                assert window.current_page.query["view"] == "audio" and len(window.files.rows) == 1
                advance("智能文件夹保留媒体分类范围", "完成")
                finish()
        except Exception:
            finish(traceback.format_exc())

    window.Bind(wx.EVT_TIMER, step, timer)
    timer.Start(45)


def install_editing(window, result_path):
    from PIL import Image

    from desktop.native_backend import ServiceError
    from desktop.native_tags import tag_values

    source = (result_path.parent / "共享标签素材").resolve()
    source.mkdir()
    for name in ("素材甲.jpg", "素材乙.jpg"):
        Image.new("RGB", (640, 400), "#89a9b0").save(source / name)
    is_network_root = library_features.is_network_root
    library_features.is_network_root = lambda path: (
        path == str(source) or is_network_root(path)
    )
    timer = wx.Timer(window)
    phase, since = "启动", time.monotonic()
    checked = []
    rows = {}
    peer_path = result_path.parent / "同事索引.sqlite3"
    acknowledged, release = threading.Event(), threading.Event()
    original_post = None
    submitted = ""
    favorite_draft = ""
    writes = Counter()

    def advance(message, next_phase):
        nonlocal phase, since
        checked.append(message)
        phase, since = next_phase, time.monotonic()

    def finish(error=None):
        release.set()
        timer.Stop()
        result_path.write_text(
            json.dumps(
                {
                    "ok": error is None,
                    "phase": phase,
                    "error": error,
                    "checked": checked,
                    "delayed_writes": writes["delayed"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        window.Close()

    def choose(name):
        index = next(i for i, row in window.files.rows.indexed() if row["name"] == name)
        window.gallery_select({index}, index)
        return window.files.rows.get(index)

    def seed():
        backend = window.service.backend
        original_post("update", id=rows["a"]["id"], tags="基础, 风景", base_tags="")
        original_post("update", id=rows["b"]["id"], tags="备用, 风景", base_tags="")
        with backend.db() as connection, closing(sqlite3.connect(peer_path)) as peer:
            connection.backup(peer)

    def colleague():
        backend = window.service.backend
        with closing(sqlite3.connect(peer_path)) as peer:
            peer.row_factory = sqlite3.Row
            backend.configure_catalog(peer)
            with peer:
                library_features.LibraryFeatures(peer).set_tags(
                    [(rows["a"]["id"], ["同事新增"], None)], append=True
                )

    def task_done(result, error):
        if error:
            finish(str(error))

    def rename_controls():
        dialog = next(
            (child for child in window.GetChildren()
             if isinstance(child, wx.Dialog) and child.GetTitle() == "重命名素材" and child.IsShown()),
            None,
        )
        if dialog is None:
            return None
        field = next(child for child in dialog.GetChildren() if isinstance(child, wx.TextCtrl))
        return dialog, field, dialog.FindWindow(wx.ID_OK)

    def choose_rename():
        command = wx.CommandEvent(wx.EVT_MENU.typeId, window.command_ids["rename"])
        window.ProcessWindowEvent(command)

    def step(event):
        nonlocal original_post, submitted, favorite_draft
        editor = window.tag_editor
        try:
            assert time.monotonic() - since < 16, (
                phase,
                editor.note.GetLabel(),
                window.GetStatusBar().GetStatusText(),
            )
            if phase == "启动" and window.current_page and not window.loading_catalog:
                original_post = window.service.post
                window.scan_path(str(source))
                advance("打开临时素材库", "扫描")
            elif (
                phase == "扫描"
                and len(window.files.rows) == 2
                and not (window.loading_catalog or window.scan_id)
            ):
                rows["a"], rows["b"] = (
                    dict(choose("素材甲.jpg")),
                    dict(choose("素材乙.jpg")),
                )
                window.actions.submit(seed, task_done)
                advance("创建独立的同事索引并复用共享目录", "初始标签")
            elif (
                phase == "初始标签"
                and not window.loading_catalog
                and all(row["tags"] for _, row in window.files.rows.indexed())
            ):
                choose("素材甲.jpg")
                editor.input.SetValue("基础, 我的修改")
                assert editor.save_button.IsEnabled()
                window.actions.submit(colleague, task_done)
                advance("输入草稿后同事从独立索引追加标签", "同事更新")
            elif (
                phase == "同事更新"
                and not window.loading_catalog
                and "同事新增" in window.selected["tags"]
            ):
                assert editor.input.GetValue() == "基础, 我的修改"
                assert "合并" in editor.note.GetLabel()
                choose("素材乙.jpg")
                editor.input.SetValue("备用, 乙的草稿")
                choose("素材甲.jpg")
                assert editor.input.GetValue() == "基础, 我的修改"
                enter = wx.CommandEvent(wx.EVT_TEXT_ENTER.typeId, editor.input.GetId())
                editor.input.GetEventHandler().ProcessEvent(enter)
                advance("后台刷新和切换素材保留草稿；回车保存", "合并保存")
            elif (
                phase == "合并保存"
                and not window.loading_catalog
                and set(tag_values(window.selected["tags"]))
                == {"基础", "我的修改", "同事新增"}
            ):
                assert set(tag_values(editor.input.GetValue())) == {
                    "基础",
                    "我的修改",
                    "同事新增",
                }
                assert not editor.save_button.IsEnabled()
                editor.input.SetValue(editor.input.GetValue() + ", 风")
                assert "风景" in editor.suggestions()
                editor.add_suggestion("风景")
                assert "风景" in tag_values(editor.input.GetValue())
                escape = wx.KeyEvent(wx.EVT_KEY_DOWN.typeId)
                escape.SetKeyCode(wx.WXK_ESCAPE)
                editor.input.GetEventHandler().ProcessEvent(escape)
                assert "风景" not in tag_values(editor.input.GetValue())

                def failing(action, **body):
                    if action == "update" and "tags" in body:
                        raise ServiceError("模拟 NAS 暂时无法写入", 400)
                    return original_post(action, **body)

                window.service.post = failing
                editor.input.SetValue(editor.input.GetValue() + ", 失败草稿")
                editor.save()
                advance(
                    "保存合并同事新增标签，移除自己删除的标签；建议可选择且 Esc 可撤销",
                    "失败保留",
                )
            elif phase == "失败保留" and "失败" in editor.note.GetLabel():
                assert "失败草稿" in editor.input.GetValue()
                assert editor.save_button.IsEnabled()
                window.service.post = original_post
                editor.save()
                advance("NAS 写入失败保留输入，可直接重试", "重试")
            elif (
                phase == "重试"
                and not window.loading_catalog
                and "失败草稿" in window.selected["tags"]
            ):
                submitted = editor.input.GetValue() + ", 待确认"

                def delayed(action, **body):
                    result = original_post(action, **body)
                    if action == "update" and body.get("tags") == submitted:
                        writes["delayed"] += 1
                        acknowledged.set()
                        assert release.wait(10)
                    return result

                window.service.post = delayed
                editor.input.SetValue(submitted)
                editor.save()
                editor.save()
                advance("失败后重试保存成功；重复点击只提交一次", "保存中输入")
            elif (
                phase == "保存中输入"
                and acknowledged.is_set()
                and not window.loading_catalog
            ):
                editor.input.SetValue(submitted + ", 保存中新增")
                choose("素材乙.jpg")
                assert editor.input.GetValue() == "备用, 乙的草稿"
                release.set()
                advance("保存期间继续输入并切换素材", "保存回复")
            elif (
                phase == "保存回复"
                and writes["delayed"]
                and not window.loading_catalog
                and not editor.drafts[tag_identity_for_a()].saving
            ):
                assert window.selected["name"] == "素材乙.jpg"
                assert editor.input.GetValue() == "备用, 乙的草稿"
                choose("素材甲.jpg")
                assert editor.input.GetValue() == submitted + ", 保存中新增"
                assert editor.drafts[editor.identity].baseline == submitted
                window.service.post = original_post
                editor.save()
                advance("旧保存回复未覆盖新素材；新输入保留独立基线", "再次保存")
            elif (
                phase == "再次保存"
                and not window.loading_catalog
                and "保存中新增" in window.selected["tags"]
            ):
                assert writes["delayed"] == 1
                favorite_draft = editor.input.GetValue() + ", 收藏时草稿"
                editor.input.SetValue(favorite_draft)
                editor.favorite()
                advance("保存期间的新输入可继续提交", "收藏")
            elif (
                phase == "收藏"
                and not window.loading_catalog
                and window.selected["favorite"]
            ):
                assert editor.input.GetValue() == favorite_draft
                assert editor.favorite_button.GetLabel() == "已收藏"
                positions = {i for i, _ in window.files.rows.indexed()}
                window.gallery_select(positions, min(positions))
                editor.input.SetValue("批次标签")
                editor.save()
                advance("收藏即时显示且不重置标签草稿", "批量")
            elif (
                phase == "批量"
                and not window.loading_catalog
                and all(
                    "批次标签" in row["tags"] for row in window.chosen.rows.values()
                )
            ):
                assert len(window.chosen.rows) == 2
                assert editor.input.GetValue() == ""
                assert "同事新增" in window.chosen.rows[rows["a"]["id"]]["tags"]
                assert "备用" in window.chosen.rows[rows["b"]["id"]]["tags"]
                menu = window.make_row_menu()
                try:
                    assert menu.FindItemById(window.command_ids["rename"]) is None
                finally:
                    menu.Destroy()
                choose("素材甲.jpg")
                assert editor.input.GetValue() == favorite_draft
                menu = window.make_row_menu()
                try:
                    assert menu.FindItemById(window.command_ids["rename"]).IsEnabled()
                finally:
                    menu.Destroy()
                advance("批量追加保留原标签；重命名仅用于单选", "打开改名")
                wx.CallAfter(choose_rename)
            elif phase == "打开改名" and (controls := rename_controls()):
                dialog, field, confirm = controls
                assert field.GetValue() == "素材甲" and not confirm.IsEnabled()
                field.SetValue("素材乙")
                assert confirm.IsEnabled()
                dialog.ProcessWindowEvent(wx.CommandEvent(wx.EVT_BUTTON.typeId, wx.ID_OK))
                advance("重命名输入保留扩展名，默认选中文件名", "同名冲突")
            elif phase == "同名冲突" and (controls := rename_controls()):
                dialog, field, confirm = controls
                if not confirm.IsEnabled():
                    return
                labels = [
                    child.GetLabel() for child in dialog.GetChildren() if isinstance(child, wx.StaticText)
                ]
                assert any("同名" in label for label in labels), labels
                assert field.GetValue() == "素材乙"
                assert (source / "素材甲.jpg").is_file() and (source / "素材乙.jpg").is_file()
                field.SetValue("已改名")
                field.ProcessWindowEvent(wx.CommandEvent(wx.EVT_TEXT_ENTER.typeId, field.GetId()))
                advance("同名冲突保留原文件及输入，可直接更正重试", "改名刷新")
            elif (
                phase == "改名刷新"
                and not window.loading_catalog
                and window.selected
                and window.selected["name"] == "已改名.jpg"
            ):
                assert not (source / "素材甲.jpg").exists()
                assert (source / "已改名.jpg").is_file()
                assert window.scope[0] == "all" and window.list_active >= 0
                assert window.selected["id"] == rows["a"]["id"] and window.selected["favorite"]
                assert "批次标签" in window.selected["tags"]
                assert editor.input.GetValue() == favorite_draft and editor.save_button.IsEnabled()
                with closing(sqlite3.connect(peer_path)) as peer:
                    peer.row_factory = sqlite3.Row
                    feature = library_features.LibraryFeatures(peer)
                    states = feature.states(feature.root(rows["a"]["root"]))
                    assert "批次标签" in feature.live(states["已改名.jpg"])
                    assert not feature.live(states["素材甲.jpg"])
                advance("当前视图保留选中素材、收藏和标签草稿，共享标签跟随新路径", "完成")
                finish()
        except Exception:
            if controls := rename_controls():
                controls[0].EndModal(wx.ID_CANCEL)
            finish(traceback.format_exc())

    def tag_identity_for_a():
        row = rows["a"]
        return ((row["id"], row["path"]),)

    window.Bind(wx.EVT_TIMER, step, timer)
    timer.Start(40)


def install_information(window, result_path):
    from PIL import Image

    source = result_path.parent / "信息验证素材"
    source.mkdir()
    for index in range(30):
        Image.new("RGB", (640 + index, 400), "#789aab").save(
            source / f"常规样张{index:02}.jpg"
        )
    rotated = Image.new("RGB", (400, 300), "#c9a571")
    exif = Image.Exif()
    exif[274] = 6
    rotated.save(source / "旋转样张.jpg", exif=exif)
    (source / "图标.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="250" height="150"><rect width="250" height="150" fill="#448899"/></svg>',
        encoding="utf-8",
    )
    for sample in Path(os.environ["SUCAIYU_SMOKE_PLAYBACK"]).iterdir():
        shutil.copyfile(sample, source / sample.name)
    timer = wx.Timer(window)
    phase, since = "启动", time.monotonic()
    calls, active, max_active = Counter(), 0, 0
    lock = threading.Lock()
    slow_started, release = threading.Event(), threading.Event()
    slow_key = None
    selected = None
    visible_keys = set()
    restore_calls = 0
    checked = []

    def advance(check, next_phase):
        nonlocal phase, since
        checked.append(check)
        phase, since = next_phase, time.monotonic()

    def finish(error=None):
        release.set()
        timer.Stop()
        result_path.write_text(
            json.dumps(
                {
                    "ok": error is None,
                    "phase": phase,
                    "error": error,
                    "checked": checked,
                    "max_information_reads": max_active,
                    "information_requests": sum(calls.values()),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        window.Close()

    def named(name):
        return next(
            (
                index
                for index, row in window.files.rows.indexed()
                if row["name"] == name
            ),
            None,
        )

    def select_name(name):
        index = named(name)
        assert index is not None, name
        window.gallery_select({index}, index)
        return window.files.rows.get(index)

    def step(event):
        nonlocal active, max_active, slow_key, selected, visible_keys, restore_calls
        try:
            assert time.monotonic() - since < 15, (
                phase,
                window.GetStatusBar().GetStatusText(),
                window.extra_details.fields,
            )
            if phase == "启动" and window.current_page and not window.loading_catalog:
                original = window.service.information
                metadata = window.service.media.metadata

                def delayed_metadata(row):
                    if row["name"] == "旋转样张.jpg":
                        slow_started.set()
                        assert release.wait(10)
                    return metadata(row)

                window.service.media.metadata = delayed_metadata

                def tracked(row, **kwargs):
                    nonlocal active, max_active
                    with lock:
                        calls[information_key(row)] += 1
                        active += 1
                        max_active = max(max_active, active)
                    try:
                        return original(row, **kwargs)
                    finally:
                        with lock:
                            active -= 1

                window.service.information = tracked
                window.scan_path(str(source))
                advance("打开空库时未读取任何媒体信息", "扫描")
            elif (
                phase == "扫描"
                and len(window.files.rows) == 34
                and not (window.loading_catalog or window.scan_id)
                and window.root_monitor.reachable()
            ):
                assert sum(calls.values()) == 0, (
                    "默认卡片设置不应读取所有素材的媒体信息"
                )
                row = select_name("旋转样张.jpg")
                slow_key = information_key(row)
                advance("默认浏览不额外读取整库元数据", "慢读取")
            elif phase == "慢读取" and slow_started.is_set():
                selected = select_name("常规样张00.jpg")
                advance("模拟慢 NAS 并快速切换选择", "新选择")
            elif (
                phase == "新选择"
                and dict(window.extra_details.fields).get("尺寸") == "640 × 400"
            ):
                assert (
                    dict(window.extra_details.fields)["原文件路径"] == selected["path"]
                )
                assert "修改时间" in dict(window.extra_details.fields)
                release.set()
                advance("新素材的详情先显示", "过期返回")
            elif phase == "过期返回" and slow_key in window.information.cache:
                assert dict(window.extra_details.fields)["尺寸"] == "640 × 400", (
                    "旧请求覆盖了新选择"
                )
                select_name("旋转样张.jpg")
                assert dict(window.extra_details.fields).get("尺寸") == "300 × 400", (
                    window.extra_details.fields,
                    window.information.cache.get(slow_key),
                    window.loading_catalog,
                )
                assert calls[slow_key] == 1
                window.gallery.scroll_to(0)
                first = window.browse_top()
                for key in ("size", "dimensions", "duration"):
                    window.set_card_option(key, True)
                window.set_card_option("name", False)
                assert first in window.gallery.visible()
                assert len(window.chosen.rows) == 1
                visible_keys = {
                    information_key(row)
                    for index in window.gallery.visible()
                    if (row := window.files.rows.get(index))
                }
                visible_keys.add(slow_key)
                advance(
                    "过期请求未覆盖新选择，重选复用缓存；卡片设置不改变浏览位置",
                    "卡片读取",
                )
            elif (
                phase == "卡片读取"
                and not window.information.active
                and all(key in window.information.cache for key in visible_keys)
            ):
                assert set(calls) <= visible_keys | {information_key(selected)}, (
                    "读取了视口外的信息"
                )
                assert max_active <= 2
                assert all(count == 1 for count in calls.values())
                row = window.files.rows.get(next(iter(window.gallery.visible())))
                lines = card_lines(
                    row, window.card_options, window.information.peek(row)
                )
                assert not any(row["name"] in line for line, _ in lines)
                assert any(" × " in line for line, _ in lines) or row["kind"] not in {
                    "image",
                    "video",
                }
                window.toggle_view()
                restore_calls = sum(calls.values())
                window.toggle_view()
                selected = select_name("测试视频.mp4")
                advance("只读当前可见素材，双视图切换复用缓存", "视频详情")
            elif phase == "视频详情" and "时长" in dict(window.extra_details.fields):
                meta = dict(window.extra_details.fields)
                assert meta["尺寸"] == "320 × 180" and meta["时长"] == "0:04"
                assert meta["视频编码"] == "h264"
                assert window.inline.armed
                selected = select_name("测试音频.wav")
                advance("视频尺寸、时长和编码与样片相符", "音频详情")
            elif (
                phase == "音频详情"
                and dict(window.extra_details.fields).get("时长") == "0:04"
            ):
                assert (
                    dict(window.extra_details.fields)["原文件路径"] == selected["path"]
                )
                select_name("图标.svg")
                advance("音频时长正确，右侧仍可直接试听", "矢量详情")
            elif (
                phase == "矢量详情"
                and dict(window.extra_details.fields).get("页面尺寸") == "250 × 150 pt"
            ):
                assert sum(calls.values()) <= restore_calls + 3
                advance("矢量素材尺寸正确；未重复读取缓存", "完成")
                finish()
        except Exception:
            finish(traceback.format_exc())

    window.Bind(wx.EVT_TIMER, step, timer)
    timer.Start(45)


def install_smart_folders(window, result_path, mode):
    from desktop.native_filters import AssetFilters
    from desktop.native_window import UNAVAILABLE_SMART_SCOPE

    source = Path(os.environ["SUCAIYU_SMOKE_SMART_SOURCE"])
    original, moved = "项目/场景", "交付/场景"
    timer = wx.Timer(window)
    phase, since, checks = "启动", time.monotonic(), []

    def advance(check, next_phase):
        nonlocal phase, since
        checks.append(check)
        phase, since = next_phase, time.monotonic()

    def finish(error=None):
        timer.Stop()
        result_path.write_text(json.dumps({
            "ok": error is None, "phase": phase, "checks": checks, "error": error,
        }, ensure_ascii=False), encoding="utf-8")
        window.Close()

    def with_name(title, name, action):
        def fill():
            dialog = next(widget for widget in wx.GetTopLevelWindows()
                          if isinstance(widget, wx.TextEntryDialog) and widget.GetTitle() == title)
            dialog.SetValue(name)
            dialog.EndModal(wx.ID_OK)

        timer.Stop()
        try:
            wx.CallAfter(fill)
            action()
        finally:
            timer.Start(80)

    def menu_command(folder, label):
        menu = window.make_smart_folder_menu(folder)
        try:
            item = next(item for item in menu.GetMenuItems() if item.GetItemLabelText() == label)
            assert menu.ProcessEvent(wx.CommandEvent(wx.EVT_MENU.typeId, item.GetId()))
        finally:
            menu.Destroy()

    def names():
        return {row["name"] for _, row in window.files.rows.indexed()}

    def smart_row(identifier):
        group = next(row for row in window.tree.model.rows if row.label == "智能文件夹")
        return next(row for row in group.children if row.scope == ("smart", None, identifier))

    def step(event):
        try:
            assert time.monotonic() - since < 18, (phase, window.scope, window.GetStatusBar().GetStatusText())
            if not window.summary or window.loading_catalog:
                return
            root = window.current_root()
            if mode == "save":
                if phase == "启动":
                    window.connect_library(str(source))
                    advance("连接隔离素材库", "连接")
                elif phase == "连接" and root and window.root_monitor.status(root) is True:
                    window.navigate_scope(("folder", root["id"], original))
                    advance("打开要保存筛选的目录", "筛选")
                elif phase == "筛选" and len(window.files.rows) == 3:
                    row = next(row for _, row in window.files.rows.indexed() if row["name"] == "第一段.txt")
                    window.service.post("shared-enable", root=root["id"])
                    window.service.post("update", id=row["id"], tags="已审核")
                    window.asset_filters = AssetFilters(("txt",))
                    window.search.ChangeValue("已审核")
                    window.filter_changed()
                    advance("应用标签关键词和扩展名", "保存规则")
                elif phase == "保存规则" and names() == {"第一段.txt"}:
                    button = window.save_smart_button
                    assert button.IsShown()
                    with_name("保存为智能文件夹", "待审成片", lambda: button.ProcessEvent(
                        wx.CommandEvent(wx.EVT_BUTTON.typeId, button.GetId())
                    ))
                    advance("用原生命名窗口保存筛选", "保存完成")
                elif phase == "保存完成":
                    assert window.smart_id and window.heading.GetLabel() == "待审成片" and not window.gallery.folders
                    assert smart_row(window.smart_id).label == "待审成片"
                    window.go_back()
                    advance("侧栏可直接进入只显示匹配素材的智能文件夹", "历史返回")
                elif phase == "历史返回":
                    assert window.smart_id is None and window.scope[2] == original, (window.smart_id, window.scope)
                    assert {folder.name for folder in window.gallery.folders} == {"已审核子目录"}
                    window.go_forward()
                    advance("后退回到同一目录的普通视图", "历史前进")
                elif phase == "历史前进":
                    assert window.smart_id and names() == {"第一段.txt"} and not window.gallery.folders
                    advance("前进恢复命名规则的结果视图", "完成")
                    finish()
                return
            folder = next(iter(window.smart_folders.values()), None)
            assert folder
            if mode == "offline":
                if not root or window.root_monitor.status(root) is not False:
                    return
                assert window.smart_id == folder.id and window.heading.GetLabel() == "待审成片"
                assert "离线" in window.scope_meta.GetLabel() and names() == {"第一段.txt"}
                advance("离线重启直接恢复命名规则和本机匹配结果", "完成")
                finish()
            elif phase == "启动":
                assert window.smart_id == folder.id and window.scope[2] == original
                if names() != {"第一段.txt", "第二段.txt"} or window.root_monitor.status(root) is not True:
                    return
                window.navigate_scope(("folder", root["id"], "参考"))
                advance("另一份索引写入共享标签后，自动出现第二个匹配项", "改名旁支")
            elif phase == "改名旁支" and window.scope[2] == "参考":
                if not window.watched_scope or window.watched_scope[2] != "参考":
                    return
                assert window.smart_id is None and not window.asset_filters
                (source / "项目").rename(source / "交付")
                advance("浏览其他目录时模拟同事改名上级目录", "入口跟随")
            elif phase == "入口跟随" and folder.rule.folder == moved:
                assert window.scope[2] == "参考"
                select_tree_row(window, smart_row(folder.id))
                advance("后台确认目录身份，保存的规则跟随新路径", "修改规则")
            elif phase == "修改规则" and window.smart_id == folder.id and names() == {"第一段.txt", "第二段.txt"}:
                assert window.scope[2] == moved
                with_name("重命名智能文件夹", "交付成片", lambda: menu_command(folder, "重命名…"))
                window.search.ChangeValue("第二段")
                window.filter_changed()
                advance("侧栏入口打开改名目录，随后修改名称和关键词", "保存修改")
            elif phase == "保存修改" and names() == {"第二段.txt"}:
                menu_command(folder, "用当前筛选更新")
                assert window.smart_folders[folder.id].rule.search == "第二段"
                window.navigate_scope(("folder", root["id"], "参考"))
                select_tree_row(window, smart_row(folder.id))
                advance("将当前筛选显式写回原规则", "重新打开")
            elif phase == "重新打开" and window.smart_id == folder.id and window.scope[2] == moved:
                assert names() == {"第二段.txt"} and window.heading.GetLabel() == "交付成片"
                (source / "交付").rename(source.parent / "移出智能目录")
                advance("重新打开保留修改后的规则", "原目录移出")
            elif phase == "原目录移出" and window.scope == UNAVAILABLE_SMART_SCOPE:
                assert not names() and window.empty_title.GetLabel() == "保存的目录不可用"
                assert folder.rule.folder == moved and window.smart_id == folder.id
                menu_command(folder, "移除智能文件夹")
                assert not window.smart_folders
                assert (source.parent / "移出智能目录" / "场景" / "第二段.txt").is_file()
                advance("原目录移走后显示不可用，移除智能入口保留源文件", "完成")
                finish()
        except Exception:
            finish(traceback.format_exc())

    window.Bind(wx.EVT_TIMER, step, timer)
    timer.Start(80)


def install_organizer(window, result_path, mode):
    source = os.environ["SUCAIYU_SMOKE_ORGANIZER_SOURCE"]
    endpoint = os.environ["SUCAIYU_SMOKE_ORGANIZER_ENDPOINT"]
    fixture_key = "mock-organizer-key"
    timer = wx.Timer(window)
    checks = []
    started = time.monotonic()
    phase = "开始"

    def finish(error=None):
        timer.Stop()
        if error:
            for dialog in wx.GetTopLevelWindows():
                if isinstance(dialog, wx.Dialog) and dialog.IsModal():
                    dialog.EndModal(wx.ID_CANCEL)
        result_path.write_text(json.dumps({
            "ok": error is None, "phase": phase, "checks": checks, "error": error, "platform": wx.Platform,
        }, ensure_ascii=False), encoding="utf-8")
        window.Close()

    def field(parent, name):
        return wx.Window.FindWindowByName(name, parent)

    def press(control):
        assert control.IsEnabled(), control.GetLabel()
        event = wx.CommandEvent(wx.EVT_BUTTON.typeId, control.GetId())
        event.SetEventObject(control)
        control.GetEventHandler().ProcessEvent(event)

    def opened(title):
        return next((node for node in wx.GetTopLevelWindows()
                     if isinstance(node, wx.Dialog) and node.GetTitle() == title and node.IsShown()), None)

    def advance(next_phase, check):
        nonlocal phase
        phase = next_phase
        checks.append(check)

    def warmed(_, error):
        if error:
            finish(str(error))
        else:
            advance("打开整理", "三个测试素材均有本机封面")

    def step(event):
        try:
            assert time.monotonic() - started < 30, (phase, window.GetStatusBar().GetStatusText())
            if not window.summary or not window.current_page or window.loading_catalog:
                return
            if phase == "开始":
                advance("连接", "使用独立工作区")
                window.connect_library(source)
            elif phase == "连接" and len(window.files.rows) == 3 and not window.scan_id:
                window.sort.SetStringSelection("名称")
                advance("排序", "固定样本排序")
                window.filter_changed()
            elif phase == "排序" and len(window.files.rows) == 3:
                window.gallery_select({0, 1, 2}, 0)
                rows = list(window.chosen.rows.values())
                assert len(rows) == 3
                advance("准备封面", "选中三张素材")
                service = window.service
                window.actions.submit(
                    lambda: [service.thumbnail(row, grid=True, path_only=True, interactive=True) for row in rows], warmed,
                )
            elif phase == "打开整理":
                keys = window.make_row_menu()
                try:
                    assert keys.FindItem("AI 整理…") != wx.NOT_FOUND
                finally:
                    keys.Destroy()
                advance("配置", "右侧和多选菜单提供 AI 整理")
                press(window.organize_button)
            elif phase == "配置" and (dialog := opened("AI 整理")):
                fields = {node.GetName(): node for node in dialog.GetChildren()}
                fields["兼容模型接口地址"].SetValue(endpoint)
                fields["视觉模型名称"].SetValue("fixture")
                fields["本批调用上限"].SetValue(0 if mode == "peer" else 2 if mode == "cancel" else 1)
                assert fields["团队建议复用"].GetValue()
                assert fields["本次 API 密钥"].IsEmpty()
                if mode != "peer":
                    fields["本次 API 密钥"].SetValue(fixture_key)
                advance("确认", "团队复用默认开启，密钥按批填写")
                press(dialog.FindWindowById(wx.ID_OK))
            elif phase == "确认" and (dialog := opened("确认识别预算")):
                label = field(dialog, "调用预算说明").GetLabel().replace("\n", "")
                if mode == "peer":
                    assert "本批最多调用 0 次" in label and "2 项可复用团队识别" in label, label
                else:
                    assert f"本批最多调用 {2 if mode == 'cancel' else 1} 次" in label, label
                advance("停止" if mode == "cancel" else "审核", "确认对话框显示模型调用上限和团队结果")
                press(dialog.FindWindowById(wx.ID_OK))
            elif phase == "停止" and (dialog := opened("正在识别封面")):
                if "已调用 1 /" not in field(dialog, "模型调用进度").GetLabel():
                    return
                advance("审核", "原生进度窗口发出停止命令")
                press(next(node for node in dialog.GetChildren() if isinstance(node, wx.Button) and node.GetLabel() == "停止"))
            elif phase == "审核" and (dialog := opened("审核标签建议")):
                checklist = field(dialog, "标签建议")
                button = dialog.FindWindowById(wx.ID_OK)
                status = field(dialog, "识别结果说明").GetLabel()
                assert not button.IsEnabled() and not checklist.GetCheckedItems() and checklist.GetCount() == 4
                if mode == "peer" or mode == "cancel":
                    assert "已调用 0 次" in status if mode == "peer" else "已调用 1 次" in status and "已停止" in status
                    advance("完成", "同事零调用可审核" if mode == "peer" else "停止后保留已完成建议，后续请求未发出")
                    press(dialog.FindWindowById(wx.ID_CANCEL))
                else:
                    assert all(not row["tags"] for row in window.chosen.rows.values())
                    index = next(index for index in range(checklist.GetCount())
                                 if "风景" in checklist.GetString(index) and "A-主体" in checklist.GetString(index))
                    checklist.Check(index)
                    changed = wx.CommandEvent(wx.EVT_CHECKLISTBOX.typeId, checklist.GetId())
                    changed.SetEventObject(checklist)
                    changed.SetInt(index)
                    checklist.GetEventHandler().ProcessEvent(changed)
                    advance("完成", "逐项勾选后才可提交审核结果")
                    press(button)
            elif phase == "完成" and not window.organizer.busy:
                if mode == "approve":
                    assert Counter(row["tags"] for row in window.chosen.rows.values()) == {"风景": 1, "": 2}
                    checks.append("共享标签只追加审核通过的一项")
                window.write_workspace()
                preferences = window.workspace.read()
                assert preferences["organizer_model"] == "fixture" and fixture_key not in json.dumps(preferences)
                checks.append("模型与预算保留，密钥不写入设置")
                finish()
        except Exception:
            finish(traceback.format_exc())

    window.Bind(wx.EVT_TIMER, step, timer)
    timer.Start(65)


def install_advanced_filters(window, result_path, mode):
    from desktop.native_filters import AssetFilters

    source = os.environ["SUCAIYU_SMOKE_FILTER_SOURCE"]
    day = date.fromisoformat(os.environ["SUCAIYU_SMOKE_FILTER_DAY"])
    expected = AssetFilters(("json", "txt"), 1024**2, 2 * 1024**2, day, day)
    matched = {"筛中甲.txt", "筛中乙.json"}
    timer = wx.Timer(window)
    phase, since, checks = "启动", time.monotonic(), []

    def advance(check, next_phase):
        nonlocal phase, since
        checks.append(check)
        phase, since = next_phase, time.monotonic()

    def finish(error=None):
        timer.Stop()
        result_path.write_text(json.dumps({
            "ok": error is None, "phase": phase, "checks": checks, "error": error,
        }, ensure_ascii=False), encoding="utf-8")
        window.Close()

    def use_dialog(button, action, *, populate=False, colors=()):
        errors = []

        def click(control):
            event = wx.CommandEvent(wx.EVT_BUTTON.typeId, control.GetId())
            event.SetEventObject(control)
            control.GetEventHandler().ProcessEvent(event)

        def drive():
            dialog = next(widget for widget in wx.GetTopLevelWindows() if isinstance(widget, wx.Dialog)
                          and widget.GetTitle() == "高级筛选")
            try:
                controls = dialog.GetChildren()
                fields = {control.GetName(): control for control in controls}
                assert sum(name.startswith("色系-") for name in fields) == (0 if window.trash_active else 12)
                assert ("画面形状" in fields) == (not window.trash_active)
                assert ("评分" in fields) == (not window.trash_active)
                if populate:
                    fields["扩展名"].SetValue(".TXT、json")
                    fields["最小大小（MB）"].SetValue("3")
                    fields["最大大小（MB）"].SetValue("2")
                    assert not dialog.FindWindowById(wx.ID_OK).IsEnabled()
                    fields["最小大小（MB）"].SetValue("1")
                    for label in ("修改起始日", "修改截止日"):
                        checkbox = next(control for control in controls if isinstance(control, wx.CheckBox)
                                        and control.GetLabel() == label)
                        checkbox.SetValue(True)
                        fields[label].SetValue(wx.DateTime.FromDMY(day.day, day.month - 1, day.year))
                        checkbox.GetEventHandler().ProcessEvent(wx.CommandEvent(wx.EVT_CHECKBOX.typeId, checkbox.GetId()))
                for color in colors:
                    checkbox = fields[f"色系-{color}"]
                    checkbox.SetValue(True)
                    checkbox.GetEventHandler().ProcessEvent(wx.CommandEvent(wx.EVT_CHECKBOX.typeId, checkbox.GetId()))
                if colors:
                    fields["画面形状"].SetStringSelection("竖版")
                    fields["评分"].SetStringSelection("4 星及以上")
                    fields["最小高度（像素）"].SetValue("0")
                    assert not dialog.FindWindowById(wx.ID_OK).IsEnabled()
                    fields["最小高度（像素）"].SetValue("1000")
                target = next(control for control in controls if isinstance(control, wx.Button)
                              and control.GetLabel() == action)
                assert target.IsEnabled()
                click(target)
            except Exception:
                errors.append(traceback.format_exc())
                dialog.EndModal(wx.ID_CANCEL)

        timer.Stop()
        try:
            wx.CallAfter(drive)
            click(button)
        finally:
            timer.Start(80)
        assert not errors, errors

    def names():
        return {row["name"] for _, row in window.files.rows.indexed()}

    def step(event):
        try:
            assert time.monotonic() - since < 15, (phase, window.scope, window.GetStatusBar().GetStatusText())
            if not window.summary or window.loading_catalog:
                return
            if mode == "save":
                if phase == "启动":
                    window.connect_library(source)
                    advance("连接单机测试素材库", "连接")
                elif phase == "连接" and len(window.files.rows) == 7 and not window.scan_id:
                    use_dialog(window.filter_button, "应用筛选", populate=True)
                    advance("原生窗口拒绝错误大小范围，应用扩展名、容量和同一天日期", "筛选")
                elif phase == "筛选" and window.current_page:
                    assert window.asset_filters == expected and names() == matched
                    assert "已筛选" in window.scope_meta.GetLabel()
                    assert all(window.current_page.query[key] == value for key, value in expected.query().items())
                    window.go_back()
                    advance("两个大小边界均包含，截止日的次日零点排除", "后退")
                elif phase == "后退":
                    assert not window.asset_filters and len(window.files.rows) == 7
                    window.go_forward()
                    advance("后退恢复筛选前视图", "前进")
                elif phase == "前进":
                    assert window.asset_filters == expected and names() == matched
                    use_dialog(window.filter_button, "应用筛选", colors=("red", "blue"))
                    advance("前进恢复原筛选范围", "色系")
                elif phase == "色系":
                    assert window.asset_filters.colors == ("blue", "red") and not names()
                    assert window.current_page.query["colors"] == "blue,red"
                    assert window.current_page.query["shape"] == "portrait"
                    assert window.current_page.query["min_height"] == 1000
                    assert window.current_page.query["rating"] == "4+"
                    window.go_back()
                    advance("原生筛选面板可组合色系、画面形状、像素尺寸与评分", "恢复")
                elif phase == "恢复":
                    assert window.asset_filters == expected and names() == matched
                    window.select_all()
                    advance("后退只撤销这次的色系选择", "选择")
                elif phase == "选择" and not window.range_loading and len(window.chosen.rows) == 2:
                    assert {row["name"] for row in window.chosen.rows.values()} == matched
                    advance("全选只选择匹配素材，并保存筛选和选择", "完成")
                    finish()
            elif mode == "offline":
                root = window.current_root()
                if not root or window.root_monitor.status(root) is not False:
                    return
                assert "离线" in window.scope_meta.GetLabel()
                assert window.asset_filters == expected and names() == matched
                assert {row["name"] for row in window.chosen.rows.values()} == matched
                advance("NAS 离线时重启，继续按原条件浏览本机索引", "完成")
                finish()
            elif phase == "启动":
                assert window.asset_filters == expected and names() == matched
                assert {row["name"] for row in window.chosen.rows.values()} == matched
                use_dialog(window.filter_button, "清除筛选")
                advance("重启恢复原筛选范围与选择", "清除")
            elif phase == "清除" and len(window.files.rows) == 7:
                assert not window.asset_filters and "已筛选" not in window.scope_meta.GetLabel()
                source_rows = [row for _, row in window.files.rows.indexed() if row["name"] in matched | {"截止后.txt"}]
                reply = window.service.post("recycle", ids=[row["id"] for row in source_rows])
                assert len(reply["processed"]) == 3, reply
                window.enter_trash()
                advance("清除筛选后所有素材重新显示", "回收站")
            elif phase == "回收站" and len(window.trash.entries) == 3 and not window.trash.busy:
                use_dialog(window.trash.filter_button, "应用筛选", populate=True)
                assert window.trash.filters == expected
                assert {row["name"] for row in window.trash.items.rows} == matched
                advance("回收站独立筛选，沿用素材原大小和修改时间", "完成")
                finish()
        except Exception:
            finish(traceback.format_exc())

    window.Bind(wx.EVT_TIMER, step, timer)
    timer.Start(80)


def install_resume_view(window, result_path, mode):
    source = os.environ["SUCAIYU_SMOKE_RESUME_SOURCE"]
    grid = os.environ["SUCAIYU_SMOKE_RESUME_LAYOUT"] == "grid"
    saved = window.workspace.read().get("browse_position") if mode == "restore" else None
    timer = wx.Timer(window)
    phase = "启动"
    started = time.monotonic()

    def finish(error=None, **values):
        timer.Stop()
        result_path.write_text(json.dumps({
            "ok": error is None, "layout": "grid" if grid else "list",
            "phase": phase, "error": error, **values
        }, ensure_ascii=False), encoding="utf-8")
        window.Close()

    def step(event):
        nonlocal phase
        try:
            assert time.monotonic() - started < 20, (window.scope, window.GetStatusBar().GetStatusText())
            if not window.summary or window.loading_catalog:
                return
            if mode == "restore":
                assert saved and saved["anchor"] and len(saved["selected"]) == 2
                assert window.scope[2] == "样片" and window.view_grid == grid
                if not window.current_page or len(window.chosen.rows) != 2 or not window.selected:
                    return
                top = window.browse_top()
                anchor_index = next((
                    index for index, row in window.files.rows.indexed()
                    if [row["id"], row["path"]] == saved["anchor"]
                ), -1)
                visible = window.gallery.columns if grid else window.files.GetCountPerPage()
                if anchor_index != saved["top"] + 180 or not top <= anchor_index < top + visible:
                    return
                assert window.search.GetValue() == "样片"
                assert window.current_page.query["kind"] == "document" and window.current_page.query["sort"] == "name"
                assert {tuple(value) for value in saved["selected"]} == {
                    (row["id"], row["path"]) for row in window.chosen.rows.values()
                }
                assert [window.selected["id"], window.selected["path"]] == saved["active"]
                finish(top=top, anchor=anchor_index, selection=len(window.chosen.rows))
            elif phase == "启动":
                window.connect_library(source)
                phase = "等待目录"
            elif phase == "等待目录" and window.current_root() and len(window.files.rows) == 420:
                root = window.current_root()
                window.navigate_scope(("folder", root["id"], "样片"))
                phase = "设置视图"
            elif phase == "设置视图":
                from desktop.native_window import KINDS, SORTS

                window.search.ChangeValue("样片")
                window.kind.SetSelection(list(KINDS).index("document"))
                window.sort.SetSelection(list(SORTS).index("name"))
                if window.view_grid != grid:
                    window.toggle_view()
                window.filter_changed()
                phase = "向下滚动"
            elif phase == "向下滚动":
                (window.gallery if grid else window.files).scroll_to(320)
                phase = "选择素材"
            elif phase == "选择素材":
                top = window.browse_top()
                if top < 300 or not all(window.files.rows.get(index) for index in (top, top + 1, top + 2)):
                    return
                window.gallery_select({top + 1, top + 2}, top + 2)
                window.write_workspace()
                value = window.workspace.read()["browse_position"]
                assert value["anchor"] and len(value["selected"]) == 2 and value["active"]
                finish(top=value["top"], selection=len(value["selected"]))
        except Exception:
            finish(traceback.format_exc())

    window.Bind(wx.EVT_TIMER, step, timer)
    timer.Start(50)


def install_workspace(window, result_path, mode):
    shared_source = os.environ.get("SUCAIYU_SMOKE_WORKSPACE_SOURCE")
    source = Path(shared_source or result_path.parent / "项目素材")
    disconnected = source.with_name("模拟断开的项目素材")
    timer = wx.Timer(window)
    phase = "启动"
    checked = []
    since = time.monotonic()

    def advance(check, next_phase):
        nonlocal phase, since
        checked.append(check)
        phase = next_phase
        since = time.monotonic()

    def finish(error=None):
        timer.Stop()
        result_path.write_text(
            json.dumps(
                {
                    "ok": error is None,
                    "mode": mode,
                    "phase": phase,
                    "checked": checked,
                    "error": error,
                    "pid": os.getpid(),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        window.Close()

    def step(event):
        try:
            assert time.monotonic() - since < 16, (
                window.scope,
                window.GetStatusBar().GetStatusText(),
            )
            if not window.summary or window.loading_catalog:
                return
            if mode == "save":
                if phase == "启动":
                    assert not window.files.rows and window.empty_connect.IsShown()
                    window.connect_library(str(source))
                    advance("空素材库提供首次连接入口", "连接")
                elif (
                    phase == "连接"
                    and len(window.files.rows) == 9
                    and not window.scan_id
                ):
                    identifier, root = next(iter(window.root_items.items()))
                    assert window.scope == ("folder", identifier, "")
                    assert window.include_children.GetValue() and not window.empty_connect.IsShown()
                    assert "连接其他文件夹" in window.command_items["connect"][0].GetItemLabel()
                    window.tree.Expand(window.tree.item(root))
                    for order, expected in (
                        ("name-asc", ["2活动", "A共享", "交付", "目录2", "目录10"]),
                        ("name-desc", ["目录10", "目录2", "交付", "A共享", "2活动"]),
                        ("count-asc", ["2活动", "A共享", "目录2", "交付", "目录10"]),
                        ("count-desc", ["目录10", "交付", "2活动", "A共享", "目录2"]),
                    ):
                        window.set_folder_sort(order)
                        root = window.root_items[identifier]
                        assert window.tree.IsExpanded(window.tree.item(root))
                        labels = [child.scope[2] for child in window.tree.model.children_of(root)]
                        assert labels == expected, (order, labels)
                    delivery = window.directory_items[(identifier, "交付")]
                    window.tree.Expand(window.tree.item(delivery))
                    archive = window.directory_items[(identifier, "交付/归档")]
                    counts = {root: "9", delivery: "2", archive: "1"}
                    for row, text in counts.items():
                        item = window.tree.item(row)
                        assert window.tree.model.GetValue(item, 0).GetText() == row.label
                        assert window.tree.model.GetValue(item, 1) == text
                    assert delivery.label == "交付" and archive.label == "归档"
                    renderer = window.tree.count_column.GetRenderer()
                    assert renderer.GetAlignment() & wx.ALIGN_RIGHT
                    assert window.tree.name_column.GetRenderer().GetEllipsizeMode() == wx.ELLIPSIZE_END
                    window.tree.Expand(window.tree.item(window.directory_items[(identifier, "目录10")]))
                    will_collapse = window.directory_items[(identifier, "A共享")]
                    window.tree.Expand(window.tree.item(will_collapse))
                    window.tree.Collapse(window.tree.item(will_collapse))
                    window.include_children.SetValue(False)
                    select_tree_row(window, delivery)
                    advance("连接后进入素材库，目录排序、展开和计数正确", "选择子目录")
                elif phase == "选择子目录" and len(window.files.rows) == 1:
                    assert window.heading.GetLabel() == "交付"
                    window.zoom.SetValue(242)
                    window.zoom_changed()
                    window.set_card_option("size", True)
                    window.set_card_option("dimensions", True)
                    window.set_card_option("duration", True)
                    window.include_children.SetValue(True)
                    window.filter_changed()
                    window.toggle_view()
                    advance("选择子目录并切换列表视图", "关闭")
                elif phase == "关闭" and len(window.files.rows) == 2:
                    assert not window.view_grid
                    nav, middle = window.navigation_split, window.browse_area
                    previous_name_width = window.tree.name_column.GetWidth()
                    count_width = window.tree.count_column.GetWidth()
                    drag_sash(nav, nav.FromDIP(180))
                    window.tree.fit_columns()
                    assert window.tree.name_column.GetWidth() < previous_name_width
                    assert window.tree.count_column.GetWidth() == count_width
                    identifier = window.scope[1]
                    rectangles = [
                        window.tree.GetItemRect(window.tree.item(window.directory_items[(identifier, path)]), window.tree.count_column)
                        for path in ("", "交付", "交付/归档")
                    ]
                    assert all(rect.width > 0 for rect in rectangles), rectangles
                    assert len({rect.GetRight() for rect in rectangles}) == 1, rectangles
                    drag_sash(nav, nav.FromDIP(264))
                    drag_sash(
                        middle,
                        middle.GetClientSize().width
                        - middle.GetSashSize()
                        - middle.FromDIP(342),
                    )
                    assert window.panel_widths == {"sidebar": 264, "inspector": 342}, (
                        window.panel_widths
                    )
                    window.SetSize(window.FromDIP(wx.Size(900, 570)))
                    advance("分栏调整后缩小窗口", "最小窗口")
                elif phase == "最小窗口" and not window.pane_pending:
                    assert window.panel_widths == {"sidebar": 264, "inspector": 342}, (
                        window.panel_widths
                    )
                    assert side_width(window.browse_area, right=True) < 342
                    chosen = next(index for index, row in window.files.rows.indexed() if row["name"] == "清单.txt")
                    window.gallery_select({chosen}, chosen)
                    window.tag_editor.input.SetValue("关窗前的标签草稿")
                    run_pin_command(window, window.scope, "固定到快速访问")
                    pin = window.pin_rows[(window.current_root()["path"], "交付")]
                    assert pin.scope == window.scope and pin.count == 2
                    assert window.tree.IsExpanded(window.tree.item(window.pin_group))
                    advance("窄窗口保留原分栏宽度，关闭时保存标签草稿", "完成")
                    finish()
            elif mode == "remember":
                if phase == "启动":
                    assert window.current_root() and window.scope[2] == "交付"
                    assert window.include_children.GetValue() and len(window.files.rows) in (2, 3)
                    assert window.folder_pins == [(window.current_root()["path"], "交付")]
                    advance("重启恢复上次浏览的子文件夹", "启动补查")
                elif phase == "启动补查" and len(window.files.rows) == 3:
                    names = {row["name"] for _, row in window.files.rows.indexed()}
                    assert names == {"清单重启.txt", "备份.txt", "重启补查.txt"}
                    assert window.selected and window.selected["name"] == "清单重启.txt"
                    assert window.summary["total"] == 10
                    assert window.tag_editor.input.GetValue() == "关窗前的标签草稿"
                    if shared_source:
                        if "同事更新" not in window.selected["tags"] or not window.tag_editor.save_button.IsEnabled():
                            return
                        window.tag_editor.save()
                        advance("确认改名后恢复草稿，并读到另一份 SMB 索引发布的标签", "标签合并")
                        return
                    select_tree_row(window, window.nav_items[("all", None, "")])
                    advance("重启后台补查当前目录，保留递归设置和改名后的选中素材", "保存素材库")
                elif phase == "标签合并" and window.selected and "关窗前的标签草稿" in window.selected["tags"]:
                    assert "同事更新" in window.selected["tags"]
                    window.tag_editor.input.SetValue(window.selected["tags"] + ", 再次补充的草稿")
                    select_tree_row(window, window.nav_items[("all", None, "")])
                    advance("提交恢复的草稿后保留本机和同事两份改动", "保存素材库")
                elif phase == "保存素材库":
                    assert window.scope[0] == "all"
                    window.schedule_workspace()
                    pending_save = window.workspace_timer
                    window.write_workspace()
                    assert not pending_save.IsRunning()
                    assert window.workspace.read()["last_library"] == window.summary["roots"][0]["path"]
                    advance("从全部素材退出，保存最近使用的素材库", "完成")
                    finish()
            elif phase == "启动":
                root = window.current_root()
                assert root and window.scope[2] == ""
                if window.root_monitor.status(root) is not False:
                    return
                assert window.retry_library.IsShown() and not window.empty_connect.IsShown()
                retry = wx.CommandEvent(wx.EVT_BUTTON.typeId, window.retry_library.GetId())
                window.retry_library.ProcessWindowEvent(retry)
                assert "重新检查" in window.GetStatusBar().GetStatusText()
                assert window.current_root() == root and len(window.files.rows) == 10
                pin = window.pin_rows[(root["path"], "交付")]
                assert "离线" in pin.label and pin.scope == ("folder", root["id"], "交付")
                select_tree_row(window, pin)
                advance("重启恢复固定入口，离线时也能打开已索引的目录", "离线目录")
            elif phase == "离线目录":
                root = window.current_root()
                assert root and window.scope[2] == "交付"
                assert window.folder_sort == "count-desc"
                assert not window.view_grid and window.include_children.GetValue()
                assert window.gallery.thumbnail_size == window.zoom.GetValue() == 242
                assert all(
                    window.card_options[key]
                    for key in ("size", "dimensions", "duration")
                )
                if window.root_monitor.status(root) is not False or window.pane_pending:
                    return
                assert side_width(window.navigation_split) == 264
                assert side_width(window.browse_area, right=True) == 342
                assert window.tree.IsExpanded(
                    window.tree.item(window.directory_items[(root["id"], "目录10")])
                )
                assert not window.tree.IsExpanded(
                    window.tree.item(window.directory_items[(root["id"], "A共享")])
                )
                assert (
                    len(window.files.rows) == 3
                    and "离线" in window.scope_meta.GetLabel()
                )
                stable = next(index for index, row in window.files.rows.indexed() if row["name"] == "清单重启.txt")
                window.gallery_select({stable}, stable)
                assert window.edit.IsEnabled() and not window.tag_editor.save_button.IsEnabled()
                assert ("再次补充的草稿" if shared_source else "关窗前的标签草稿") in window.edit.GetValue()
                window.edit.SetValue(window.edit.GetValue() + ", 离线补写")
                assert "离线草稿" in window.tag_editor.note.GetLabel()
                assert window.tag_editor.favorite_button.IsEnabled()
                window.favorite()
                advance("重启恢复目录展开、分栏宽度和排序；离线索引可查看", "离线收藏")
            elif (
                phase == "离线收藏"
                and not window.loading_catalog
                and window.selected["favorite"]
            ):
                assert window.edit.IsEnabled() and not window.tag_editor.save_button.IsEnabled()
                assert window.tag_editor.favorite_button.GetLabel() == "已收藏"
                select_tree_row(window, window.nav_items[("all", None, "")])
                advance("目录离线仍可更新个人收藏", "聚合离线")
            elif phase == "聚合离线":
                assert window.scope[0] == "all" and not window.files.rows
                assert "离线" in window.library_counts.GetLabel()
                root = window.summary["roots"][0]
                window.navigate_scope(("folder", root["id"], "交付"))
                advance("离线内容不混入全部素材", "恢复离线目录")
            elif phase == "恢复离线目录" and len(window.files.rows) == 3:
                window.include_children.SetValue(False)
                window.filter_changed()
                advance("离线时切换为只看直属素材", "直属离线")
            elif phase == "直属离线" and len(window.files.rows) == 2:
                stable = next(index for index, row in window.files.rows.indexed() if row["name"] == "清单重启.txt")
                window.gallery_select({stable}, stable)
                assert "离线补写" in window.edit.GetValue()
                window.write_workspace()
                source_key = window.current_root()["path"]
                pending = [
                    row["Recursive"] for row in window.workspace.read()["pending_source_recovery"]
                    if row["Source"] == source_key and row["Folder"] == "交付"
                ]
                assert pending == [True]
                delivery = disconnected / "交付"
                (delivery / "清单重启.txt").rename(delivery / "清单改名.txt")
                (delivery / "归档" / "备份.txt").unlink()
                for name in ("断线新增.txt", "断线续传.txt"):
                    (disconnected / "交付" / "归档" / name).write_text("断线变化", encoding="utf-8")
                (disconnected / "目录10" / "未查看.txt").write_text("其他目录的变化", encoding="utf-8")
                disconnected.rename(source)
                advance("断线待补查写入工作区，保留原选中素材", "自动补查")
            elif phase == "自动补查" and window.summary["total"] == 11 and not window.scan_id:
                assert window.scope[2] == "交付" and not window.retry_library.IsShown()
                assert not window.include_children.GetValue()
                assert window.selected["name"] == "清单改名.txt" and window.selected["favorite"]
                assert "离线补写" in window.edit.GetValue()
                names = {row["name"] for _, row in window.files.rows.indexed()}
                assert {"清单改名.txt", "重启补查.txt"} == names
                source_key = window.current_root()["path"]
                assert set(window.pending_source_recovery) == {(source_key, "", True)}
                window.include_children.SetValue(True)
                window.filter_changed()
                advance("重连后保留直属视图及离线标签草稿", "检查递归索引")
            elif phase == "检查递归索引" and len(window.files.rows) == 4:
                names = {row["name"] for _, row in window.files.rows.indexed()}
                assert {"清单改名.txt", "重启补查.txt", "断线新增.txt", "断线续传.txt"} == names
                select_tree_row(window, window.nav_items[("all", None, "")])
                advance("切换回递归视图时深层素材已补查", "自动重连")
            elif phase == "自动重连" and len(window.files.rows) == 11:
                assert "离线" not in window.library_counts.GetLabel()
                identifier, item = next(iter(window.root_items.items()))
                select_tree_row(window, item)
                window.disconnect_root(identifier)
                advance("目录恢复后自动重新出现在全部素材", "移除")
            elif phase == "移除" and not window.root_items:
                assert window.scope[0] == "all" and not window.files.rows
                assert not window.pending_source_recovery and window.last_library is None
                assert window.empty_connect.IsShown()
                assert len(window.pin_rows) == 1
                pin = next(iter(window.pin_rows.values()))
                assert "未连接" in pin.label and pin.scope is None
                window.set_folder_pin(pin.pin, False)
                assert window.pin_group is None
                assert (source / "交付" / "清单改名.txt").is_file()
                advance("移除索引后显示入口未连接，取消固定后原文件仍在", "完成")
                finish()
        except Exception:
            finish(traceback.format_exc())

    window.Bind(wx.EVT_TIMER, step, timer)
    timer.Start(50)


def install_progressive_playback(window, result_path):
    import sys
    from concurrent.futures import Future
    from urllib.parse import urlsplit
    from desktop import native_player, playback_streams
    from desktop.native_style import MAC

    source = Path(os.environ["SUCAIYU_SMOKE_PLAYBACK"])
    local_source = Path(os.environ.get("SUCAIYU_SMOKE_PLAYBACK_LOCAL", str(source)))
    player = window.inline
    player.view.volume.SetValue(0)
    timer = wx.Timer(window)
    phase, since = "启动", time.monotonic()
    checked = []
    create = native_player.create_player
    run_segments = playback_streams.run_segments
    if os.environ.get("SUCAIYU_SMOKE_BUNDLED_MEDIA"):
        target = "win-x64" if sys.platform == "win32" else "mac-arm64"
        binary = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
        expected = Path(sys._MEIPASS) / "vendor" / target / "ffmpeg" / binary
        decoder = playback_streams.ffmpeg()
        if not expected.is_file() or not decoder or Path(decoder).resolve() != expected.resolve():
            raise RuntimeError("程序未选用安装目录里的 FFmpeg")
        checked.append("实际选用随应用提供的 FFmpeg")
    held = threading.Event()
    copy_listener = threading.Event()

    class SlowCopy(Future):
        def add_done_callback(self, callback):
            super().add_done_callback(callback)
            copy_listener.set()

    stalled_copy = SlowCopy()
    force_incompatible = {"audio", "video"}
    streams = None
    original_information = original_copy = None
    old_lease = None
    started = 0
    timings = {}
    target = 0
    offsets = []
    borrowed_engine = None

    def staged(arguments, publish, cancelled, *, report_duration):
        published = 0
        if "-ss" in arguments:
            assert arguments.index("-ss") < arguments.index("-i")
            offsets.append(round(float(arguments[arguments.index("-ss") + 1]) * 1000))

        def expose(name, duration):
            nonlocal published
            publish(name, duration)
            published += 1
            if published == 7:
                deadline = time.monotonic() + 15
                while not held.is_set() and not cancelled() and time.monotonic() < deadline:
                    time.sleep(.02)

        return run_segments(arguments, expose, cancelled, report_duration=report_duration)

    class SimulatedClock:
        def __init__(self, surface, location, notify):
            self.surface = surface
            self.started = None
            self.closed = False
            self.paused = None
            self.length = 0

            def open_playlist():
                try:
                    manifest = window.service.request(urlsplit(location).path, binary=True)
                except (OSError, RuntimeError):
                    return
                if not self.closed and b"#EXTINF" in manifest:
                    self.length = round(1000 * sum(
                        float(line.split(b":", 1)[1].rstrip(b","))
                        for line in manifest.splitlines() if line.startswith(b"#EXTINF:")
                    ))
                    self.started = time.monotonic() + .08
                    notify()

            threading.Thread(target=open_playlist, daemon=True).start()

        def duration(self):
            return self.length

        def position(self):
            if self.paused is not None:
                return self.paused
            return max(0, round((time.monotonic() - self.started) * 1000)) if self.started else 0

        def playing(self):
            return self.started is not None and not self.closed and self.paused is None

        def pause(self):
            self.paused = self.position()

        def play(self):
            self.started = time.monotonic() - self.position() / 1000
            self.paused = None

        def seek(self, milliseconds):
            if self.paused is None:
                self.started = time.monotonic() - milliseconds / 1000
            else:
                self.paused = milliseconds
            return True

        def volume(self, level):
            pass

        def refresh(self):
            pass

        def attach(self, surface):
            self.surface = surface
            return True

        def close(self):
            self.closed = True

    def choose_engine(surface, path, video, volume, notify):
        if str(path).startswith("http://127.0.0.1:"):
            if not MAC:
                return SimulatedClock(surface, str(path), notify)
        elif ("video" if video else "audio") in force_incompatible:
            raise OSError("模拟系统原编码不可用")
        elif not MAC and source != local_source and Path(path).is_relative_to(source):
            # 分段解码仍读取 SMB。Windows 的原文件播放走同一份测试样片的本地路径。
            path = local_source / Path(path).relative_to(source)
        return create(surface, path, video, volume, notify)

    def advance(check, destination):
        nonlocal since, phase
        checked.append(check)
        phase, since = destination, time.monotonic()

    def finish(error=None):
        timer.Stop()
        held.set()
        native_player.create_player = create
        playback_streams.run_segments = run_segments
        if streams is not None:
            window.service.streams = streams
            window.service.information = original_information
            window.service.queue_playback_copy = original_copy
        result_path.write_text(
            json.dumps(
                {"ok": error is None, "phase": phase, "checked": checked,
                 "timings_ms": timings, "system_stream_player": MAC,
                 "stream_source": "local" if source == local_source else "loopback-smb",
                 "original_player_source": "loopback-smb" if MAC and source != local_source else "local",
                 "error": error},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        window.Close()

    def select(kind):
        index = next(i for i, row in window.files.rows.indexed() if row["kind"] == kind)
        window.gallery_select({index}, index)

    def step(event):
        nonlocal streams, original_information, original_copy, old_lease, started, target
        nonlocal player, borrowed_engine
        try:
            assert time.monotonic() - since < 17, (phase, player.mode, player.view.note.GetLabel())
            if not window.summary or window.loading_catalog:
                return
            if phase == "启动":
                service = window.service
                if service.streams is None:
                    service.streams = playback_streams.PlaybackStreams(service.media)
                    service.http.video_streams = service.streams
                streams = service.streams
                original_information = service.information
                original_copy = service.queue_playback_copy

                def info(row, **options):
                    if options.get("readable") is False:
                        return {}
                    return original_information(row, **options)

                service.information = info
                native_player.create_player = choose_engine
                playback_streams.run_segments = staged
                window.connect_library(str(source))
                advance("打开隔离素材库的音视频样片", "连接")
            elif phase == "连接" and len(window.files.rows) == 2 and not window.scan_id:
                select("video")
                started = time.perf_counter()
                player.begin()
                assert player.view.picture.IsShown() and not player.view.stage.IsShown()
                advance("首帧之前保留封面和预览布局", "视频")
            elif phase == "视频" and player.ready:
                assert player.lease and player.mode == "stream-encode"
                assert player.view.stage.IsShown() and not player.view.picture.IsShown()
                if MAC and getattr(sys, "frozen", False):
                    from desktop.native_macplay import MacPlayer

                    assert isinstance(player.player, MacPlayer) and player.player.first_frame()
                assert not streams.status(player.lease)["complete"]
                timings["video_progressive_ms"] = round((time.perf_counter() - started) * 1000, 1)
                assert player.duration == 12000 and streams.status(player.lease)["available_ms"] < 9000
                player.toggle()
                assert not player.wants_play
                old_lease = player.lease
                player.view.seekbar.SetValue(805)
                player.seek_action()
                assert not streams.status(old_lease)["active"]
                started = time.perf_counter()
                player.view.seekbar.SetValue(850)
                target = player.scaled_position()
                player.seek_action()
                advance("视频首帧显示后，暂停并连续跳到尚未生成的后段", "后段")
            elif phase == "后段" and player.ready:
                assert player.timeline_offset == target and target in offsets and player.duration == 12000
                assert abs(player.last_position - target) < 1400 and not player.player.playing()
                assert player.view.play_button.GetLabel() == "播放"
                timings["unbuffered_seek_ms"] = round((time.perf_counter() - started) * 1000, 1)
                old_lease = player.lease
                borrowed_engine = player.player
                started = time.perf_counter()
                window.open_index(window.list_active)
                assert window.quick_preview.playback is player and window.inline.player is None
                advance("从侧栏打开快速预览时交接正在快进的解码器", "预览交接")
            elif phase == "预览交接" and player.player.playing() and player.view.stage.IsShownOnScreen():
                assert player.player is borrowed_engine and player.lease == old_lease
                assert player.view.stage is window.quick_preview.video_surface
                assert streams.status(old_lease)["active"]
                if not MAC:
                    assert borrowed_engine.surface is window.quick_preview.video_surface
                assert abs(player.last_position - target) < 1500
                timings["quick_reuse_ms"] = round((time.perf_counter() - started) * 1000, 1)
                window.quick_preview.Close()
                assert window.inline is player and player.player is borrowed_engine
                assert player.view.stage is window.inline_stage and not player.wants_play
                if not MAC:
                    assert borrowed_engine.surface is window.inline_stage
                advance("关闭快速预览交回同一播放位置并恢复暂停", "换片交接")
            elif phase == "换片交接" and not borrowed_engine.playing():
                window.open_index(window.list_active)
                audio_index = next(i for i, row in window.files.rows.indexed() if row["kind"] == "audio")
                window.move_quick_preview(audio_index - window.list_active)
                assert window.quick_preview.asset["kind"] == "audio" and window.inline is player
                assert player.player is borrowed_engine and not player.wants_play
                window.quick_preview.Close()
                window.open_index(window.list_active)
                select("audio")
                assert window.quick_preview.playback is player and player.player is borrowed_engine
                assert streams.status(old_lease)["active"]
                window.quick_preview.Close()
                assert not streams.status(old_lease)["active"]
                player = window.inline
                started = time.perf_counter()
                player.begin()
                advance("窗口内换片和主窗口换选分别保留或释放正确的播放地址", "音频")
            elif phase == "音频" and player.ready:
                assert player.lease and player.mode == "stream-audio"
                assert not streams.status(player.lease)["complete"]
                timings["audio_progressive_ms"] = round((time.perf_counter() - started) * 1000, 1)
                audio_engine, audio_lease = player.player, player.lease
                player.set_playing(False)
                window.open_index(window.list_active)
                assert window.quick_preview.playback is player and player.player is audio_engine
                assert player.lease == audio_lease and not window.quick_preview.video_surface.IsShown()
                window.quick_preview.Close()
                assert window.inline is player and player.player is audio_engine and not player.wants_play
                player.clear()
                held.set()
                window.service.streams = None
                window.service.queue_playback_copy = lambda row, client: stalled_copy
                select("video")
                player.begin()
                advance("兼容音频可提前播放并在快速预览中复用同一会话", "旧兼容作业")
            elif phase == "旧兼容作业" and copy_listener.is_set():
                force_incompatible.clear()
                select("audio")
                started = time.perf_counter()
                player.begin()
                advance("模拟上一个文件的完整兼容作业仍未返回", "切到原文件")
            elif phase == "切到原文件" and player.ready:
                assert not stalled_copy.done() and player.mode == "original" and player.row["kind"] == "audio"
                timings["switch_while_copy_ms"] = round((time.perf_counter() - started) * 1000, 1)
                stalled_copy.set_exception(RuntimeError("过期的兼容作业结果"))
                advance("原文件播放不等待旧兼容作业", "过期结果")
            elif phase == "过期结果" and time.monotonic() - since >= .15:
                assert player.ready and player.mode == "original" and "过期" not in player.view.note.GetLabel()
                window.service.streams = streams
                window.service.queue_playback_copy = original_copy
                target = 7000
                player.seek_to(target)
                player.toggle()
                advance("旧作业完成不会覆盖已播放的素材", "模拟解码中断")
            elif phase == "模拟解码中断" and abs(player.last_position - target) <= 240:
                assert not player.wants_play and not player.player.playing()
                player.player.failed = lambda: True
                started = time.perf_counter()
                player.tick()
                advance("在原音频中途暂停，模拟系统解码器中断", "恢复中段")
            elif phase == "恢复中段" and player.ready:
                assert player.mode == "stream-audio" and player.timeline_offset >= target - 240
                assert abs(player.last_position - target) < 1400 and not player.player.playing()
                assert player.view.seekbar.IsEnabled() and player.view.play_button.GetLabel() == "播放"
                timings["late_recovery_ms"] = round((time.perf_counter() - started) * 1000, 1)
                target = player.last_position
                player.player.failed = lambda: True
                player.tick()
                advance("从中断位置生成兼容音频片段，自动恢复原有暂停状态", "最终兼容")
            elif phase == "最终兼容" and player.ready:
                assert player.mode == "file" and player.timeline_offset == 0
                assert abs(player.last_position - target) <= 240 and not player.player.playing()
                advance("分段播放器也无法解码时，兼容文件仍按原位置和暂停状态打开", "完成")
                finish()
        except Exception:
            finish(traceback.format_exc())

    window.Bind(wx.EVT_TIMER, step, timer)
    timer.Start(45)


def install_thumbnail_cache(window, result_path, mode):
    source = os.environ["SUCAIYU_SMOKE_CACHE_SOURCE"]
    timer = wx.Timer(window)
    phase, since = "启动", time.monotonic()
    gallery = window.gallery
    checked, timings = [], {}
    original_cache_read = original_decode = None
    entered, release = threading.Event(), threading.Event()
    stale_reads, source_reads = [], []
    blocked = set()
    jump_started = 0

    def advance(check, destination):
        nonlocal phase, since
        checked.append(check)
        phase, since = destination, time.monotonic()

    def finish(error=None):
        timer.Stop()
        release.set()
        if original_cache_read:
            window.service.cached_thumbnail = original_cache_read
        if original_decode:
            window.service.thumbnail = original_decode
        result_path.write_text(
            json.dumps(
                {
                    "ok": error is None, "phase": phase, "checked": checked, "error": error,
                    "timings_ms": timings, "obsolete_disk_reads": len(stale_reads),
                    "source_thumbnail_requests": len(source_reads),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        window.Close()

    def covered():
        visible = tuple(gallery.visible())
        return bool(visible) and all(
            (row := window.files.rows.get(index)) and gallery.bitmaps.get(poster_key(row))
            for index in visible
        )

    def step(event):
        nonlocal original_cache_read, original_decode, jump_started
        try:
            limit = 56 if phase == "预热整库" else 12
            assert time.monotonic() - since < limit, (
                phase, window.scope, window.grid_cache.state if window.grid_cache else None,
                tuple(gallery.visible()), len(gallery.bitmaps),
            )
            if not window.summary or window.loading_catalog:
                return
            if mode == "warm":
                if phase == "启动":
                    window.toggle_view()
                    window.connect_library(source)
                    advance("列表视图连接素材库，网格尚未打开任何素材", "连接")
                elif phase == "连接" and window.current_root() and not window.scan_id:
                    window.navigate_scope(("folder", window.scope[1], "先打开的目录"))
                    window.service.thumbnail_focus(())
                    advance("前台没有缩略图请求，独立后台任务仍可填充缓存", "预热整库")
                elif phase == "预热整库":
                    state = window.grid_cache.state
                    if state.get("phase") != "complete" or state.get("total") != 440:
                        return
                    assert state["ready"] == 440 and state["failed"] == 0, state
                    assert not gallery.bitmaps and not window.view_grid
                    if "440/440" not in window.GetStatusBar().GetStatusText(2):
                        return
                    cache = result_path.parent / "index" / "grid-preview-cache"
                    assert sum(1 for _ in cache.glob("*/poster.jpg")) == 440
                    root_id = window.scope[1]
                    jump_started = time.perf_counter()
                    window.navigate_scope(("folder", root_id, "未打开的目录"))
                    window.toggle_view()
                    advance("两个目录的 440 张小尺寸缩略图已在磁盘，包含从未打开的目录", "首次打开")
                elif phase == "首次打开" and covered():
                    timings["unopened_folder"] = round((time.perf_counter() - jump_started) * 1000, 1)
                    jump_started = time.perf_counter()
                    gallery.scroll_to(183)
                    advance("首次打开另一目录直接读已生成的缩略图", "跳到远处")
                elif phase == "跳到远处" and gallery.visible().start >= CHUNK and covered():
                    timings["cold_memory_deep_jump"] = round((time.perf_counter() - jump_started) * 1000, 1)
                    advance("跳到下一索引段后，可见素材批量从磁盘显示", "完成")
                    finish()
                return

            if phase == "启动":
                root = window.current_root()
                if not root or window.root_monitor.status(root) is not False:
                    return
                assert window.scope[2] == "未打开的目录" and window.view_grid
                original_cache_read = window.service.cached_thumbnail
                original_decode = window.service.thumbnail

                def reject_original(row, **options):
                    source_reads.append(row["path"])
                    raise AssertionError("离线时不应读取 NAS 原文件来生成缩略图")

                window.service.thumbnail = reject_original
                # 重启可能已恢复到深处，先回到第一页才能验证后续跳转的取消行为。
                gallery.scroll_to(0)
                advance("重启时素材库已离线，恢复上次的目录", "离线首屏")
            elif phase == "离线首屏" and gallery.visible().start < CHUNK and covered():
                if gallery.disk_work or gallery.disk_draining:
                    return
                blocked.update(
                    window.files.rows.get(index)["path"] for index in gallery.visible()
                )

                def hold_old_batch(row):
                    if row["path"] in blocked and not release.is_set():
                        stale_reads.append(row["path"])
                        entered.set()
                        if not release.wait(6):
                            raise RuntimeError("测试视口未切换")
                    return original_cache_read(row)

                window.service.cached_thumbnail = hold_old_batch
                gallery.bitmaps.clear()
                gallery.fill()
                advance("NAS 离线首屏仍显示完整磁盘缩略图", "旧视口读取")
            elif phase == "旧视口读取" and entered.is_set():
                assert gallery.disk_work
                old = gallery.disk_work
                jump_started = time.perf_counter()
                gallery.scroll_to(183)
                assert old[0].is_set(), "跳转后仍在读取上一批缩略图"
                advance("远距离跳转取消旧视口剩余的磁盘读取", "离线跳转")
            elif phase == "离线跳转" and gallery.visible().start >= CHUNK and covered():
                timings["offline_deep_jump"] = round((time.perf_counter() - jump_started) * 1000, 1)
                assert gallery.disk_draining and not release.is_set()
                assert len(stale_reads) == 1 and not source_reads
                advance("旧批次仍卡住时，新视口已显示整屏且全程不读 NAS", "完成")
                finish()
        except Exception:
            finish(traceback.format_exc())

    window.Bind(wx.EVT_TIMER, step, timer)
    timer.Start(20)


def install_system_drop(window, result_path):
    base = result_path.parent
    status = base / "drag-status.json"
    timer = wx.Timer(window)
    since = time.monotonic()
    phase = "启动"
    mailbox = base / "drag-step"

    def point(control, x, y):
        pixel = control.ClientToScreen(wx.Point(x, y))
        return [pixel.x, pixel.y]

    def publish(stage, **values):
        temporary = status.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({"stage": stage, "hwnd": window.GetHandle(), **values}, ensure_ascii=False),
            encoding="utf-8",
        )
        temporary.replace(status)

    def finish(error=None):
        timer.Stop()
        result_path.write_text(
            json.dumps({"ok": error is None, "error": error, "phase": phase}, ensure_ascii=False),
            encoding="utf-8",
        )
        window.Close()

    def step(event):
        nonlocal phase
        try:
            assert time.monotonic() - since < 48, (phase, window.GetStatusBar().GetStatusText())
            if not window.summary or window.loading_catalog:
                return
            if phase == "启动":
                size = window.empty_card.GetClientSize()
                edge = window.listing.GetScreenRect()
                publish(
                    "empty",
                    target=point(window.empty_card, size.width // 2, size.height * 3 // 4),
                    partner=[edge.GetRight() + 22, edge.GetTop() + 56],
                )
                phase = "等拖入"
            elif phase == "等拖入" and not window.dropped_folders and window.current_root():
                assert len(window.files.rows) == 2
                window.gallery_select({0, 1}, 0)
                rect = window.gallery.rect(0)
                publish("grid", target=point(window.gallery, rect.x + 15, rect.y + 25))
                phase = "等列表"
            elif phase == "等列表" and mailbox.is_file():
                window.toggle_view()
                phase = "列表位置"
            elif phase == "列表位置" and window.files.IsShownOnScreen():
                assert len(window.chosen.rows) == 2
                rect = window.files.GetItemRect(window.files.native_index(0))
                if rect.height <= 0:
                    return
                publish("list", target=point(window.files, rect.x + 24, rect.y + rect.height // 2))
                phase = "等回执"
            elif phase == "等回执" and (base / "drag-finished").is_file():
                assert len(window.chosen.rows) == 2, list(window.chosen.rows)
                phase = "完成"
                finish()
        except Exception:
            finish(traceback.format_exc())

    window.Bind(wx.EVT_TIMER, step, timer)
    timer.Start(70)


def install_drag_drop(window, result_path):
    base = (result_path.parent / "拖入样本").resolve()
    first, second = base / "素材一", base / "素材二"
    child, new = first / "现有子目录", first / "新建子目录"
    outside = base / "单独文件.txt"
    for path in (first / "原文件.txt", child / "子目录素材.txt", second / "其他素材.txt", outside):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("拖放样本", encoding="utf-8")
    scans, sent, checked = [], [], []
    timer = wx.Timer(window)
    since, phase = time.monotonic(), "启动"
    post = None
    original_drop_source = wx.DropSource

    class CaptureDrag:
        def __init__(self, control):
            self.control = control
            self.payload = None

        def SetData(self, data):
            self.payload = data

        def DoDragDrop(self, flags):
            assert flags == wx.Drag_CopyOnly
            assert not window.gallery.GetDropTarget().OnDropFiles(0, 0, [str(second)])
            sent.append((self.control, set(self.payload.GetFilenames())))
            return wx.DragCopy

    def advance(check, destination):
        nonlocal since, phase
        checked.append(check)
        phase, since = destination, time.monotonic()

    def finish(error=None):
        timer.Stop()
        wx.DropSource = original_drop_source
        if post:
            window.service.post = post
        result_path.write_text(
            json.dumps({"ok": error is None, "phase": phase, "checked": checked, "error": error}, ensure_ascii=False),
            encoding="utf-8",
        )
        window.Close()

    def drop(area, *paths):
        receiver = area.GetDropTarget()
        assert receiver.OnEnter(0, 0, wx.DragMove) == wx.DragCopy
        assert receiver.OnDropFiles(0, 0, [str(path) for path in paths])
        assert receiver.OnDragOver(0, 0, wx.DragCopy) == wx.DragNone

    def step(event):
        nonlocal post
        try:
            assert time.monotonic() - since < 20, (
                phase, window.scope, len(window.files.rows), window.GetStatusBar().GetStatusText()
            )
            if not window.summary or window.loading_catalog or window.dropped_folders is not None:
                return
            if phase == "启动":
                assert window.empty_card.IsShown() and "拖入" in window.empty_note.GetLabel()
                post = window.service.post

                def track(action, **body):
                    if action == "scan-start":
                        scans.append(body["path"])
                    return post(action, **body)

                window.service.post = track
                drop(window.empty_card, first, child, second, first, outside)
                advance("空白浏览区接收系统文件拖放，始终采用复制效果", "连接")
            elif phase == "连接":
                assert {Path(root["path"]) for root in window.summary["roots"]} == {first, second}
                assert list(map(Path, scans)) == [first, second]
                assert Path(window.current_root()["path"]) == first and len(window.files.rows) == 2
                drop(window.gallery, child)
                advance("批量忽略文件和重复项，只连接顶层目录，并停在第一个库", "已索引子目录")
            elif phase == "已索引子目录":
                assert window.scope[2] == child.name and len(scans) == 2
                (new / "新增素材.txt").parent.mkdir()
                (new / "新增素材.txt").write_text("仅索引新分支", encoding="utf-8")
                drop(window.tree, new)
                advance("拖入已索引的子文件夹，直接打开并保留所属素材库", "新子目录")
            elif phase == "新子目录":
                assert len(window.summary["roots"]) == 2 and len(scans) == 2
                assert window.scope[2] == new.name and len(window.files.rows) == 1
                drop(window.listing, base)
                advance("新子目录只扫描该分支，仍归原素材库", "避免重叠")
            elif phase == "避免重叠":
                assert window.scope[2] == new.name and len(window.summary["roots"]) == 2
                assert "包含已连接" in window.GetStatusBar().GetStatusText()
                drop(window.gallery, first)
                advance("拖入现有库的上级目录时保留原索引", "准备拖出")
            elif phase == "准备拖出" and window.root_monitor.status(window.current_root()) is True:
                assert len(scans) == 2 and len(window.files.rows) == 3
                entries = {i for i, _ in window.files.rows.indexed()}
                assert len(entries) == 3
                wx.DropSource = CaptureDrag
                window.gallery_select(entries, min(entries))
                window.drag_index(min(entries), window.gallery)
                assert sent == [(window.gallery, {str(first / "原文件.txt"), str(child / "子目录素材.txt"), str(new / "新增素材.txt")})]
                window.toggle_view()
                advance("网格多选拖出原文件路径，禁止拖回时误连接自身素材", "列表拖出")
            elif phase == "列表拖出":
                assert not window.view_grid
                index = min(i for i, _ in window.files.rows.indexed())
                window.gallery_select(set(i for i, _ in window.files.rows.indexed()), index)
                native = window.files.native_index(index)
                window.files.EnsureVisible(native)
                rect = window.files.GetItemRect(native)
                mouse(window.files, wx.EVT_LEFT_DOWN, (rect.x + 8, rect.y + rect.height // 2), down=True)
                # 模拟系统列表在开始拖动前先把多选变成单选。
                window.chosen.replace([window.files.rows.get(index)])
                event = wx.ListEvent(wx.EVT_LIST_BEGIN_DRAG.typeId, window.files.GetId())
                event.SetIndex(native)
                window.files.ProcessWindowEvent(event)
                assert sent[-1] == (window.files, sent[0][1]) and len(window.chosen.rows) == 3
                first.rename(base / "离线素材一")
                window.root_monitor.recheck(str(first))
                window.root_monitor.start_due()
                advance("原生列表开始拖动时恢复手势前的多选", "离线")
            elif phase == "离线" and window.root_monitor.status(window.current_root()) is False:
                index = min(i for i, _ in window.files.rows.indexed())
                window.drag_index(index, window.files)
                assert len(sent) == 2 and "离线" in window.GetStatusBar().GetStatusText()
                (base / "离线素材一").rename(first)
                assert (first / "原文件.txt").read_text(encoding="utf-8") == "拖放样本"
                advance("离线无法拖出时给出反馈；源文件保留原内容", "完成")
                finish()
        except Exception:
            finish(traceback.format_exc())

    window.Bind(wx.EVT_TIMER, step, timer)
    timer.Start(65)


def install_smb_connect(window, result_path, mode):
    from desktop import native_smb
    from desktop.native_navigation import SmartFolder

    base = result_path.parent
    opened = Path(os.environ["SUCAIYU_SMOKE_SMB_PARENT"]).resolve(strict=True)
    mount = {"save": "默认挂载", "restore": "备用挂载", "auto": "静默挂载"}[mode]
    address = native_smb.smb_address("SMB://NAS.LOCAL/素材 2026/工作区")
    location = native_smb.smb_address("smb://已验证的名称.local/素材%202026/工作区")
    other = native_smb.smb_address("smb://another.local/素材%202026/工作区")
    calls = []
    checked = []
    timer = wx.Timer(window)
    phase, since = "启动", time.monotonic()
    baseline = None if mode == "save" else json.loads(
        (base / "smb-save.json").read_text(encoding="utf-8")
    )["identity"]

    class SimulatedMount:
        def mount_location(self, path):
            path = Path(path)
            if path == opened / mount and path.is_dir():
                return location
            if path == opened / "默认挂载" and mode != "save":
                return other
            return None

        def mount(self, requested, *, interactive, known_volume):
            assert requested == address
            assert known_volume == (None if mode == "save" else location.volume)
            calls.append(interactive)
            if mode == "restore":
                if len(calls) == 1:
                    raise OSError("模拟系统需要登录")
                if len(calls) == 2:
                    return str(opened / "默认挂载"), other
                if len(calls) == 3:
                    raise native_smb.ConnectionCancelled()
            return str(opened / mount), location

    provider = SimulatedMount()
    native_smb.mac_smb = window.smb_provider = lambda: provider

    def advance(message, destination):
        nonlocal phase, since
        checked.append(message)
        phase, since = destination, time.monotonic()

    def finish(error=None):
        timer.Stop()
        result_path.write_text(
            json.dumps(
                {
                    "ok": error is None, "phase": phase, "checked": checked,
                    "error": error, "attempts": calls, "identity": baseline,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        window.Close()

    def select_original():
        index, item = next(
            (i, row) for i, row in window.files.rows.indexed() if row["name"] == "原文件.txt"
        )
        window.gallery_select({index}, index)
        return item

    def step(event):
        nonlocal baseline
        try:
            status = window.GetStatusBar().GetStatusText()
            assert time.monotonic() - since < 20, (phase, window.scope, status, calls)
            if not window.summary or window.loading_catalog:
                return
            if mode == "save":
                if phase == "启动":
                    assert window.empty_nas.IsShown()
                    window.connect_library("smb://user:secret@nas.local/素材库")
                    assert "删除账号或密码" in window.GetStatusBar().GetStatusText() and not calls
                    window.connect_library(address.url)
                    advance("首次界面可填入 SMB 地址，拒绝保存地址中的凭据", "初次连接")
                elif phase == "初次连接" and window.current_root():
                    root = window.current_root()
                    assert root["smb_address"] == address.url and root["smb_location"] == location.url
                    assert Path(root["path"]) == opened / mount and calls == [True]
                    assert window.heading.GetLabel() == "工作区"
                    assert not window.empty_nas.IsShown()
                    window.navigate_scope(("folder", root["id"], "交付"))
                    advance("系统挂载后进入素材库，记住共享地址和实际挂载的身份", "收藏")
                elif phase == "收藏" and len(window.files.rows) == 1:
                    item = select_original()
                    baseline = {"root": item["root"], "file": item["id"]}
                    run_pin_command(window, window.scope, "固定到快速访问")
                    rule = window.capture_route()
                    smart = SmartFolder("remount-check", "打开原文件", replace(rule, search="原文件"))
                    window.smart_folders[smart.id] = smart
                    window.favorite()
                    advance("保留原子目录和个人收藏供重启校验", "保存")
                elif phase == "保存" and window.selected and window.selected["favorite"]:
                    finish()
                return
            root = window.current_root()
            if not root or window.smb_connecting:
                return
            assert len(window.summary["roots"]) == 1 and root["id"] == baseline["root"]
            assert window.scope[2] == "交付"
            if mode == "restore":
                if phase == "启动" and calls == [False] and "仍离线" in status:
                    assert window.root_monitor.status(root) is False
                    assert Path(root["path"]) == opened / "默认挂载"
                    assert window.retry_library.IsShown()
                    item = select_original()
                    assert item["id"] == baseline["file"] and item["favorite"]
                    window.retry_current_library()
                    advance("重启先静默尝试。需要登录时仍可浏览原索引", "验证其他卷")
                elif phase == "验证其他卷" and len(calls) == 2:
                    assert "不同的共享位置" in status and Path(root["path"]) == opened / "默认挂载"
                    window.retry_current_library()
                    advance("同名挂载属于另一个共享时拒绝替换本机索引", "取消连接")
                elif phase == "取消连接" and len(calls) == 3:
                    assert "已取消连接" in status and Path(root["path"]) == opened / "默认挂载"
                    (base / mount / "交付" / "断线新增.txt").write_text("断线变化", encoding="utf-8")
                    window.retry_current_library()
                    advance("取消系统登录后可再次从原位置重试", "恢复")
            if Path(root["path"]) == opened / mount and window.root_monitor.status(root) is True:
                if window.scan_id or window.scan_pending or len(window.files.rows) != 2:
                    return
                if mode == "restore":
                    assert calls == [False, True, True, True] and phase == "恢复"
                    assert window.selected and window.selected["id"] == baseline["file"]
                else:
                    assert calls == [False]
                item = select_original()
                assert item["id"] == baseline["file"] and item["favorite"]
                assert window.folder_pins == [(root["path"], "交付")]
                assert window.pin_rows[(root["path"], "交付")].scope == window.scope
                smart = window.smart_folders["remount-check"]
                assert smart.rule.source == root["path"] and smart.rule.scope(window.summary, exact=True) == window.scope
                assert (base / "默认挂载" / "其他卷.txt").is_file()
                assert (base / mount / "交付" / "原文件.txt").read_text(encoding="utf-8") == "原文件"
                advance("挂载路径变化后保留收藏、固定入口和智能文件夹的范围", "完成")
                finish()
        except Exception:
            finish(traceback.format_exc())

    window.Bind(wx.EVT_TIMER, step, timer)
    timer.Start(60)


def install_source_watch(window, result_path, opened):
    source = result_path.parent / "监视素材库"
    current = source / "当前"
    disconnected = source.with_name("监视素材库离线")
    for relative in ("当前/标记.txt", "当前/要删除.txt", "当前/内容.txt", "当前/下层/原有.txt", "其他/原有.txt"):
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("原素材", encoding="utf-8")
    timer = wx.Timer(window)
    phase, since = "启动", time.monotonic()
    checked = []
    selected_id = None
    old_selected_path = None
    timings = {}

    def advance(check, next_phase):
        nonlocal phase, since
        checked.append(check)
        timings[phase] = round((time.monotonic() - since) * 1000, 1)
        phase, since = next_phase, time.monotonic()

    def finish(error=None):
        timer.Stop()
        result_path.write_text(
            json.dumps(
                {
                    "ok": error is None, "phase": phase, "checked": checked,
                    "timings_ms": timings, "error": error,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        window.Close()

    def step(event):
        nonlocal selected_id, old_selected_path
        try:
            assert time.monotonic() - since < 21, (
                phase, window.scope, window.watched_scope, window.GetStatusBar().GetStatusText()
            )
            if not window.summary or window.loading_catalog:
                return
            if phase == "启动":
                # 模拟 Mac 的标签定期检查。Windows 的标签通知句柄会阻止移开测试目录。
                if os.name == "nt":
                    window.service.backend.TAG_NOTIFICATIONS.close()
                window.connect_library(opened)
                advance("从窗口连接临时素材库", "连接")
            elif phase == "连接" and window.current_root() and len(window.files.rows) == 5:
                window.include_children.SetValue(False)
                window.navigate_scope(("folder", window.scope[1], "当前"))
                advance("进入正在浏览的子文件夹", "选中")
            elif phase == "选中" and len(window.files.rows) == 3 and window.selection_writable() is False:
                if window.root_monitor.status(window.current_root()) is not True:
                    return
                index, row = next(
                    (i, item) for i, item in window.files.rows.indexed() if item["name"] == "标记.txt"
                )
                selected_id, old_selected_path = row["id"], row["path"]
                window.gallery_select({index}, index)
                window.tag_editor.input.SetValue("未保存的草稿")
                window.favorite()
                advance("选中素材并留下未保存标签", "基线")
            elif phase == "基线" and window.selected and window.selected["favorite"]:
                source_monitor = window.source_monitor
                if not source_monitor.identities.get(Path(old_selected_path)):
                    return
                (current / "标记.txt").rename(current / "改名.txt")
                (current / "要删除.txt").unlink()
                (current / "新增.txt").write_text("新素材", encoding="utf-8")
                (current / "内容.txt").write_text("外部工具覆盖了内容", encoding="utf-8")
                (current / "下层" / "下层的新文件.txt").write_text("子目录变化", encoding="utf-8")
                (source / "其他" / "其他的新文件.txt").write_text("其他分支变化", encoding="utf-8")
                advance("用独立文件操作模拟同事改名、新增、删除和覆盖", "文件变化")
            elif phase == "文件变化":
                names = {row["name"]: row for _, row in window.files.rows.indexed()}
                if set(names) != {"改名.txt", "新增.txt", "内容.txt"}:
                    return
                if names["内容.txt"]["size"] != (current / "内容.txt").stat().st_size:
                    return
                assert window.summary["total"] == 5
                assert window.selected and window.selected["id"] == selected_id
                assert window.selected["name"] == "改名.txt" and window.selected["favorite"]
                assert window.tag_editor.input.GetValue() == "未保存的草稿"
                window.include_children.SetValue(True)
                window.filter_changed()
                advance("当前目录自动更新，改名保留选择、收藏和标签草稿，旁支保持原索引", "子目录变化")
            elif phase == "子目录变化":
                names = {row["name"] for _, row in window.files.rows.indexed()}
                if "下层的新文件.txt" not in names:
                    return
                assert "其他的新文件.txt" not in names and window.summary["total"] == 6
                index = next(i for i, row in window.files.rows.indexed() if row["id"] == selected_id)
                window.gallery_select({index}, index)
                for position in range(105):
                    (source / f"上一级素材{position}.txt").write_text("上一级素材", encoding="utf-8")
                current.rename(source / "移动后")
                advance("递归视图分批发现当前分支深处的新增素材", "目录改名")
            elif phase == "目录改名" and window.scope[2] == "移动后":
                assert window.selected and window.selected["id"] == selected_id
                assert window.tag_editor.input.GetValue() == "未保存的草稿"
                assert window.heading.GetLabel() == "移动后"
                window.navigate_scope(("folder", window.scope[1], "移动后/下层"))
                advance("上级包含大量素材时，仍能跟随正在查看的文件夹改名", "子目录基线")
            elif phase == "子目录基线" and window.scope[2] == "移动后/下层":
                root = window.current_root()
                stamp = ((root["id"], root["path"]), "移动后/下层")
                if (
                    not window.watched_scope or window.watched_scope[2] != "移动后/下层"
                    or stamp not in window.source_monitor.stamps
                ):
                    return
                index, item = next(
                    (index, row) for index, row in window.files.rows.indexed()
                    if row["name"] == "下层的新文件.txt"
                )
                selected_id = item["id"]
                window.gallery_select({index}, index)
                (source / "移动后").rename(source / "上级改名")
                advance("模拟正在浏览的目录的上级改名", "上级改名")
            elif phase == "上级改名" and window.scope[2] == "上级改名/下层":
                assert window.selected and window.selected["id"] == selected_id
                assert window.heading.GetLabel() == "下层"
                (source / "上级改名").rename(source.parent / "移出素材库")
                advance("跟随上级改名，继续停在原来的子目录与选中素材", "目录移除")
            elif phase == "目录移除" and window.scope[2] == "":
                assert all(not row["folder"].startswith("上级改名") for row in window.summary["directories"])
                assert (source.parent / "移出素材库" / "改名.txt").is_file()
                window.include_children.SetValue(False)
                window.navigate_scope(("folder", window.scope[1], "其他"))
                for index in range(260):
                    (source / "其他" / f"批量素材{index}.txt").write_text("素材", encoding="utf-8")
                advance("目录被移走后自动回到上一级，移出的原文件完好", "批量变化")
            elif phase == "批量变化" and len(window.files.rows) == 262 and not window.scan_id:
                assert window.scope[2] == "其他"
                if window.source_watch_pending:
                    return
                index, row = next((i, row) for i, row in window.files.rows.indexed() if row["name"] == "原有.txt")
                selected_id = row["id"]
                window.gallery_select({index}, index)
                source.rename(disconnected)
                advance("超过 256 个变化时仅补查当前目录", "离线保留")
            elif phase == "离线保留" and window.root_monitor.status(window.current_root()) is False:
                assert len(window.files.rows) == 262 and window.scope[2] == "其他"
                assert window.selected and window.selected["id"] == selected_id
                (disconnected / "其他").rename(disconnected / "离线改名")
                (disconnected / "离线改名" / "离线时新增.txt").write_text("离线变化", encoding="utf-8")
                disconnected.rename(source)
                advance("真实目录暂不可访问时保留已索引的素材", "重连补查")
            elif phase == "重连补查" and len(window.files.rows) == 263 and window.scope[2] == "离线改名":
                assert any(row["name"] == "离线时新增.txt" for _, row in window.files.rows.indexed())
                assert window.selected and window.selected["id"] == selected_id
                pin_directory = source / "固定项目" / "子目录"
                pin_directory.mkdir(parents=True)
                (pin_directory / "项目样片.txt").write_text("固定项目素材", encoding="utf-8")
                window.scan_path(window.current_root()["path"], refresh=True)
                advance("重新连接后跟随离线期间的目录改名，保留选中素材并补齐新增文件", "固定旁支")
            elif phase == "固定旁支" and not (window.scan_id or window.scan_pending):
                root = window.current_root()
                if not any(row["folder"] == "固定项目/子目录" for row in window.summary["directories"]):
                    return
                run_pin_command(window, ("folder", root["id"], "固定项目/子目录"), "固定到快速访问")
                assert window.scope[2] == "离线改名"
                (source / "固定项目").rename(source / "固定项目改名")
                advance("从目录菜单固定未打开的深层文件夹，模拟同事改名它的上级", "固定改名")
            elif phase == "固定改名":
                pin = window.pin_rows.get((window.current_root()["path"], "固定项目改名/子目录"))
                if not pin or not pin.scope:
                    return
                assert window.scope[2] == "离线改名" and window.selected["id"] == selected_id
                assert pin.count == 1 and len(window.pin_rows) == 1
                select_tree_row(window, pin)
                advance("后台确认原目录身份，固定入口跳到新路径且保留当前浏览选择", "打开固定")
            elif phase == "打开固定" and len(window.files.rows) == 1:
                assert window.scope[2] == "固定项目改名/子目录"
                assert window.files.rows.get(0)["name"] == "项目样片.txt"
                run_pin_command(window, window.scope, "取消固定")
                assert window.pin_group is None
                assert (source / "固定项目改名" / "子目录" / "项目样片.txt").is_file()
                advance("点击固定入口打开新目录，取消固定仅移除入口", "完成")
                finish()
        except Exception:
            finish(traceback.format_exc())

    window.Bind(wx.EVT_TIMER, step, timer)
    timer.Start(65)


def install_continuous(window, result_path):
    """用稀疏的实际 SQLite 索引验证大型目录，避免生成十二万个原文件。"""
    source = (result_path.parent / "连续浏览素材").resolve()
    source.mkdir()
    total = 120_013
    jumps = iter(
        (
            8200,
            19307,
            28123,
            38811,
            49021,
            56093,
            68205,
            78901,
            87709,
            99203,
            109401,
            120012,
        )
    )
    phase = "启动"
    since = time.monotonic()
    timer = wx.Timer(window)
    target = 0
    offsets = set()
    pinned = None
    seed_done = False
    maximum_cached = 0

    def advance(value):
        nonlocal phase, since
        phase, since = value, time.monotonic()

    def finish(error=None):
        timer.Stop()
        result_path.write_text(
            json.dumps(
                {
                    "ok": error is None,
                    "phase": phase,
                    "error": error,
                    "indexed": total,
                    "max_cached_chunks": maximum_cached,
                    "queried_chunk_offsets": len(offsets),
                    "scroll_top": window.browse_top(),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        window.Close()

    def seed():
        backend = window.service.backend
        with backend.FEATURE_LOCK, backend.db() as connection:
            # 测试数据是单次批量构建。先装载记录，再批量填充统计和全文索引。
            triggers = list(
                connection.execute(
                    "SELECT name, sql FROM sqlite_master WHERE name IN ('catalog_insert','catalog_folder_totals_insert')"
                )
            )
            connection.execute("BEGIN IMMEDIATE")
            for trigger in triggers:
                connection.execute(f'DROP TRIGGER "{trigger["name"]}"')
            cursor = connection.execute(
                "INSERT INTO roots(path) VALUES(?)", (str(source),)
            )
            identifier = cursor.lastrowid
            connection.execute("INSERT INTO directories(root,folder) VALUES(?, '.')", (identifier,))
            connection.executemany(
                "INSERT INTO files(root,path,folder,name,ext,kind,size,modified,missing,name_key) VALUES(?,? ,'.',?,'txt','other',32,0,0,?)",
                (
                    (
                        identifier,
                        str(source / (name := f"Asset-{n:06}.txt")),
                        name,
                        name.lower(),
                    )
                    for n in range(1, total + 1)
                ),
            )
            connection.execute(
                "INSERT INTO catalog_folder_totals VALUES(?,'.',?,?,0)",
                (identifier, total, total * 32),
            )
            connection.execute("INSERT INTO file_search(file_search) VALUES('rebuild')")
            for trigger in triggers:
                connection.execute(trigger["sql"])

    def seeded(result, error):
        nonlocal seed_done
        if error:
            finish(str(error))
        else:
            window.filter_changed()
            seed_done = True

    def step(event):
        nonlocal target, pinned, maximum_cached
        try:
            assert time.monotonic() - since < (60 if phase == "加载首屏" else 15), (
                target,
                window.browse_top(),
                window.GetStatusBar().GetStatusText(),
                window.gallery.scroll_anchor,
                tuple(window.visible_offsets),
            )
            maximum_cached = max(maximum_cached, len(window.files.rows.chunks))
            assert maximum_cached <= MAX_CHUNKS
            if phase == "启动" and window.summary and not window.loading_catalog:
                read = window.service.catalog_items

                def tracked(query):
                    assert query["limit"] <= CHUNK
                    offsets.add(query["offset"])
                    return read(query)

                window.service.catalog_items = tracked
                window.sort.SetSelection(1)
                window.actions.submit(seed, seeded)
                advance("加载首屏")
            elif (
                phase == "加载首屏"
                and seed_done
                and not window.loading_catalog
                and len(window.files.rows) == total
                and window.files.rows.get(0)
            ):
                assert window.files.GetItemCount() == total
                root = next(iter(window.root_items.values()))
                assert window.tree.model.GetValue(window.tree.item(root), 1) == "120,013"
                assert window.tree.count_column.GetWidth() >= window.tree.GetTextExtent("120,013").width
                assert len(offsets) <= 2
                window.gallery.choose(0)
                pinned = window.selected["id"]
                target = next(jumps)
                window.gallery.scroll_to(target)
                advance("连续滚动")
            elif phase == "连续滚动" and window.files.rows.get(target):
                assert target in window.gallery.visible(), (
                    target,
                    window.gallery.visible(),
                )
                assert window.selected["id"] == pinned and pinned in window.chosen.rows
                if target == total - 1:
                    assert window.files.rows.get(target)["name"] == "Asset-120013.txt"
                    assert not window.files.rows.get(0), "远离视口的旧分段没有淘汰"
                    window.open_index(window.gallery.active)
                    assert (
                        window.quick_preview.IsShown()
                        and window.quick_preview.asset["id"] == pinned
                    )
                    window.quick_preview.Close()
                    target = 64_000
                    window.gallery.scroll_to(target)
                    advance("缩放锚点")
                else:
                    target = next(jumps)
                    window.gallery.scroll_to(target)
                    advance("连续滚动")
            elif phase == "缩放锚点" and window.files.rows.get(target):
                window.gallery.choose(target, toggle=True)
                assert len(window.chosen.rows) == 2
                first = window.browse_top()
                old_columns, old_width = (
                    window.gallery.columns,
                    window.gallery.card_width,
                )
                window.zoom.SetValue(120)
                window.zoom_changed()
                window.zoom.SetValue(290)
                window.zoom_changed()
                assert first in window.gallery.visible()
                assert (window.gallery.columns, window.gallery.card_width) != (
                    old_columns,
                    old_width,
                )
                assert len(window.chosen.rows) == 2
                window.toggle_view()
                start = window.files.top_index()
                assert (
                    start <= first < start + max(1, window.files.GetCountPerPage()) + 2
                )
                assert not window.zoom.IsShownOnScreen()
                target = total - 1
                window.files.scroll_to(target)
                advance("列表尾部")
            elif phase == "列表尾部" and window.files.rows.get(target):
                assert (
                    window.files.top_index() + window.files.GetCountPerPage() + 2
                    >= total
                )
                assert window.files.OnGetItemText(target, 0) == "Asset-120013.txt"
                assert len(window.chosen.rows) == 2
                start = window.files.top_index()
                window.toggle_view()
                assert start in window.gallery.visible()
                assert window.zoom.IsShownOnScreen() and window.zoom.GetValue() == 290
                assert maximum_cached == MAX_CHUNKS
                assert (
                    rectangle_indices((0, 0), (180, 120_000), 3, 80, 12, 5, total)
                    is None
                )
                window.select_rectangle(None, False)
                assert len(window.chosen.rows) == 2, "超出选择上限时不改变当前选择"
                assert not window.files.rows.get(1)
                window.select_rectangle((1, 321, total - 1), False)
                advance("读取尚未缓存的框选素材")
            elif phase == "读取尚未缓存的框选素材" and not window.range_loading:
                assert {row["name"] for row in window.chosen.rows.values()} == {
                    "Asset-000002.txt",
                    "Asset-000322.txt",
                    "Asset-120013.txt",
                }
                assert len(offsets) < 48, "浏览过程中加载了过多数据分段"
                advance("完成")
                finish()
        except Exception:
            finish(traceback.format_exc())

    window.Bind(wx.EVT_TIMER, step, timer)
    timer.Start(50)

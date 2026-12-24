"""真实鼠标和键盘冒烟测试，只驱动当前前台的隔离 WinUI 窗口。"""

import argparse
import ctypes
import json
import subprocess
import tempfile
import time
import wave
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path

from smoke_winui import EXECUTABLE


class KeyboardInput(ctypes.Structure):
    _fields_ = [
        ("key", wintypes.WORD),
        ("scan", wintypes.WORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("extra_info", ctypes.c_size_t),
    ]


class MouseInput(ctypes.Structure):
    _fields_ = [
        ("x", wintypes.LONG),
        ("y", wintypes.LONG),
        ("data", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("extra_info", ctypes.c_size_t),
    ]


class InputPayload(ctypes.Union):
    _fields_ = [("keyboard", KeyboardInput), ("mouse", MouseInput)]


class NativeInput(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("payload", InputPayload)]


class Inputs:
    def __init__(self, hwnd):
        self.hwnd = hwnd
        self.api = ctypes.windll.user32
        self.api.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        self.api.GetForegroundWindow.restype = wintypes.HWND
        self.api.WindowFromPoint.argtypes = [wintypes.POINT]
        self.api.WindowFromPoint.restype = wintypes.HWND
        self.api.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        self.api.GetAncestor.restype = wintypes.HWND
        self.api.SendInput.argtypes = [
            wintypes.UINT,
            ctypes.POINTER(NativeInput),
            ctypes.c_int,
        ]
        self.api.SetForegroundWindow(wintypes.HWND(hwnd))

    def check(self, hwnd=None):
        allowed = hwnd if isinstance(hwnd, tuple) else (hwnd or self.hwnd,)
        foreground = self.api.GetForegroundWindow()
        if foreground not in allowed:
            raise RuntimeError(
                f"测试窗口未获得前台，已停止自动输入：{foreground} / {allowed}"
            )

    def activate(self, point):
        if self.api.GetForegroundWindow() == self.hwnd:
            return
        # 仅临时置顶隔离测试窗口，点击前继续检查坐标归属。
        window = wintypes.HWND(self.hwnd)
        self.api.SetWindowPos(window, wintypes.HWND(-1), 0, 0, 0, 0, 0x0013)
        try:
            time.sleep(0.10)
            previous = self.api.GetForegroundWindow()
            self.click(point, foreground=(previous, self.hwnd))
            time.sleep(0.18)
            self.check()
        finally:
            self.api.SetWindowPos(window, wintypes.HWND(-2), 0, 0, 0, 0, 0x0013)

    def move(self, at, *, foreground=None, owner=None, owned_popup=False):
        self.check(foreground)
        hit = self.api.WindowFromPoint(wintypes.POINT(*at))
        window = owner or self.hwnd
        if self.api.GetAncestor(hit, 2) != window and not (
            owned_popup and self.api.GetAncestor(hit, 3) == window
        ):
            raise RuntimeError(f"测试坐标落在其他窗口：{at}")
        left, top, width, height = (
            self.api.GetSystemMetrics(index) for index in (76, 77, 78, 79)
        )
        x = round((at[0] - left) * 65535 / max(1, width - 1))
        y = round((at[1] - top) * 65535 / max(1, height - 1))
        self.api.mouse_event(0xC001, x, y, 0, 0)
        time.sleep(0.045)

    @contextmanager
    def hold(self, key, hwnd=None):
        self.check(hwnd)
        self.api.keybd_event(key, 0, 0, 0)
        try:
            yield
        finally:
            self.api.keybd_event(key, 0, 2, 0)

    def key(self, key, hwnd=None):
        with self.hold(key, hwnd):
            time.sleep(0.035)

    def type_text(self, value):
        self.check()
        utf16 = value.encode("utf-16-le")
        events = []
        for index in range(0, len(utf16), 2):
            code = int.from_bytes(utf16[index : index + 2], "little")
            for flag in (4, 6):
                events.append(
                    NativeInput(
                        1, InputPayload(keyboard=KeyboardInput(0, code, flag, 0, 0))
                    )
                )
        payload = (NativeInput * len(events))(*events)
        if self.api.SendInput(len(events), payload, ctypes.sizeof(NativeInput)) != len(
            events
        ):
            raise RuntimeError("无法向测试窗口输入文本")

    def click(self, at, right=False, foreground=None, *, owned_popup=False):
        self.move(at, foreground=foreground, owned_popup=owned_popup)
        press, release = (8, 16) if right else (2, 4)
        self.api.mouse_event(press, 0, 0, 0, 0)
        time.sleep(0.035)
        self.api.mouse_event(release, 0, 0, 0, 0)

    @contextmanager
    def drag(self, at, hwnd=None, foreground=None):
        self.move(at, foreground=foreground or hwnd, owner=hwnd)
        self.api.mouse_event(2, 0, 0, 0, 0)
        try:
            time.sleep(0.045)
            yield
        finally:
            self.api.mouse_event(4, 0, 0, 0, 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--executable", type=Path, default=EXECUTABLE)
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--search-only", action="store_true", help="验证搜索框和素材结果之间的键盘操作")
    target.add_argument("--preview-layout-only", action="store_true", help="验证双击预览与主窗口分隔线")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="material-winui-input-") as folder:
        base = Path(folder)
        source = base / "键鼠测试"
        source.mkdir()
        for name in ("目录 A", "目录 B"):
            child = source / name
            child.mkdir()
            (child / "目录样本.txt").write_text("隔离目录样本", encoding="utf-8")
        for index in range(90):
            if index == 1:
                with wave.open(str(source / "素材-001.wav"), "wb") as sample:
                    sample.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                    sample.writeframes(bytes(16000 * 2 * 5))
                continue
            (source / f"素材-{index:03}.txt").write_text(
                "隔离键鼠样本", encoding="utf-8"
            )
        report = base / "state.json"
        command = [
            str(args.executable.resolve(strict=True)),
            "--data-dir",
            str(base / "index"),
            "--smoke-mode",
            "input",
            "--smoke-result",
            str(report),
            "--smoke-samples",
            str(source),
        ]
        process = subprocess.Popen(command)
        try:
            verify(process, report, source, search_only=args.search_only, preview_layout_only=args.preview_layout_only)
        finally:
            if process.poll() is None:
                state = read_state(report)
                if hwnd := state.get("hwnd"):
                    ctypes.windll.user32.PostMessageW(wintypes.HWND(hwnd), 0x0010, 0, 0)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)


def read_state(report):
    try:
        return json.loads(report.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def verify(process, report, source, *, search_only=False, preview_layout_only=False):
    def wait(condition, label, timeout=9):
        latest = {}
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            latest = read_state(report)
            if latest.get("ok") is False:
                raise AssertionError(latest["error"])
            if latest and condition(latest):
                print(label, flush=True)
                return latest
            if process.poll() is not None:
                break
            time.sleep(0.075)
        raise AssertionError(f"{label}未通过：{latest}")

    state = wait(
        lambda s: len(s.get("cards", {})) >= 3, "测试窗口显示真实素材卡片", timeout=30
    )
    inputs = Inputs(state["hwnd"])
    time.sleep(0.2)
    inputs.activate(state["cards"]["0"] if search_only or preview_layout_only else state["sidebar"])

    if preview_layout_only:
        def preview_first_asset():
            current = wait(lambda s: s["cards"].get("0") and not s["loading"], "第一张素材卡片可操作")
            point = current["cards"]["0"]
            # 激活窗口时可能已经点过这一张卡片，单击检查要从新的手势开始。
            time.sleep(inputs.api.GetDoubleClickTime() / 1000 + 0.1)
            inputs.click(point)
            wait(lambda s: s["chosen"] == [0] and not s["preview"], "单击只选中素材")
            inputs.key(0x20)
            time.sleep(inputs.api.GetDoubleClickTime() / 1000 + 0.1)
            check = read_state(report)
            assert not check["preview"] and check["original_open_count"] == 0, check
            inputs.click(point)
            inputs.click(point)
            preview = wait(lambda s: s["preview_index"] == 0 and s["original_open_count"] == 0
                           and inputs.api.GetForegroundWindow() == s["preview"], "双击打开应用内预览")
            inputs.key(0x1B, preview["preview"])
            current = wait(lambda s: not s["preview"], "关闭预览后回到素材区")
            inputs.activate(current["cards"]["0"])
            return current

        def move_divider(current, name, horizontal_delta=0, vertical_delta=0):
            x, y = current[name]
            scale = current["scale"]
            with inputs.drag((x, y)):
                for step in range(1, 7):
                    inputs.move((x + round(horizontal_delta * scale * step / 6),
                                 y + round(vertical_delta * scale * step / 6)))

        state = preview_first_asset()
        with inputs.hold(0x11), inputs.hold(0x10):
            inputs.key(0x4C)
        wait(lambda s: s["list_mode"], "切换到素材列表")
        state = preview_first_asset()
        move_divider(state, "sidebar", horizontal_delta=275)
        state = wait(lambda s: s["sidebar_width"] > 485, "文件树可直接拖过旧的宽度上限")
        inputs.key(0x24)
        state = wait(lambda s: abs(s["sidebar_width"] - 224) < 1, "Home 恢复默认文件树宽度")
        move_divider(state, "inspector", horizontal_delta=-275)
        state = wait(lambda s: s["inspector_width"] > 565, "详情栏可直接拖过旧的宽度上限")
        inputs.key(0x24)
        state = wait(lambda s: abs(s["inspector_width"] - 304) < 1, "Home 恢复默认详情栏宽度")
        start = state["directory_height"]
        move_divider(state, "tag_divider", vertical_delta=-42)
        state = wait(lambda s: abs(s["directory_height"] - start + 42) < 5
                     and abs(s["tag_divider"][1] - s["tag_boundary"]) <= 1, "目录与标签的分隔线随鼠标移动")
        inputs.key(0x24)
        state = wait(lambda s: abs(s["directory_height"] - start) < 5, "Home 恢复目录与标签的默认分区")
        inputs.click(state["cards"]["1"])
        state = wait(lambda s: s["chosen"] == [1] and s["preview_height"] > 90, "音频预览高度可操作")
        start = state["preview_height"]
        move_divider(state, "preview_divider", vertical_delta=80)
        wait(lambda s: abs(s["preview_height"] - start - 80) < 5, "预览与详情间的分隔线可拖动")
        return

    if search_only:
        with inputs.hold(0x11):
            inputs.key(0x46)
        wait(lambda s: s["focus_search"], "Ctrl+F 聚焦搜索框")
        inputs.type_text("002")
        inputs.key(0x28)
        wait(lambda s: s["query"] == "002" and s["asset_count"] == 1 and s["chosen"] == [0]
             and not s["loading"] and not s["focus_search"], "向下键提交待搜索词并聚焦第一项")
        inputs.key(0x0D)
        wait(lambda s: s["original_open_count"] == 1 and s["opened_original"], "从首个结果用 Enter 打开原素材")
        with inputs.hold(0x11):
            inputs.key(0x4B)
        wait(lambda s: s["focus_search"], "Ctrl+K 从结果返回搜索框")
        inputs.type_text("没有这个素材")
        inputs.key(0x28)
        wait(lambda s: s["query"] == "没有这个素材" and s["asset_count"] == 0 and s["focus_search"]
             and not s["loading"], "没有匹配项时保留搜索框焦点")
        inputs.key(0x1B)
        wait(lambda s: not s["query"] and s["asset_count"] == 90 and s["focus_search"]
             and not s["loading"], "Esc 清空搜索并恢复浏览")
        return

    state = wait(lambda s: not s["connect_visible"], "已连接窗口收起首次连接入口")
    inputs.click(state["settings"])
    wait(lambda s: s["settings_open"], "齿轮直接打开设置")
    inputs.key(0x1B)
    state = wait(lambda s: not s["settings_open"] and not s["context_menu"], "关闭设置")
    inputs.click(state["library_manage"])
    wait(
        lambda s: (
            s["menu_commands"]
            == ["重新扫描全部素材库", "共享标签状态…", "连接其他文件夹"]
        ),
        "侧栏管理菜单显示整库命令",
    )
    inputs.key(0x1B)
    state = wait(
        lambda s: s["context_menu"] == 0 and s["library_node"], "定位素材库根节点"
    )
    inputs.click(state["library_node"], right=True)
    wait(
        lambda s: (
            s["menu_commands"]
            == [
                "打开素材库",
                "复制文件夹路径",
                "固定到快速访问",
                "重新扫描此素材库",
                "断开此素材库…",
            ]
        ),
        "右键菜单作用于鼠标下的素材库",
    )
    inputs.key(0x1B)
    wait(lambda s: s["context_menu"] == 0, "关闭素材库右键菜单")

    state = wait(lambda s: s["sidebar_tag"], "侧栏显示测试标签")
    inputs.click(state["sidebar_tag"], right=True)
    wait(
        lambda s: s["menu_commands"] == ["查看带此标签的素材", "复制标签"],
        "侧栏标签右键菜单可查看素材或复制标签",
    )
    inputs.key(0x1B)
    state = wait(lambda s: s["context_menu"] == 0, "关闭侧栏标签菜单")

    inputs.click(state["advanced_button"])
    wait(lambda s: s["advanced_open"], "打开高级筛选并聚焦扩展名")
    inputs.type_text("WAV")
    wait(lambda s: (s["advanced_text"] or "").lower() == "wav", "输入完整的扩展名")
    inputs.key(0x0D)
    state = wait(
        lambda s: (
            s["advanced_active"]
            and s["asset_count"] == 1
            and s["smart_save"]
            and not s["loading"]
        ),
        "扩展名精确筛出音频并可保存为智能文件夹",
    )
    inputs.click(state["back_button"])
    wait(
        lambda s: (
            not s["advanced_active"] and s["asset_count"] == 90 and not s["loading"]
        ),
        "后退恢复高级筛选前的结果",
    )

    def search_digits(value):
        with inputs.hold(0x11):
            inputs.key(0x4B)
        wait(lambda s: s["focus_search"], "搜索框获得键盘焦点")
        with inputs.hold(0x11):
            inputs.key(0x41)
        inputs.key(0x08)
        if value:
            inputs.type_text(value)
        inputs.key(0x0D)

    search_digits("002")
    state = wait(
        lambda s: (
            s["query"] == "002"
            and s["asset_count"] == 1
            and s["smart_save"]
            and s["smart_save"][0] <= s["settings"][0] - round(30 * s["scale"])
        ),
        "搜索筛选后可保存为智能文件夹",
    )
    state = wait(lambda s: not s["loading"] and s["cards"].get("0"), "搜索结果已显示")
    inputs.click(state["cards"]["0"], right=True)
    state = wait(lambda s: s["locate_menu"], "搜索结果右键提供素材库内定位")
    inputs.click(state["locate_menu"], owned_popup=True)
    state = wait(
        lambda s: (
            not s["loading"]
            and s["query"] == ""
            and s["asset_count"] == 90
            and s["chosen"] == [2]
            and s["details_title"] == "素材-002.txt"
        ),
        "定位到原目录并选中同一个素材",
    )
    inputs.click(state["back_button"])
    state = wait(
        lambda s: (
            not s["loading"]
            and s["query"] == "002"
            and s["asset_count"] == 1
            and s["chosen"] == [0]
            and s["smart_save"]
        ),
        "返回搜索结果并恢复选择",
    )
    inputs.click(state["smart_save"])
    wait(lambda s: s["smart_dialog"], "新建智能文件夹可输入名称")
    inputs.type_text("1")
    state = wait(lambda s: s["smart_submit"], "智能文件夹名称可保存")
    inputs.click(state["smart_submit"], owned_popup=True)
    state = wait(
        lambda s: (
            s["smart_active"] == "1"
            and s["smart_row"]
            and s["asset_count"] == 1
            and not s["loading"]
        ),
        "保存条件并打开智能文件夹",
    )
    inputs.click(state["back_button"])
    wait(
        lambda s: s["smart_active"] is None and not s["loading"],
        "后退退出智能文件夹视图",
    )
    search_digits("")
    state = wait(
        lambda s: s["asset_count"] == 90 and s["smart_row"] and not s["loading"],
        "退出筛选后智能文件夹仍在侧栏",
    )
    inputs.click(state["smart_row"])
    state = wait(
        lambda s: (
            s["smart_active"] == "1"
            and s["query"] == "002"
            and s["asset_count"] == 1
            and not s["loading"]
        ),
        "侧栏一键重新打开保存的筛选",
    )
    search_digits("001")
    state = wait(
        lambda s: (
            s["title"] == "1（已调整）" and s["query"] == "001" and not s["loading"]
        ),
        "临时调整筛选时能区分已保存的条件",
    )
    inputs.click(state["smart_row"], right=True)
    state = wait(lambda s: s["smart_update"], "提供用当前筛选更新的入口")
    inputs.click(state["smart_update"], owned_popup=True)
    state = wait(
        lambda s: s["title"] == "1" and s["query"] == "001" and not s["context_menu"],
        "更新后使用新的条件",
    )
    inputs.click(state["smart_row"], right=True)
    state = wait(lambda s: s["smart_rename"], "智能文件夹可重命名")
    inputs.click(state["smart_rename"], owned_popup=True)
    wait(lambda s: s["smart_dialog"], "重命名对话框可编辑")
    with inputs.hold(0x11):
        inputs.key(0x41)
    inputs.type_text("2")
    state = wait(lambda s: s["smart_submit"], "新名称可保存")
    inputs.click(state["smart_submit"], owned_popup=True)
    state = wait(
        lambda s: (
            s["smart_active"] == "2" and s["query"] == "001" and s["asset_count"] == 1
        ),
        "更名后保留原筛选结果",
    )
    inputs.click(state["smart_row"], right=True)
    state = wait(lambda s: s["smart_remove"], "智能文件夹右键提供移除入口")
    inputs.click(state["smart_remove"], owned_popup=True)
    wait(
        lambda s: (
            s["smart_count"] == 0
            and s["smart_active"] is None
            and s["asset_count"] == 1
            and not s["loading"]
        ),
        "移除智能文件夹保留匹配的素材",
    )
    search_digits("")
    wait(lambda s: s["asset_count"] == 90 and not s["loading"], "恢复正常目录浏览")

    state = wait(lambda s: len(s["folder_cards"]) == 2, "中央显示两个文件夹卡片")
    inputs.click(state["folder_cards"]["目录 A"])
    state = wait(
        lambda s: (
            s["folder"] == ""
            and s["folder_selected"]
            == s["folder_outlined"]
            == s["details_title"]
            == "目录 A"
            and s["details_heading"] == "文件夹详情"
            and s["chosen"] == []
        ),
        "单击文件夹只选中、高亮并查看详情",
    )
    inputs.key(0x27)
    state = wait(
        lambda s: s["folder_selected"] == "目录 B" and s["folder"] == "",
        "方向键移动文件夹选中项",
    )
    inputs.key(0x0D)
    state = wait(
        lambda s: s["folder"] == "目录 B" and not s["loading"] and s["cards"],
        "Enter 打开选中的文件夹",
    )
    inputs.click(state["cards"]["0"])
    wait(lambda s: s["chosen"] == [0], "进入目录后仍可单击选中素材")
    inputs.key(0x08)
    state = wait(
        lambda s: (
            s["folder"] == "" and s["folder_outlined"] == "目录 B" and not s["loading"]
        ),
        "退格返回上一个浏览位置并恢复文件夹选择",
    )
    (source / "目录 A" / "外部更新.txt").write_text("A", encoding="utf-8")
    (source / "目录 B" / "外部更新.txt").write_text("B", encoding="utf-8")
    inputs.click(state["folder_cards"]["目录 A"], right=True)
    state = wait(
        lambda s: (
            s["folder"] == ""
            and s["folder_outlined"] == "目录 A"
            and s["menu_commands"]
            == ["打开文件夹", "复制文件夹路径", "固定到快速访问", "刷新此文件夹"]
            and s["refresh_folder_menu"]
            and s["pin_menu"]
        ),
        "右键选中鼠标所指文件夹并显示它的菜单",
    )
    inputs.click(state["refresh_folder_menu"], owned_popup=True)
    state = wait(
        lambda s: (
            not s["scanning"]
            and s["status"] == "扫描完成 · 已核对 2 项"
            and s["folder"] == ""
            and s["folder_outlined"] == "目录 A"
        ),
        "右键刷新指定文件夹而不离开当前位置",
    )
    inputs.click(state["folder_cards"]["目录 B"])
    inputs.key(0x0D)
    state = wait(
        lambda s: s["folder"] == "目录 B" and not s["loading"] and s["asset_count"] == 1,
        "刷新 A 不写入 B 的外部变化",
    )
    inputs.click(state["back_button"])
    state = wait(lambda s: s["folder"] == "" and not s["loading"] and s["folder_cards"], "回到父目录")
    inputs.click(state["folder_cards"]["目录 A"], right=True)
    state = wait(lambda s: s["pin_menu"], "刷新的目录仍可固定到快速访问")
    inputs.click(state["pin_menu"], owned_popup=True)
    state = wait(
        lambda s: s["folder"] == "" and s["pinned_count"] == 1 and s["pinned_folder"],
        "固定目录后侧栏出现入口，当前浏览位置不变",
    )
    inputs.click(state["pinned_folder"])
    state = wait(
        lambda s: s["folder"] == "目录 A" and not s["loading"] and s["asset_count"] == 2,
        "从快速访问打开目录并看到外部新增素材",
    )
    (source / "目录 A" / "外部更新.txt").unlink()
    inputs.key(0x74)
    state = wait(
        lambda s: s["folder"] == "目录 A" and not s["scanning"] and s["asset_count"] == 1,
        "在目录内按 F5 更新外部删除的素材",
    )
    state = wait(lambda s: s["cards"].get("0"), "待重命名素材已显示")
    inputs.click(state["cards"]["0"], right=True)
    wait(lambda s: "重命名…" in s["menu_commands"], "单选素材右键提供重命名")
    inputs.key(0x1B)
    state = wait(lambda s: not s["context_menu"] and s["cards"].get("0"), "恢复素材选择")
    inputs.click(state["cards"]["0"])
    inputs.key(0x71)
    wait(lambda s: s["rename_input"], "F2 打开重命名并选中文件名")
    inputs.type_text("新目录样本")
    state = wait(lambda s: s["rename_submit"], "可确认原位重命名")
    inputs.click(state["rename_submit"], owned_popup=True)
    state = wait(
        lambda s: (
            not s["loading"] and s["chosen"] == [0]
            and s["details_title"] == "新目录样本.txt" and s["folder"] == "目录 A"
        ),
        "重命名后仍选中原素材并保留扩展名",
    )
    assert (source / "目录 A" / "新目录样本.txt").is_file()
    assert not (source / "目录 A" / "目录样本.txt").exists()
    inputs.click(state["back_button"])
    state = wait(
        lambda s: (
            s["folder_outlined"] == "目录 A" and not s["loading"] and s["pinned_folder"]
        ),
        "快捷入口参与前进和后退",
    )
    inputs.click(state["pinned_folder"], right=True)
    state = wait(
        lambda s: "从快速访问取消固定" in s["menu_commands"] and s["pin_menu"],
        "快捷目录右键提供取消固定",
    )
    inputs.click(state["pin_menu"], owned_popup=True)
    state = wait(
        lambda s: s["pinned_count"] == 0 and not s["context_menu"],
        "取消固定保留目录与素材",
    )
    point = state["folder_cards"]["目录 A"]
    inputs.click(point)
    inputs.click(point)
    state = wait(
        lambda s: s["folder"] == "目录 A" and not s["loading"],
        "鼠标双击进入中央文件夹",
    )
    inputs.click(state["back_button"])
    state = wait(
        lambda s: (
            s["folder"] == "" and s["folder_outlined"] == "目录 A" and not s["loading"]
        ),
        "工具栏后退恢复刚打开的文件夹选择",
    )
    inputs.click(state["forward_button"])
    state = wait(
        lambda s: s["folder"] == "目录 A" and not s["loading"], "工具栏前进返回文件夹"
    )
    inputs.click(state["back_button"])
    state = wait(lambda s: s["folder"] == "" and not s["loading"], "返回素材网格")
    with inputs.hold(0x11), inputs.hold(0x10):
        inputs.key(0x4C)
    state = wait(
        lambda s: (
            s["list_mode"]
            and "目录 A" in s["folder_cards"]
            and s["folder_outlined"] == "目录 A"
        ),
        "列表模式保留同一个文件夹的选择",
    )
    inputs.click(state["folder_cards"]["目录 A"])
    inputs.move(state["drop_target"])
    wait(
        lambda s: s["folder_focus"] == "目录 A" and not s["context_menu"],
        "列表文件夹可获得键盘焦点",
    )
    inputs.key(0x1B)
    wait(
        lambda s: s["folder_selected"] is None and s["folder"] == "",
        "Esc 取消文件夹选择",
    )
    with inputs.hold(0x11), inputs.hold(0x10):
        inputs.key(0x4C)
    wait(lambda s: not s["list_mode"], "切回缩略图模式")

    def card_click(index, *, right=False):
        def location(s):
            point = s.get("cards", {}).get(str(index))
            if not point:
                return None
            return point if s["gallery_a"][1] < point[1] < s["gallery_b"][1] else None

        current = read_state(report) or wait(
            lambda s: "gallery_a" in s, "重新读取测试窗口坐标"
        )
        point = location(current)
        if not point:
            # 焦点移动可能让系统滚动视图，点击前重新取可见卡片的位置。
            left, top = current["gallery_a"]
            right_edge, bottom = current["gallery_b"]
            inputs.move(((left + right_edge) // 2, (top + bottom) // 2))
            inputs.api.mouse_event(0x0800, 0, 0, 1200, 0)
            current = wait(location, "卡片回到可点击范围")
            point = location(current)
        inputs.click(point, right=right)
        return point

    card_click(0)
    wait(lambda s: s["chosen"] == [0], "鼠标单选")
    state = wait(lambda s: "2" in s.get("favorite_buttons", {}), "卡片收藏按钮已显示")
    inputs.click(state["favorite_buttons"]["2"])
    state = wait(
        lambda s: s["favorites"] == [2] and s["chosen"] == [0],
        "真实点击卡片收藏并保留原选择",
    )
    with inputs.hold(0x11):
        card_click(2)
    state = wait(
        lambda s: s["chosen"] == [0, 2] and s["tag_batch_button"], "Ctrl 点击追加"
    )
    inputs.click(state["tag_batch_button"])
    state = wait(
        lambda s: (
            s["menu_commands"] == ["追加标签…", "复制共同标签", "粘贴标签", "移除标签…"]
            and s["tag_remove_menu"]
        ),
        "多选后显示统一的批量标签菜单",
    )
    inputs.click(state["tag_remove_menu"], owned_popup=True)
    state = wait(
        lambda s: s["tag_remove_choice"] and not s["tag_remove_ok"],
        "移除标签对话框要求先选标签",
    )
    inputs.click(state["tag_remove_choice"], owned_popup=True)
    wait(lambda s: s["tag_remove_ok"], "勾选标签后可确认移除")
    inputs.key(0x1B)
    wait(
        lambda s: not s["tag_remove_open"] and s["tagged_selected"] == 2,
        "取消保留两项素材的标签",
    )
    card_click(0)
    wait(lambda s: s["chosen"] == [0], "普通点击清除多选")
    with inputs.hold(0x10):
        card_click(2)
    wait(lambda s: s["chosen"] == [0, 1, 2], "Shift 点击范围")
    with inputs.hold(0x11):
        inputs.key(0x41)
    state = wait(lambda s: len(s["chosen"]) == 90, "Ctrl+A 全选当前范围")
    card_click(0, right=True)
    wait(
        lambda s: (
            len(s["chosen"]) == 90
            and "复制" in s["menu_commands"]
            and "显示更多选项" in s["menu_commands"]
            and "复制文件路径" in s["menu_commands"]
            and "导出原文件…" not in s["menu_commands"]
            and "重新扫描此素材库" not in s["menu_commands"]
        ),
        "右键已选素材保留多选并提供文件复制",
    )
    inputs.key(0x1B)
    state = wait(lambda s: s["context_menu"] == 0, "Esc 关闭素材右键菜单")
    card_click(0)
    card_click(1, right=True)
    wait(lambda s: s["chosen"] == [1] and s["menu_commands"][:2] == ["打开原文件", "打开方式…"]
         and "显示更多选项" in s["menu_commands"], "右键未选素材选中它并提供系统文件操作")
    inputs.key(0x1B)
    wait(lambda s: s["context_menu"] == 0, "关闭单选素材菜单")
    card_click(1)
    with inputs.hold(0x10):
        inputs.key(0x79)
    wait(lambda s: s["chosen"] == [1] and s["menu_commands"][:2] == ["打开原文件", "打开方式…"],
         "Shift+F10 打开当前素材的菜单")
    inputs.key(0x1B)
    wait(lambda s: s["context_menu"] == 0, "关闭键盘打开的文件菜单")
    with inputs.hold(0x11):
        inputs.key(0x43)
    wait(lambda s: s["copied_files"] == 1, "Ctrl+C 将原文件放入 Windows 剪贴板")
    point = card_click(0)
    inputs.click(point)
    state = wait(
        lambda s: (
            s["preview_index"] == 0 and s["original_open_count"] == 0 and inputs.api.GetForegroundWindow() == s["preview"]
        ),
        "双击素材打开应用内快速预览",
    )
    inputs.key(0x27, state["preview"])
    wait(lambda s: s["preview_index"] == 1, "预览方向键切换")
    inputs.key(0x1B, state["preview"])
    state = wait(lambda s: not s["preview"], "Esc 关闭快速预览")
    inputs.activate(state["cards"]["0"])
    card_click(0)
    inputs.key(0x0D)
    wait(lambda s: s["original_open_count"] == 1 and not s["preview"], "Enter 打开选中的原文件")
    with inputs.hold(0x11):
        inputs.key(0x4B)
    state = wait(lambda s: s["focus_search"], "Ctrl+K 聚焦素材搜索")
    card_click(1)
    wait(
        lambda s: s["chosen"] == [1] and not s["audition_state"],
        "单击音频只选中并显示播放控件",
    )
    card_click(1, right=True)
    state = wait(lambda s: s["audition_menu"], "音频菜单提供试听入口")
    inputs.click(state["audition_menu"], owned_popup=True)
    state = wait(lambda s: s["audition_state"] == "Playing", "从菜单开始试听音频")
    card_click(0)
    state = wait(lambda s: s["audition_close"], "离开音频后显示底部试听控件")
    inputs.click(state["audition_close"])
    state = wait(lambda s: not s["audition_close"], "关闭试听底栏")
    x, y = state["sidebar"]
    scale = state["scale"]
    old_width = state["sidebar_width"]
    with inputs.drag((x, y)):
        for step in range(10, 51, 10):
            inputs.move((x + round(step * scale), y))
    state = wait(
        lambda s: abs(s["sidebar_width"] - old_width - 50) < 5, "真实拖动调整分栏"
    )
    state = wait(
        lambda s: (
            s["tag_divider"]
            and abs(s["tag_divider"][1] - s["tag_boundary"]) <= 1
            and abs(s["tag_divider"][1] - s["folder_tree_bottom"]) <= 1
            and s["tag_divider_width"] >= s["tag_section_width"] - 17
            and not s["tag_divider_tooltip"]
        ),
        "可见分隔线贴住目录边界，贯穿侧栏且没有悬停遮挡",
    )
    tx, ty = state["tag_divider"]
    old_height = state["directory_height"]
    with inputs.drag((tx, ty)):
        for step in (-9, -18, -27, -36):
            inputs.move((tx, ty + round(step * scale)))
    state = wait(
        lambda s: (
            abs(s["directory_height"] - old_height + 36) < 5
            and abs(s["tag_divider"][1] - ty + round(36 * scale)) <= 2
            and abs(s["tag_divider"][1] - s["tag_boundary"]) <= 1
        ),
        "直接按住可见分隔线拖动，目录边界随鼠标移动",
    )
    inputs.key(0x26)
    state = wait(
        lambda s: abs(s["directory_height"] - old_height + 48) < 5,
        "上下方向键微调目录与标签边界",
    )
    inputs.key(0x24)
    state = wait(
        lambda s: abs(s["directory_height"] - old_height) < 5,
        "Home 恢复目录和标签分隔比例",
    )
    px, py = state["preview_divider"]
    old_height = state["preview_height"]
    with inputs.drag((px, py)):
        for step in (12, 24, 36, 48):
            inputs.move((px, py + round(step * scale)))
    state = wait(
        lambda s: abs(s["preview_height"] - old_height - 48) < 5,
        "拖动右侧预览下方的分隔条放大预览",
    )
    inputs.key(0x26)
    state = wait(
        lambda s: abs(s["preview_height"] - old_height - 36) < 5,
        "方向键微调预览高度",
    )
    inputs.move(state["drop_target"])
    state = wait(lambda s: not s["context_menu"], "预览分隔条的悬停提示已关闭")
    inputs.click(state["preview_divider"])
    inputs.click(state["preview_divider"])
    state = wait(
        lambda s: abs(s["preview_height"] - old_height) < 5,
        "双击预览分隔条恢复自动大小",
    )
    gx, _ = state["gallery_a"]
    right, bottom = state["gallery_b"]
    start = (right - round(35 * scale), state["cards"]["0"][1])
    finish = (gx + round(12 * scale), bottom - round(12 * scale))
    offset = state["offset"]
    with inputs.drag(start):
        inputs.move(finish)
        wait(
            lambda s: s["marquee"] and s["offset"] > offset + 20, "拖框达到边缘自动滚动"
        )
    wait(lambda s: not s["marquee"] and len(s["chosen"]) > 3, "放开鼠标提交拖框选择")
    verify_drop(inputs, report, source, wait)


def verify_drop(inputs, report, source, wait):
    inputs.api.mouse_event(0x0800, 0, 0, 1200, 0)
    state = wait(lambda s: s["offset"] == 0 and "0" in s["cards"], "滚回顶部准备拖放")
    inputs.click(state["cards"]["0"])
    state = wait(lambda s: s["chosen"] == [0], "拖出准备单个素材")
    incoming = source.parent / "拖入目录"
    incoming.mkdir()
    (incoming / "原文件.txt").write_text("隔离拖入样例", encoding="utf-8")
    receipt = report.with_name("drop.json")
    helper = Path(__file__).with_name("smoke_winui_drop.ps1")
    x = state["gallery_b"][0] + 30
    y = state["gallery_a"][1] + 40
    receiver = subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-STA",
            "-File",
            str(helper),
            "-Directory",
            str(incoming),
            "-Report",
            str(receipt),
            "-Left",
            str(x),
            "-Top",
            str(y),
        ],
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    hwnd = None
    try:
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline and not (target := read_state(receipt)):
            if receiver.poll() is not None:
                raise RuntimeError("独立拖放接收窗口启动失败")
            time.sleep(0.08)
        if not target:
            raise TimeoutError("独立拖放接收窗口未准备好")
        hwnd = target["hwnd"]
        point = target["target"]
        inputs.api.SetForegroundWindow(wintypes.HWND(inputs.hwnd))
        # 非激活接收窗口显示时系统可能短暂没有前台窗口。每个坐标仍校验命中指定进程的窗口。
        isolated_windows = (inputs.hwnd, hwnd, None)
        state = read_state(report)
        inputs.click(state["cards"]["0"], foreground=isolated_windows)
        # 下一次按下是拖动，需跨过 Windows 双击时间，避免打开快速预览。
        time.sleep((inputs.api.GetDoubleClickTime() + 150) / 1000)
        with inputs.drag(state["cards"]["0"], foreground=isolated_windows):
            x, y = state["cards"]["0"]
            inputs.move((x + 28, y + 16), foreground=isolated_windows)
            time.sleep(0.25)
            inputs.move(point, owner=hwnd, foreground=isolated_windows)
            time.sleep(0.35)
        deadline = time.monotonic() + 8
        files = receipt.with_suffix(".json.files")
        while time.monotonic() < deadline and not files.exists():
            time.sleep(0.1)
        if not files.is_file():
            raise AssertionError(f"另一个应用未收到原文件拖放：{read_state(report)}")
        expected = (source / "素材-000.txt").resolve()
        if [
            Path(path).resolve()
            for path in files.read_text(encoding="utf-8").splitlines()
        ] != [expected]:
            raise AssertionError("跨应用拖出的内容不是源素材路径")
        print("独立 Windows 应用收到拖出的原始文件", flush=True)
        time.sleep(0.35)
        with inputs.drag(point, hwnd, foreground=isolated_windows):
            inputs.move(
                (point[0] + 28, point[1] + 16), owner=hwnd, foreground=isolated_windows
            )
            time.sleep(0.25)
            inputs.move(state["drop_target"], foreground=isolated_windows)
            time.sleep(0.35)
        record = receipt.with_suffix(".json.inbound")
        if record.exists():
            print("系统拖入回执：" + record.read_text(encoding="utf-8"), flush=True)
        try:
            wait(
                lambda s: s["title"] == incoming.name,
                "从独立 Windows 应用拖入文件夹并扫描",
            )
        except AssertionError as error:
            helper_state = receipt.with_suffix(".json.drag-state")
            drag_state = (
                helper_state.read_text(encoding="utf-8")
                if helper_state.exists()
                else "未产生系统拖动事件"
            )
            result = record.read_text(encoding="utf-8") if record.exists() else "未启动"
            raise AssertionError(f"{error}\n源窗口：{drag_state} / {result}") from None
    finally:
        if hwnd:
            inputs.api.PostMessageW(wintypes.HWND(hwnd), 0x0010, 0, 0)
        if receiver.poll() is None:
            try:
                receiver.wait(timeout=3)
            except subprocess.TimeoutExpired:
                receiver.kill()
                receiver.wait(timeout=5)


if __name__ == "__main__":
    main()

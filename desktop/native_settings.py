"""桌面设置，沿用现有浏览状态和本机工作区。"""

import wx

from desktop.ai_organizer import MAX_CALLS, organizer_defaults


def show_settings(owner, folder_sorts, card_information, minimum_zoom, maximum_zoom, mac):
    dialog = wx.Dialog(owner, title="设置", style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
    display = wx.Display(max(0, wx.Display.GetFromWindow(owner))).GetClientArea()
    dialog.SetSize(min(570, display.width - 40), min(550, display.height - 48))
    dialog.SetMinSize((min(430, display.width - 40), min(320, display.height - 48)))
    layout = wx.BoxSizer(wx.VERTICAL)
    tabs = wx.Notebook(dialog)
    layout.Add(tabs, 1, wx.EXPAND | wx.ALL, 12)

    def page(name):
        panel = wx.ScrolledWindow(tabs, style=wx.VSCROLL | wx.TAB_TRAVERSAL)
        panel.SetScrollRate(0, 12)
        column = wx.BoxSizer(wx.VERTICAL)
        panel.SetSizer(column)
        tabs.AddPage(panel, name)
        return panel, column

    def add(section, control, expand=True):
        section[1].Add(control, 0, (wx.EXPAND if expand else 0) | wx.ALL, 7)
        return control

    def label(section, text):
        return add(section, wx.StaticText(section[0], label=text))

    def check(section, title, value):
        control = add(section, wx.CheckBox(section[0], label=title), expand=False)
        control.SetValue(value)
        return control

    def choice(section, title, options, index):
        label(section, title)
        control = add(section, wx.Choice(section[0], choices=list(options)))
        control.SetName(title)
        control.SetSelection(index)
        return control

    common = page("常用")
    restore = check(common, "启动时恢复素材库标签页和浏览位置", owner.restore_workspace_on_start)
    label(common, "关闭后，启动时打开上一次使用的素材库根目录。")
    label(common, f"素材中心 {owner.summary.get('version', '')}\nPolyForm Noncommercial 1.0.0 · 仅限非商业用途")

    browse = page("浏览")
    view = choice(browse, "素材视图", ("缩略图", "列表"), int(not owner.view_grid))
    sort_keys = list(folder_sorts)
    order = choice(browse, "文件夹排序", folder_sorts.values(), sort_keys.index(owner.folder_sort))
    label(browse, "缩略图大小")
    size = add(browse, wx.Slider(browse[0], value=owner.zoom.GetValue(), minValue=minimum_zoom, maxValue=maximum_zoom))
    size.SetName("缩略图大小")
    label(browse, "素材卡片显示")
    fields = {key: check(browse, title, owner.card_options[key]) for key, (title, _) in card_information.items()}

    media = page("媒体与缓存")
    thumbnails = check(media, "在后台准备整库缩略图", owner.background_thumbnails)
    label(media, "关闭后台任务后，仍可读取已有缓存\n并按需加载屏幕上的缩略图。")

    libraries = page("素材库")
    roots = owner.summary["roots"]
    for root in roots:
        label(libraries, owner.root_label(root))
        path = wx.TextCtrl(libraries[0], value=root["path"], style=wx.TE_READONLY)
        path.SetName("素材库路径")
        add(libraries, path)
    if not roots:
        label(libraries, "当前没有连接素材库。")
    sync = add(libraries, wx.Button(libraries[0], label="同步共享标签"), expand=False)
    sync.Enable(any(root.get("shared_tags") for root in roots))
    sync_status = label(libraries, "")
    opened = True

    def synced(state, error):
        if not opened:
            return
        if error:
            sync_status.SetLabel(str(error))
        else:
            owner.shared_status(state)
            result = "部分目录同步失败" if state.get("errors") else "同步请求已完成"
            sync_status.SetLabel(f"{result} · 待同步标签 {state.get('pending_tags', 0)}")
        sync.Enable()
        libraries[0].Layout()

    def sync_tags(event):
        sync.Disable()
        sync_status.SetLabel("正在同步…")
        libraries[0].Layout()
        owner.actions.submit(lambda: owner.service.post("sync-tags", force=True, tags_only=True), synced)

    sync.Bind(wx.EVT_BUTTON, sync_tags)

    ai = page("AI 整理")
    label(ai, "接口地址")
    endpoint = add(ai, wx.TextCtrl(ai[0], value=owner.organizer.endpoint))
    endpoint.SetName("接口地址")
    endpoint.SetHint("https://…/v1")
    label(ai, "视觉模型")
    model = add(ai, wx.TextCtrl(ai[0], value=owner.organizer.model))
    model.SetName("视觉模型")
    label(ai, "每批最多调用次数")
    limit = add(ai, wx.SpinCtrl(ai[0], min=0, max=MAX_CALLS, initial=owner.organizer.limit), expand=False)
    limit.SetName("每批最多调用次数")
    share = check(ai, "默认复用团队共享的 AI 建议", owner.organizer.share)
    label(ai, "上限设为 0 时只使用已有建议。\n运行时输入 API 密钥，确认后才会调用模型。")

    keys = page("快捷键")
    cmd = "⌘" if mac else "Ctrl+"
    label(keys, f"{cmd}F    搜索素材\n{cmd}Shift+F    查找文件夹\n"
          f"{'⌘[ / ⌘]' if mac else 'Alt+← / →'}    后退 / 前进\n"
          f"{'⌘↑' if mac else 'Alt+↑'}    返回上一级\n"
          f"{cmd}Shift+L    切换缩略图和列表\nF2    重命名")

    failure = wx.StaticText(dialog)
    failure.Hide()
    layout.Add(failure, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
    buttons = dialog.CreateButtonSizer(wx.OK | wx.CANCEL)
    save = dialog.FindWindow(wx.ID_OK)
    save.SetLabel("保存设置")
    dialog.FindWindow(wx.ID_CANCEL).SetLabel("取消")
    layout.Add(buttons, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
    dialog.SetSizer(layout)
    dialog.CentreOnParent()

    def show_error(error):
        failure.SetLabel(str(error))
        failure.Wrap(max(120, dialog.GetClientSize().width - 24))
        failure.Show()
        dialog.Layout()

    def apply(event):
        try:
            values = organizer_defaults(endpoint.GetValue(), model.GetValue(), limit.GetValue(), share.GetValue())
        except ValueError as error:
            tabs.SetSelection(tabs.FindPage(ai[0]))
            show_error(error)
            return
        owner.restore_workspace_on_start = restore.GetValue()
        if owner.background_thumbnails != thumbnails.GetValue():
            owner.background_thumbnails = thumbnails.GetValue()
            owner.grid_cache.set_enabled(owner.background_thumbnails)
            owner.poll_thumbnail_cache()
        for key, value in values.items():
            setattr(owner.organizer, key, value)
        if owner.view_grid != (view.GetSelection() == 0):
            owner.toggle_view()
        if owner.zoom.GetValue() != size.GetValue():
            owner.zoom.SetValue(size.GetValue())
            owner.zoom_changed()
        owner.set_folder_sort(sort_keys[order.GetSelection()])
        for key, control in fields.items():
            if owner.card_options[key] != control.GetValue():
                owner.set_card_option(key, control.GetValue())
        try:
            owner.write_workspace(report_failure=True)
        except OSError as error:
            show_error(error)
            return
        dialog.EndModal(wx.ID_OK)

    save.Bind(wx.EVT_BUTTON, apply)
    try:
        dialog.ShowModal()
    finally:
        opened = False
        dialog.Destroy()

"""Mac 桌面的可恢复 AI 整理任务入口。"""

from pathlib import Path
import sqlite3

import wx

from desktop.ai_queue import MAX_JOB_CALLS, OrganizerQueue


class OrganizerQueueFlow:
    def __init__(self, organizer):
        self.organizer = organizer
        self.owner = organizer.owner
        self.queue = None
        self.running = False
        self.opened = False

    def start(self, service, directory):
        self.queue = OrganizerQueue(service, directory)

    def close(self):
        if self.queue is not None:
            self.queue.pause()

    def open(self, event=None):
        if self.queue is None or self.opened or self.organizer.busy:
            return
        self.opened = True
        root = self.owner.current_root() if not self.owner.smart_id and not self.owner.trash_active else None
        folder = self.owner.scope[2]
        selected = None
        try:
            while not self.owner.stopped.is_set():
                job, command = self.manager(root, selected)
                selected = job
                if command == "create":
                    created = self.create(root["path"], folder)
                    if created is not None:
                        selected = created["id"]
                elif command in {"run", "retry"}:
                    self.confirm(job, retry=command == "retry")
                elif command == "pause":
                    self.queue.pause(job)
                elif command == "budget":
                    self.budget(job)
                elif command == "review":
                    self.review(job)
                else:
                    break
        except (ValueError, OSError, RuntimeError, sqlite3.Error) as error:
            wx.MessageBox(str(error), "AI 整理任务", wx.OK | wx.ICON_WARNING, self.owner)
        finally:
            self.opened = False

    def manager(self, root, selected):
        jobs = self.queue.list()["jobs"]
        with wx.Dialog(self.owner, title="AI 整理任务") as dialog:
            layout = wx.BoxSizer(wx.VERTICAL)
            gap = dialog.FromDIP(10)
            titles = [f"{Path(job['source']).name or job['source']} / {job['folder']}" if job["folder"]
                      else Path(job["source"]).name or job["source"] for job in jobs]
            choice = wx.Choice(dialog, choices=titles, name="任务")
            if jobs:
                choice.SetSelection(next((index for index, job in enumerate(jobs) if job["id"] == selected), 0))
            layout.Add(choice, 0, wx.EXPAND | wx.ALL, gap)
            state = wx.StaticText(dialog, size=dialog.FromDIP(wx.Size(490, 94)), name="任务进度")
            layout.Add(state, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, gap)
            actions = wx.BoxSizer(wx.HORIZONTAL)
            all_commands = {}
            codes = {}
            for command, label in (("create", "新建"), ("pause", "暂停"), ("review", "审核"),
                                   ("retry", "复查等待项"), ("budget", "调整上限")):
                button = wx.Button(dialog, label=label)
                actions.Add(button, 0, wx.RIGHT, gap)
                button.Bind(wx.EVT_BUTTON, lambda event, code=button.GetId(): dialog.EndModal(code))
                codes[button.GetId()] = command
                all_commands[command] = button
            layout.Add(actions, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, gap)
            start = self.organizer.buttons(dialog, layout, "开始或继续", "关闭")
            all_commands["create"].Enable(root is not None)

            def update(event=None):
                index = choice.GetSelection()
                if index == wx.NOT_FOUND:
                    state.SetLabel("可为当前文件夹及其子目录创建整理任务。" if root else "进入一个素材库或文件夹后即可新建任务。")
                    start.Disable()
                    for command in ("pause", "review", "retry", "budget"):
                        all_commands[command].Disable()
                    return
                data = self.queue.status(jobs[index]["id"])
                items = data["items"]
                current = data["running"]
                busy = self.running or current
                phase = "正在整理" if current else "已遍历目录" if data["scan_complete"] else "等待继续"
                missing, waiting, uncertain, capped = (items.get(key, 0) for key in ("missing", "waiting", "uncertain", "budget"))
                review = items.get("review", 0)
                state.SetLabel(
                    f"{phase} · 已检查 {data['scanned']:,} / {data['total']:,} 项\n"
                    f"已计入 {data['spent']:,} / {data['budget']:,} 次 · 待审核 {review:,} 项\n"
                    f"无封面 {missing:,} · 等待团队 {waiting:,} · 达上限 {capped:,} · 调用结果未确认 {uncertain:,}"
                    + ("\n" + data["last_error"] if data["last_error"] else "")
                )
                state.Wrap(dialog.FromDIP(490))
                all_commands["pause"].Enable(current)
                all_commands["review"].Enable(not busy and review > 0)
                all_commands["retry"].Enable(not busy and missing + waiting + uncertain > 0)
                all_commands["budget"].Enable(not busy)
                start.Enable(not busy and (not data["scan_complete"] or items.get("todo", 0) > 0 or
                                          capped > 0 and data["budget"] > data["spent"]))

            timer = wx.Timer(dialog)
            dialog.Bind(wx.EVT_TIMER, update, timer)
            choice.Bind(wx.EVT_CHOICE, update)
            dialog.SetSizerAndFit(layout)
            update()
            timer.Start(1000)
            try:
                result = dialog.ShowModal()
            finally:
                timer.Stop()
            index = choice.GetSelection()
            return (jobs[index]["id"] if index != wx.NOT_FOUND else None,
                    "run" if result == wx.ID_OK else codes.get(result))

    def create(self, source, folder):
        with wx.Dialog(self.owner, title="新建 AI 整理任务") as dialog:
            layout = wx.BoxSizer(wx.VERTICAL)
            gap = dialog.FromDIP(10)
            scope = wx.StaticText(dialog, label=str(Path(source) / folder) + "\n包含子文件夹中的图片和视频。")
            scope.Wrap(dialog.FromDIP(440))
            layout.Add(scope, 0, wx.EXPAND | wx.ALL, gap)
            endpoint = wx.TextCtrl(dialog, value=self.organizer.endpoint, name="兼容 API 地址")
            endpoint.SetMaxLength(2048)
            model = wx.TextCtrl(dialog, value=self.organizer.model, name="视觉模型")
            model.SetMaxLength(120)
            budget = wx.SpinCtrl(dialog, min=0, max=MAX_JOB_CALLS, initial=self.organizer.limit, name="任务总调用上限")
            for title, control in (("兼容 API 地址", endpoint), ("视觉模型", model), ("任务总调用上限", budget)):
                layout.Add(wx.StaticText(dialog, label=title), 0, wx.LEFT | wx.RIGHT | wx.TOP, gap)
                layout.Add(control, 0, wx.EXPAND | wx.ALL, gap)
            share = wx.CheckBox(dialog, label="复用团队建议")
            share.SetValue(self.organizer.share)
            layout.Add(share, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, gap)
            submit = self.organizer.buttons(dialog, layout, "创建任务")

            def validate(event=None):
                submit.Enable(bool(endpoint.GetValue().strip() and model.GetValue().strip()))

            endpoint.Bind(wx.EVT_TEXT, validate)
            model.Bind(wx.EVT_TEXT, validate)
            validate()
            dialog.SetSizerAndFit(layout)
            if dialog.ShowModal() == wx.ID_OK:
                return self.queue.create(source, folder, endpoint.GetValue(), model.GetValue(), budget.GetValue(), share.GetValue())
        return None

    def confirm(self, identifier, *, retry):
        data = self.queue.status(identifier)
        remaining = data["budget"] - data["spent"]
        with wx.Dialog(self.owner, title="确认任务预算") as dialog:
            layout = wx.BoxSizer(wx.VERTICAL)
            gap = dialog.FromDIP(12)
            message = (f"最多还可调用 {remaining:,} 次。每次发送一张最长边 320 像素的缓存封面。\n接口 {data['endpoint']}"
                       if remaining else "本次仅复用已有建议。")
            title = wx.StaticText(dialog, label=message)
            title.Wrap(dialog.FromDIP(425))
            layout.Add(title, 0, wx.EXPAND | wx.ALL, gap)
            key = None
            if remaining:
                layout.Add(wx.StaticText(dialog, label="API 密钥（本次运行）"), 0, wx.LEFT | wx.RIGHT, gap)
                key = wx.TextCtrl(dialog, style=wx.TE_PASSWORD, name="API 密钥（本次运行）")
                key.SetMaxLength(4096)
                layout.Add(key, 0, wx.EXPAND | wx.ALL, gap)
            note = wx.StaticText(dialog, label="任务会在后台运行。暂停或退出后可继续，结果需审核后才会写入标签。")
            note.Wrap(dialog.FromDIP(425))
            layout.Add(note, 0, wx.EXPAND | wx.ALL, gap)
            self.organizer.buttons(dialog, layout, "继续整理")
            dialog.SetSizerAndFit(layout)
            if dialog.ShowModal() != wx.ID_OK:
                return
            secret = [key.GetValue().strip() if key else ""]
            if key:
                key.ChangeValue("")
        self.running = True
        self.owner.selection_commands()
        self.owner.SetStatusText("AI 整理任务正在后台运行…")
        self.organizer.lane.submit(
            lambda: self.queue.run(identifier, secret.pop(), retry=retry, approved_budget=data["budget"]), self.finished,
        )

    def finished(self, result, error):
        self.running = False
        if self.owner.stopped.is_set():
            return
        self.owner.selection_commands()
        self.owner.SetStatusText(str(error) if error else f"AI 整理已保存进度 · 待审核 {result['items'].get('review', 0):,} 项")

    def budget(self, identifier):
        data = self.queue.status(identifier)
        with wx.NumberEntryDialog(
            self.owner, f"已经计入 {data['spent']:,} 次。", "任务总调用上限", "调整任务预算",
            data["budget"], data["spent"], MAX_JOB_CALLS,
        ) as dialog:
            if dialog.ShowModal() == wx.ID_OK:
                self.queue.set_budget(identifier, dialog.GetValue())

    def review(self, identifier):
        while not self.owner.stopped.is_set():
            page = self.queue.review(identifier)
            choices, _, discard = self.organizer.review(page, persistent=True)
            if not choices:
                return
            result = self.queue.apply(identifier, choices, discard=discard)
            if result["applied"]:
                self.owner.load_catalog(keep=True, notice=f"已为 {result['applied']:,} 项素材追加审核通过的标签")
            if result["changed"]:
                self.owner.SetStatusText(f"有 {result['changed']:,} 项素材已移动或替换，已跳过。")
            if result["errors"]:
                raise ValueError(result["errors"][0])

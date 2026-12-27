"""原生桌面的 AI 整理对话框，推理和共享写入沿用同一后端。"""

from collections import defaultdict
from pathlib import Path

import wx

from desktop.ai_organizer import MAX_CALLS, Organizer
from desktop.native_ai_queue import OrganizerQueueFlow


class OrganizerFlow:
    def __init__(self, owner, directory, lane):
        self.owner = owner
        self.directory = directory
        self.lane = lane
        self.engine = None
        self.endpoint = self.model = ""
        self.limit = 20
        self.share = True
        self.busy = False
        self.progress = self.timer = None
        self.jobs = OrganizerQueueFlow(self)

    def start(self, service):
        self.engine = Organizer(service, self.directory)
        self.jobs.start(service, self.directory)

    def restore(self, preferences):
        for key in ("endpoint", "model"):
            value = preferences.get("organizer_" + key)
            if isinstance(value, str):
                setattr(self, key, value)
        limit = preferences.get("organizer_limit")
        if type(limit) is int and 0 <= limit <= MAX_CALLS:
            self.limit = limit
        self.share = preferences.get("organizer_share") is not False

    def saved(self):
        return {"organizer_endpoint": self.endpoint, "organizer_model": self.model,
                "organizer_limit": self.limit, "organizer_share": self.share}

    def enabled(self, ready, rows):
        return ready and self.engine is not None and not self.busy and not self.jobs.running and 0 < len(rows) <= 5000 and any(
            row["kind"] in ("image", "video") for row in rows
        )

    @staticmethod
    def buttons(dialog, layout, primary, close="取消"):
        buttons = dialog.CreateButtonSizer(wx.OK | wx.CANCEL)
        action = dialog.FindWindow(wx.ID_OK)
        action.SetLabel(primary)
        cancel = dialog.FindWindow(wx.ID_CANCEL)
        cancel.SetLabel(close)
        border = dialog.FromDIP(14)
        layout.Add(buttons, 0, wx.ALIGN_RIGHT | wx.LEFT | wx.RIGHT | wx.BOTTOM, border)
        dialog.SetDefaultItem(cancel)
        return action

    def configuration(self):
        with wx.Dialog(self.owner, title="AI 整理") as dialog:
            border, gap = dialog.FromDIP(14), dialog.FromDIP(8)
            layout = wx.BoxSizer(wx.VERTICAL)
            controls = wx.FlexGridSizer(cols=2, vgap=gap, hgap=gap)
            controls.AddGrowableCol(1)
            endpoint = wx.TextCtrl(dialog, value=self.endpoint, name="兼容模型接口地址")
            endpoint.SetHint("https://服务商地址/v1")
            endpoint.SetMaxLength(2048)
            model = wx.TextCtrl(dialog, value=self.model, name="视觉模型名称")
            model.SetMaxLength(120)
            key = wx.TextCtrl(dialog, style=wx.TE_PASSWORD, name="本次 API 密钥")
            key.SetMaxLength(4096)
            limit = wx.SpinCtrl(dialog, min=0, max=MAX_CALLS, initial=self.limit, name="本批调用上限")
            for text, control in (("兼容模型接口地址", endpoint), ("视觉模型名称", model),
                                  ("本次 API 密钥", key), ("本批调用上限", limit)):
                controls.Add(wx.StaticText(dialog, label=text), 0, wx.ALIGN_CENTER_VERTICAL)
                controls.Add(control, 1, wx.EXPAND)
            endpoint.SetMinSize(dialog.FromDIP(wx.Size(245, -1)))
            layout.Add(controls, 1, wx.EXPAND | wx.ALL, border)
            sharing = wx.CheckBox(dialog, label="在共享素材库内复用识别建议", name="团队建议复用")
            sharing.SetValue(self.share)
            layout.Add(sharing, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, border)
            action = self.buttons(dialog, layout, "预估调用量")

            def validate(event=None):
                action.Enable(bool(endpoint.GetValue().strip() and model.GetValue().strip()))

            endpoint.Bind(wx.EVT_TEXT, validate)
            model.Bind(wx.EVT_TEXT, validate)
            validate()
            dialog.SetSizerAndFit(layout)
            if dialog.ShowModal() != wx.ID_OK:
                return None
            return (endpoint.GetValue().strip(), model.GetValue().strip(), limit.GetValue(), sharing.GetValue(),
                    [key.GetValue().strip()])

    def open(self, event=None):
        if not self.owner.organize_button.IsEnabled() or self.owner.stopped.is_set():
            return
        targets = [{"id": row["id"], "path": row["path"]} for row in self.owner.chosen.rows.values()]
        config = self.configuration()
        if config is None or self.owner.stopped.is_set():
            return
        endpoint, model, limit, share, secret = config
        self.busy = True
        self.owner.selection_commands()
        self.owner.SetStatusText("正在读取本机封面并预估调用量…")
        self.lane.submit(
            lambda: self.engine.prepare(endpoint, model, targets, limit, share=share),
            lambda result, error: self.prepared(result, error, model, limit, share, secret),
        )

    def prepared(self, plan, error, model, limit, share, secret):
        if self.owner.stopped.is_set():
            secret.clear()
            return
        if error:
            secret.clear()
            self.finish(str(error))
            return
        self.endpoint, self.model, self.limit, self.share = plan["endpoint"], model, limit, share
        self.owner.schedule_workspace()
        accepted = self.confirm(plan)
        if not accepted or self.owner.stopped.is_set():
            secret.clear()
            if not self.owner.stopped.is_set():
                self.finish("已取消 AI 整理")
            return
        self.run(plan, secret)

    def confirm(self, plan):
        calls, cached, waiting = (plan[key] for key in ("calls", "cached_assets", "team_waiting_assets"))
        text = [
            f"选中 {plan['selected']} 项，已有 {cached} 项识别结果可复用。",
            f"本批最多调用 {calls} 次，每次发送一张最长边 {plan['poster_pixels']} 像素的缓存封面，"
            f"限制 {plan['output_tokens']} 个输出 token。",
        ]
        if calls:
            text.append(f"模型接口为 {plan['endpoint']}。费用以服务商实际计量为准。")
        if plan["team_enabled"]:
            text.append(f"其中 {plan['team_cached_assets']} 项可复用团队识别。共享库保存封面指纹和待审核建议。")
        for key, note in (("missing", "项尚无本机封面"), ("unsupported", "项属于当前不识别的素材类型"),
                          ("deferred_assets", "项留到后续批次"), ("team_waiting_assets", "项共享状态待确认，本批跳过模型调用")):
            if plan[key]:
                text.append(f"{plan[key]} {note}。")
        with wx.Dialog(self.owner, title="确认识别预算") as dialog:
            layout = wx.BoxSizer(wx.VERTICAL)
            label = wx.StaticText(dialog, label="\n\n".join(text), name="调用预算说明")
            label.Wrap(dialog.FromDIP(366))
            layout.Add(label, 0, wx.EXPAND | wx.ALL, dialog.FromDIP(14))
            primary = "开始识别" if calls else "检查团队建议" if waiting else "查看缓存建议"
            self.buttons(dialog, layout, primary).Enable(bool(calls or cached or waiting))
            dialog.SetSizerAndFit(layout)
            return dialog.ShowModal() == wx.ID_OK

    def run(self, plan, secret):
        identifier = plan["plan"]
        self.progress = dialog = wx.Dialog(self.owner, title="正在识别封面")
        layout = wx.BoxSizer(wx.VERTICAL)
        border = dialog.FromDIP(14)
        layout.Add(wx.StaticText(dialog, label="停止后会保留已经完成的识别结果。"), 0, wx.ALL, border)
        status = wx.StaticText(dialog, label=f"已调用 0 / {plan['calls']} 次", name="模型调用进度")
        layout.Add(status, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, border)
        gauge = wx.Gauge(dialog, range=max(1, plan["calls"]), name="AI 整理进度")
        layout.Add(gauge, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, border)
        stop = wx.Button(dialog, label="停止")
        layout.Add(stop, 0, wx.ALIGN_RIGHT | wx.RIGHT | wx.BOTTOM, border)

        def cancel(event):
            self.engine.cancel(identifier)
            stop.Disable()
            status.SetLabel("正在停止。已发出的请求仍计入调用量。")
            if isinstance(event, wx.CloseEvent):
                if event.CanVeto():
                    event.Veto()
                else:
                    event.Skip()

        def update(event):
            if stop.IsEnabled():
                progress = self.engine.status(identifier)
                gauge.SetValue(progress["completed"])
                status.SetLabel(f"已调用 {progress['attempted']} / {progress['planned']} 次")

        stop.Bind(wx.EVT_BUTTON, cancel)
        dialog.Bind(wx.EVT_CLOSE, cancel)
        self.timer = wx.Timer(dialog)
        dialog.Bind(wx.EVT_TIMER, update, self.timer)
        self.timer.Start(500)
        dialog.SetSizerAndFit(layout)
        dialog.Show()
        self.lane.submit(lambda: self.engine.run(identifier, secret.pop()),
                         lambda result, error: self.recognized(identifier, result, error))

    def recognized(self, identifier, result, error):
        if self.owner.stopped.is_set():
            return
        self.close_progress()
        if error:
            self.finish(str(error))
            return
        choices, status, _ = self.review(result)
        if self.owner.stopped.is_set():
            return
        if not choices:
            self.finish(status)
            return
        self.owner.SetStatusText("正在追加审核通过的标签…")
        self.lane.submit(lambda: self.engine.apply(identifier, choices), self.applied)

    def review(self, result, *, persistent=False):
        entries = [(asset["id"], tag, f"{tag}    ·    {Path(asset['path']).parent.name} / {asset['name']}")
                   for asset in result["suggestions"] for tag in asset["tags"]]
        status = "审核通过的建议将追加到原素材标签。" if persistent else f"已调用 {result['attempted']} 次，生成 {len(entries):,} 条建议。"
        if result.get("cancelled"):
            status += " 已停止。"
        if result.get("team_waiting_assets"):
            status += f" {result['team_waiting_assets']} 项等待团队建议或共享盘恢复。"
        if result.get("errors"):
            status += " " + result["errors"][0]
        if not entries:
            return {}, status, False
        with wx.Dialog(self.owner, title="审核标签建议", style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER) as dialog:
            layout = wx.BoxSizer(wx.VERTICAL)
            border = dialog.FromDIP(14)
            summary = wx.StaticText(dialog, label=status, name="识别结果说明")
            summary.Wrap(dialog.FromDIP(440))
            layout.Add(summary, 0, wx.EXPAND | wx.ALL, border)
            select_all = wx.Button(dialog, label="选择全部建议")
            actions = wx.BoxSizer(wx.HORIZONTAL)
            actions.Add(select_all)
            if persistent:
                discard = wx.Button(dialog, label="跳过本页")
                discard.Bind(wx.EVT_BUTTON, lambda _: dialog.EndModal(wx.ID_NO))
                actions.Add(discard, 0, wx.LEFT, border)
            layout.Add(actions, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, border)
            checklist = wx.CheckListBox(dialog, choices=[entry[2] for entry in entries], name="标签建议")
            checklist.SetMinSize(dialog.FromDIP(wx.Size(440, 248)))
            layout.Add(checklist, 1, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, border)
            apply = self.buttons(dialog, layout, "应用所选", "关闭")
            apply.Disable()

            def check_all(event):
                checklist.SetCheckedItems(range(len(entries)))
                apply.Enable()

            select_all.Bind(wx.EVT_BUTTON, check_all)
            checklist.Bind(wx.EVT_CHECKLISTBOX, lambda event: apply.Enable(bool(checklist.GetCheckedItems())))
            dialog.SetSizerAndFit(layout)
            choices = defaultdict(list)
            action = dialog.ShowModal()
            if action == wx.ID_OK or action == wx.ID_NO and persistent:
                for index in range(len(entries)) if action == wx.ID_NO else checklist.GetCheckedItems():
                    identifier, tag, label = entries[index]
                    choices[str(identifier)].append(tag)
            return choices, status, action == wx.ID_NO

    def applied(self, result, error):
        if self.owner.stopped.is_set():
            return
        if error:
            self.finish(str(error))
            return
        message = f"已为 {result['applied']:,} 项素材追加审核通过的标签"
        if result["errors"]:
            message += "。" + result["errors"][0]
        self.finish(message)
        self.owner.load_catalog(keep=True, notice=message)

    def finish(self, message):
        self.busy = False
        self.owner.SetStatusText(message)
        self.owner.selection_commands()

    def close_progress(self):
        if self.timer is not None:
            self.timer.Stop()
            self.timer = None
        if self.progress is not None:
            self.progress.Destroy()
            self.progress = None

    def close(self):
        self.jobs.close()
        if self.engine is not None:
            self.engine.cancel()
        self.close_progress()

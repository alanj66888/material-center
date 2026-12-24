"""右侧标签编辑器：保存基线独立于后台刷新的素材对象。"""

from dataclasses import dataclass
from hashlib import sha256
import json
import re

import wx

from desktop.native_selection import asset_paths


def tag_values(text):
    return list(
        dict.fromkeys(
            value.strip() for value in re.split("[,，]", text) if value.strip()
        )
    )


def tag_identity(rows):
    return tuple(sorted((row["id"], row["path"]) for row in rows))


def tag_fingerprint(rows):
    versions = [
        (row.get("preview_identity") or row["path"], row["size"], row["modified"])
        for row in sorted(rows, key=lambda row: row["id"])
    ]
    return sha256(json.dumps(versions, ensure_ascii=False).encode("utf-8")).hexdigest()


@dataclass
class TagDraft:
    baseline: str
    text: str
    fingerprint: str
    saving: bool = False
    error: str = ""

    def accept(self, submitted, actual):
        self.saving = False
        if self.text == submitted:
            self.baseline = self.text = actual
            return True
        # 保存过程中又输入了新内容，只移到刚提交的基线，不删除同事新增的标签。
        self.baseline = submitted
        return False


class TagEditor(wx.Panel):
    def __init__(self, parent, owner):
        super().__init__(parent)
        self.owner = owner
        self.targets = []
        self.identity = ()
        self.baseline = ""
        self.fingerprint = ""
        self.drafts = {}
        self.messages = {}
        self.writable = False
        self.pending_favorites = set()
        owner.flat_panels.append(self)
        self.input = wx.TextCtrl(self, style=wx.TE_PROCESS_ENTER)
        self.input.SetName("编辑素材标签")
        self.input.SetHint("标签用逗号分隔，回车保存")
        self.input.SetMinSize(owner.FromDIP(wx.Size(120, 28)))
        self.input.SetMaxLength(2000)
        self.input.Bind(wx.EVT_TEXT, self.changed)
        self.input.Bind(wx.EVT_TEXT_ENTER, self.save)
        self.input.Bind(wx.EVT_KEY_DOWN, self.key_down)
        self.save_button = owner.action_button(self, "保存标签", "tag")
        self.save_button.Bind(wx.EVT_BUTTON, self.save)
        self.favorite_button = owner.action_button(self, "收藏", "favorite")
        self.favorite_button.Bind(wx.EVT_BUTTON, self.favorite)
        self.suggest = owner.action_button(self, "", "more")
        self.suggest.SetName("选择已有标签")
        self.suggest.SetToolTip("从已有标签中选择")
        self.suggest.Bind(wx.EVT_BUTTON, self.show_suggestions)
        self.note = owner.text(
            self,
            "选择素材后编辑标签",
            9,
            "muted",
            style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE,
        )
        self.note.SetToolTip("按 Esc 撤销当前草稿；保存失败时保留输入。")
        layout = wx.BoxSizer(wx.VERTICAL)
        entry = wx.BoxSizer(wx.HORIZONTAL)
        entry.Add(self.input, 1, wx.RIGHT, self.FromDIP(6))
        entry.Add(self.suggest)
        layout.Add(entry, 0, wx.EXPAND | wx.BOTTOM, self.FromDIP(6))
        actions = wx.BoxSizer(wx.HORIZONTAL)
        actions.Add(self.save_button, 1, wx.RIGHT, self.FromDIP(6))
        actions.Add(self.favorite_button, 1)
        layout.Add(actions, 0, wx.EXPAND | wx.BOTTOM, self.FromDIP(4))
        layout.Add(self.note, 0, wx.EXPAND)
        self.SetSizer(layout)

    def present(self, rows, writable, ready):
        identity = tag_identity(rows)
        previous = self.identity
        self.identity, self.targets = identity, rows
        self.writable = writable
        self.baseline = rows[0]["tags"] if len(rows) == 1 else ""
        self.fingerprint = tag_fingerprint(rows) if rows else ""
        draft = self.active_draft()
        value = draft.text if draft else self.baseline
        # 用 ChangeValue 保留事件语义；同一草稿刷新时不动输入位置。
        if value != self.input.GetValue():
            self.input.ChangeValue(value)
        if previous != identity:
            self.input.SetInsertionPointEnd()
        self.input.Enable(ready)
        self.suggest.Enable(ready)
        self.save_button.SetLabel("追加标签" if len(rows) > 1 else "保存标签")
        changed = draft is not None and (
            bool(tag_values(draft.text))
            if len(rows) > 1
            else set(tag_values(draft.text)) != set(tag_values(draft.baseline))
        )
        self.save_button.Enable(writable and changed and not draft.saving)
        single = ready and len(rows) == 1
        self.favorite_button.Enable(single and identity not in self.pending_favorites)
        self.favorite_button.SetLabel(
            "已收藏" if single and rows[0]["favorite"] else "收藏"
        )
        if draft and draft.saving:
            notice = "正在保存标签…"
        elif draft and draft.error:
            notice = "保存失败 · 草稿已保留"
        elif not rows:
            notice = "选择素材后编辑标签"
        elif not ready:
            notice = "正在更新素材…"
        elif not writable:
            notice = "离线草稿 · 重连后保存" if draft and changed else "离线可编辑草稿，重连后保存"
        elif draft and changed:
            remote = len(rows) == 1 and set(tag_values(self.baseline)) != set(
                tag_values(draft.baseline)
            )
            notice = (
                "未保存 · 将合并同事的更新"
                if remote
                else "未保存 · 按回车保存，Esc 撤销"
            )
        else:
            notice = self.messages.get(
                identity,
                "批量追加，保留原有标签"
                if len(rows) > 1
                else "标签用逗号分隔，回车保存",
            )
        self.note.SetLabel(notice)
        self.note.SetToolTip(draft.error if draft and draft.error else notice)

    def active_draft(self):
        draft = self.drafts.get(self.identity)
        return draft if draft and draft.fingerprint == self.fingerprint else None

    def saved_drafts(self):
        return [
            {"targets": targets, "fingerprint": draft.fingerprint,
             "baseline": draft.baseline, "text": draft.text}
            for targets, draft in self.drafts.items() if draft.text != draft.baseline
        ]

    def restore_drafts(self, saved):
        if not isinstance(saved, list):
            return
        for entry in saved:
            if not isinstance(entry, dict):
                continue
            targets = entry.get("targets")
            baseline, text, fingerprint = (entry.get(key) for key in ("baseline", "text", "fingerprint"))
            if (
                not isinstance(targets, list) or not 1 <= len(targets) <= 5000
                or not all(isinstance(item, list) and len(item) == 2
                           and type(item[0]) is int and item[0] > 0
                           and isinstance(item[1], str) and item[1] for item in targets)
                or not all(isinstance(value, str) for value in (baseline, text))
                or not isinstance(fingerprint, str) or len(fingerprint) != 64
                or baseline == text
            ):
                continue
            self.drafts[tuple(sorted(map(tuple, targets)))] = TagDraft(baseline, text, fingerprint)

    def refresh(self):
        if not self.owner.stopped.is_set():
            self.owner.selection_commands()

    def changed(self, event=None):
        if not self.targets:
            return
        draft = self.active_draft()
        if draft is None:
            draft = self.drafts[self.identity] = TagDraft(self.baseline, self.baseline, self.fingerprint)
        draft.text, draft.error = self.input.GetValue(), ""
        if not draft.saving and draft.text == draft.baseline:
            self.drafts.pop(self.identity)
        self.messages.pop(self.identity, None)
        self.owner.schedule_workspace()
        self.refresh()

    def key_down(self, event):
        if event.GetKeyCode() == wx.WXK_ESCAPE:
            draft = self.active_draft()
            if draft and not draft.saving:
                self.drafts.pop(self.identity)
                self.owner.schedule_workspace()
                self.refresh()
        else:
            event.Skip()

    def focus(self):
        self.input.SetFocus()
        self.input.SetInsertionPointEnd()

    def save(self, event=None):
        if not self.save_button.IsEnabled():
            return
        identity = self.identity
        draft = self.active_draft()
        if draft is None:
            return
        text, baseline = draft.text, draft.baseline
        targets = [dict(row) for row in self.targets]
        service = self.owner.service
        draft.saving, draft.error = True, ""
        self.refresh()

        def done(result, error):
            if self.owner.stopped.is_set():
                return
            draft.saving = False
            if error:
                draft.error = str(error)
                self.refresh()
                return
            actual = result["tags"] if len(targets) == 1 else ""
            if draft.accept(text, actual) and self.drafts.get(identity) is draft:
                self.drafts.pop(identity, None)
                self.messages[identity] = (
                    "标签已保存"
                    if len(targets) == 1
                    else f"已向 {len(targets):,} 项追加标签"
                )
            self.owner.schedule_workspace()
            self.owner.tags_saved(targets, result["tags"])

        def write():
            if len(targets) == 1:
                return service.post(
                    "update",
                    id=targets[0]["id"],
                    tags=text,
                    base_tags=baseline,
                    expected_paths=asset_paths(targets),
                )
            return service.post(
                "tags",
                ids=[row["id"] for row in targets],
                tags=tag_values(text),
                expected_paths=asset_paths(targets),
            )

        self.owner.actions.submit(write, done)

    def has_pending_write(self, identity):
        return (identity,) in self.pending_favorites or any(
            draft.saving and identity in targets for targets, draft in self.drafts.items()
        )

    def remap_paths(self, paths):
        for entries in (self.drafts, self.messages):
            for targets in tuple(entries):
                updated = tuple((key, paths.get(path, path)) for key, path in targets)
                if updated != targets:
                    entries[updated] = entries.pop(targets)

    def suggestions(self):
        if not self.owner.summary:
            return []
        last = re.split("[,，]", self.input.GetValue())[-1].strip()
        prefix = "" if last in set(tag_values(self.baseline)) else last.casefold()
        current = set(tag_values(self.input.GetValue()))
        return [
            row["tag"]
            for row in sorted(
                self.owner.summary["tags"],
                key=lambda row: (-row.get("count", 0), row["tag"]),
            )
            if row["tag"] not in current
            and (not prefix or prefix in row["tag"].casefold())
        ][:20]

    def add_suggestion(self, tag):
        if not self.input.IsEnabled():
            return
        current = re.split("[,，]", self.input.GetValue())
        if current[-1].strip() and current[-1].strip() in set(
            tag_values(self.baseline)
        ):
            current.append(tag)
        else:
            current[-1] = tag
        self.input.SetValue(", ".join(tag_values(",".join(current))) + ", ")
        self.focus()

    def show_suggestions(self, event):
        menu = wx.Menu()
        try:
            labels = self.suggestions()
            for tag in labels:
                item = menu.Append(wx.ID_ANY, tag.replace("&", "&&"))
                menu.Bind(
                    wx.EVT_MENU,
                    lambda event, label=tag: self.add_suggestion(label),
                    item,
                )
            if not labels:
                menu.Append(wx.ID_ANY, "暂无匹配的已有标签").Enable(False)
            self.suggest.PopupMenu(menu)
        finally:
            menu.Destroy()

    def favorite(self, event=None):
        if not self.favorite_button.IsEnabled():
            return
        identity = self.identity
        row = dict(self.targets[0])
        service = self.owner.service
        self.pending_favorites.add(identity)
        self.refresh()

        def done(result, error):
            if self.owner.stopped.is_set():
                return
            self.pending_favorites.discard(identity)
            if error:
                self.owner.SetStatusText(str(error))
                self.refresh()
                return
            self.owner.favorite_saved(row, not row["favorite"])

        self.owner.actions.submit(
            lambda: service.post(
                "update",
                id=row["id"],
                favorite=not row["favorite"],
                expected_paths=asset_paths([row]),
            ),
            done,
        )

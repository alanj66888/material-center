"""素材筛选条件及其原生编辑窗口。"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, localcontext
import locale
import re
from media_colors import COLOR_FAMILIES, parse_colors
from media_dimensions import DIMENSION_FIELDS, SHAPES, parse_dimension, validate_dimensions


MEGABYTE = 1024 * 1024
MAX_BYTES = 2**63 - 1
RATING_CHOICES = (
    ("", "不限"),
    ("0", "未评分"),
    *((str(score), f"{score} 星") for score in range(1, 6)),
    *((f"{score}+", f"{score} 星及以上") for score in range(1, 5)),
)


def parse_extensions(text):
    extensions = tuple(sorted({
        value.removeprefix(".").lower() for value in re.split(r"[,，、\s]+", text.strip()) if value
    }))
    if len(extensions) > 24 or any(not re.fullmatch(r"[a-z0-9][a-z0-9_+-]{0,31}", value) for value in extensions):
        raise ValueError("请输入最多 24 个扩展名，用逗号分隔。")
    return extensions


def parse_size(text, rounding):
    text = text.strip().replace(locale.localeconv()["decimal_point"], ".")
    if not text:
        return None
    if not re.fullmatch(r"\+?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", text) or len(text) > 40:
        raise ValueError("文件大小请输入大于或等于 0 的数值。")
    with localcontext() as context:
        context.prec = 64
        number = Decimal(text) * MEGABYTE
        if number > MAX_BYTES:
            raise ValueError("文件大小超出可筛选的范围。")
        return int(number.to_integral_value(rounding=rounding))


def local_day_start(day):
    midnight = datetime.combine(day, time())
    try:
        return int(midnight.timestamp())
    except (OverflowError, ValueError, OSError):
        # 部分系统的本地时间函数只支持有限的年份。
        offset = datetime.now().astimezone().utcoffset() or timedelta()
        return int((midnight - datetime(1970, 1, 1) - offset).total_seconds())


@dataclass(frozen=True)
class AssetFilters:
    extensions: tuple[str, ...] = ()
    min_size: int | None = None
    max_size: int | None = None
    modified_from: date | None = None
    modified_through: date | None = None
    colors: tuple[str, ...] = ()
    shape: str = ""
    min_width: int | None = None
    max_width: int | None = None
    min_height: int | None = None
    max_height: int | None = None
    rating: str = ""

    def dimensions(self):
        return (self.min_width, self.max_width, self.min_height, self.max_height)

    def __bool__(self):
        return bool(self.extensions or self.colors or self.shape or self.rating) or any(value is not None for value in (
            self.min_size, self.max_size, self.modified_from, self.modified_through, *self.dimensions(),
        ))

    def query(self):
        fields = {"extensions": ",".join(self.extensions)} if self.extensions else {}
        if self.colors:
            fields["colors"] = ",".join(self.colors)
        if self.shape:
            fields["shape"] = self.shape
        if self.rating:
            fields["rating"] = self.rating
        fields.update((name, value) for name, value in zip(DIMENSION_FIELDS, self.dimensions()) if value is not None)
        if self.min_size is not None:
            fields["min_size"] = self.min_size
        if self.max_size is not None:
            fields["max_size"] = self.max_size
        if self.modified_from is not None:
            fields["modified_after"] = local_day_start(self.modified_from)
        if self.modified_through is not None:
            fields["modified_before"] = (
                local_day_start(self.modified_through + timedelta(days=1))
                if self.modified_through < date.max else MAX_BYTES
            )
        return fields

    def validate(self):
        validate_dimensions(self.shape, self.dimensions())
        if self.rating not in dict(RATING_CHOICES):
            raise ValueError("请选择有效的评分。")
        if self.min_size is not None and self.max_size is not None and self.min_size > self.max_size:
            raise ValueError("最小大小不能超过最大大小。")
        bounds = self.query()
        if bounds.get("modified_after", -MAX_BYTES) >= bounds.get("modified_before", MAX_BYTES):
            raise ValueError("请检查修改日期范围，起始日不能晚于截止日。")
        return self

    def save(self):
        return {
            "Extensions": ",".join(self.extensions),
            "MinSize": self.min_size,
            "MaxSize": self.max_size,
            "ModifiedFrom": self.modified_from.isoformat() if self.modified_from else None,
            "ModifiedThrough": self.modified_through.isoformat() if self.modified_through else None,
            "Colors": ",".join(self.colors),
            "Shape": self.shape,
            "MinWidth": self.min_width,
            "MaxWidth": self.max_width,
            "MinHeight": self.min_height,
            "MaxHeight": self.max_height,
            "Rating": self.rating,
        }

    @classmethod
    def restore(cls, data):
        if not isinstance(data, dict):
            return cls()
        limits = (data.get("MinSize"), data.get("MaxSize"))
        if not all(value is None or (type(value) is int and 0 <= value <= MAX_BYTES) for value in limits):
            return cls()
        try:
            dates = tuple(date.fromisoformat(value) if value is not None else None for value in (
                data.get("ModifiedFrom"), data.get("ModifiedThrough"),
            ))
            return cls(
                parse_extensions(data.get("Extensions", "")), *limits, *dates,
                parse_colors(data.get("Colors", "")),
                data.get("Shape") or "",
                *(parse_dimension(data.get(name)) for name in ("MinWidth", "MaxWidth", "MinHeight", "MaxHeight")),
                data.get("Rating") or "",
            ).validate()
        except (TypeError, ValueError, AttributeError):
            return cls()


def edit_asset_filters(parent, initial, *, include_visual_filters=True):
    import wx
    import wx.adv as adv

    def size_label(value):
        if value is None:
            return ""
        with localcontext() as context:
            context.prec = 64
            return format(Decimal(value) / MEGABYTE, "f").replace(".", locale.localeconv()["decimal_point"])

    with wx.Dialog(parent, title="高级筛选") as dialog:
        layout = wx.BoxSizer(wx.VERTICAL)
        margin, gap = dialog.FromDIP(16), dialog.FromDIP(8)
        form = wx.FlexGridSizer(cols=2, vgap=gap, hgap=gap)
        form.AddGrowableCol(1)

        def text_field(label, value, hint, length):
            form.Add(wx.StaticText(dialog, label=label), 0, wx.ALIGN_CENTER_VERTICAL)
            field = wx.TextCtrl(dialog, value=value, name=label)
            field.SetHint(hint)
            field.SetMaxLength(length)
            form.Add(field, 1, wx.EXPAND)
            return field

        def date_field(label, day):
            # Cocoa 的原生日期控件总是保留一个日期，单独用复选框控制是否应用。
            enabled = wx.CheckBox(dialog, label=label)
            enabled.SetValue(day is not None)
            picker = adv.DatePickerCtrl(dialog, style=adv.DP_DROPDOWN, name=label)
            if day is not None:
                picker.SetValue(wx.DateTime.FromDMY(day.day, day.month - 1, day.year))
            picker.Enable(enabled.GetValue())
            form.Add(enabled, 0, wx.ALIGN_CENTER_VERTICAL)
            form.Add(picker, 1, wx.EXPAND)
            return enabled, picker

        extension = text_field("扩展名", ", ".join(initial.extensions), "例如 jpg, png, mp4", 800)
        minimum = text_field("最小大小（MB）", size_label(initial.min_size), "不限", 40)
        maximum = text_field("最大大小（MB）", size_label(initial.max_size), "不限", 40)
        start, start_date = date_field("修改起始日", initial.modified_from)
        end, end_date = date_field("修改截止日", initial.modified_through)
        dimension_inputs = []
        shape = None
        rating = None
        shapes = ("", *SHAPES)
        if include_visual_filters:
            form.Add(wx.StaticText(dialog, label="画面形状"), 0, wx.ALIGN_CENTER_VERTICAL)
            shape = wx.Choice(dialog, choices=["不限", *SHAPES.values()], name="画面形状")
            shape.SetSelection(shapes.index(initial.shape))
            form.Add(shape, 1, wx.EXPAND)
            for index, label in enumerate(("宽度（像素）", "高度（像素）")):
                form.Add(wx.StaticText(dialog, label=label), 0, wx.ALIGN_CENTER_VERTICAL)
                pair = wx.BoxSizer(wx.HORIZONTAL)
                for offset, hint in enumerate(("最小", "最大")):
                    value = initial.dimensions()[index * 2 + offset]
                    field = wx.TextCtrl(dialog, value=str(value) if value is not None else "", name=hint + label)
                    field.SetHint(hint)
                    field.SetMaxLength(10)
                    dimension_inputs.append(field)
                    pair.Add(field, 1, wx.EXPAND | (wx.RIGHT if not offset else 0), gap if not offset else 0)
                form.Add(pair, 1, wx.EXPAND)
            form.Add(wx.StaticText(dialog, label="评分"), 0, wx.ALIGN_CENTER_VERTICAL)
            rating = wx.Choice(dialog, choices=[label for _, label in RATING_CHOICES], name="评分")
            rating.SetSelection(next(index for index, (key, _) in enumerate(RATING_CHOICES) if key == initial.rating))
            form.Add(rating, 1, wx.EXPAND)
        layout.Add(form, 0, wx.EXPAND | wx.ALL, margin)
        swatches = {}
        if include_visual_filters:
            layout.Add(wx.StaticText(dialog, label="封面色系（可多选）"), 0, wx.LEFT | wx.RIGHT, margin)
            palette = wx.FlexGridSizer(cols=4, vgap=gap, hgap=gap)
            for family, (label, fill) in COLOR_FAMILIES.items():
                swatch = wx.Panel(dialog, style=wx.BORDER_SIMPLE)
                swatch.SetBackgroundColour(fill)
                swatch.SetMinSize(dialog.FromDIP(wx.Size(14, 14)))
                checkbox = wx.CheckBox(dialog, label=label, name=f"色系-{family}")
                checkbox.SetValue(family in initial.colors)
                swatches[family] = checkbox
                pair = wx.BoxSizer(wx.HORIZONTAL)
                pair.Add(swatch, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, gap)
                pair.Add(checkbox, 0, wx.ALIGN_CENTER_VERTICAL)
                palette.Add(pair)
            layout.Add(palette, 0, wx.EXPAND | wx.ALL, margin)
        error = wx.StaticText(dialog, label=" ")
        layout.Add(error, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, margin)
        buttons = dialog.CreateButtonSizer(wx.OK | wx.CANCEL)
        apply = dialog.FindWindowById(wx.ID_OK)
        apply.SetLabel("应用筛选")
        dialog.FindWindowById(wx.ID_CANCEL).SetLabel("取消")
        action = wx.BoxSizer(wx.HORIZONTAL)
        clear = wx.Button(dialog, label="清除筛选")
        action.Add(clear)
        clear.Show(bool(initial))
        action.AddStretchSpacer()
        action.Add(buttons, 0, wx.ALIGN_CENTER_VERTICAL)
        layout.Add(action, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, margin)
        validated = initial

        def chosen_date(checked, picker):
            if not checked.GetValue():
                return None
            value = picker.GetValue()
            return date(value.GetYear(), value.GetMonth() + 1, value.GetDay())

        def validate(event=None):
            nonlocal validated
            start_date.Enable(start.GetValue())
            end_date.Enable(end.GetValue())
            try:
                validated = AssetFilters(
                    parse_extensions(extension.GetValue()),
                    parse_size(minimum.GetValue(), ROUND_CEILING),
                    parse_size(maximum.GetValue(), ROUND_FLOOR),
                    chosen_date(start, start_date),
                    chosen_date(end, end_date),
                    tuple(sorted(family for family, control in swatches.items() if control.GetValue())),
                    shapes[shape.GetSelection()] if shape else "",
                    *((parse_dimension(field.GetValue().strip()) for field in dimension_inputs)
                      if include_visual_filters else (None, None, None, None)),
                    RATING_CHOICES[rating.GetSelection()][0] if rating else "",
                ).validate()
                error.SetLabel(" ")
            except ValueError as failure:
                validated = None
                error.SetLabel(str(failure))
            apply.Enable(validated is not None)

        for field in (extension, minimum, maximum, *dimension_inputs):
            field.Bind(wx.EVT_TEXT, validate)
        if shape:
            shape.Bind(wx.EVT_CHOICE, validate)
        if rating:
            rating.Bind(wx.EVT_CHOICE, validate)
        for checkbox, picker in ((start, start_date), (end, end_date)):
            checkbox.Bind(wx.EVT_CHECKBOX, validate)
            picker.Bind(adv.EVT_DATE_CHANGED, validate)
        for checkbox in swatches.values():
            checkbox.Bind(wx.EVT_CHECKBOX, validate)
        clear.Bind(wx.EVT_BUTTON, lambda event: dialog.EndModal(wx.ID_CLEAR))
        dialog.SetSizerAndFit(layout)
        dialog.SetMinSize(dialog.FromDIP(wx.Size(430, -1)))
        dialog.SetSize((max(dialog.GetSize().width, dialog.FromDIP(430)), dialog.GetSize().height))
        validate()
        dialog.CentreOnParent()
        extension.SetFocus()
        result = dialog.ShowModal()
        if result == wx.ID_CLEAR:
            return AssetFilters()
        return validated if result == wx.ID_OK else None

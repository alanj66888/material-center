using System.Globalization;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private const decimal BytesPerMegabyte = 1024 * 1024;
    private ContentDialog? advancedFiltersDialog;
    private AssetFilters? displayedFilters;

    private void RefreshAdvancedFilterIndicator()
    {
        AdvancedFilterIndicator.Visibility = route.Filters.IsActive ? Visibility.Visible : Visibility.Collapsed;
        var label = route.Filters.IsActive ? "高级筛选（已应用）" : "高级筛选";
        AutomationProperties.SetName(AdvancedFiltersButton, label);
        ToolTipService.SetToolTip(AdvancedFiltersButton, label);
        RefreshAppliedFilters();
    }

    private void RefreshAppliedFilters()
    {
        var filters = route.Filters;
        if (displayedFilters == filters) return;
        displayedFilters = filters;
        AppliedFilters.Children.Clear();
        AppliedFiltersStrip.Visibility = filters.IsActive ? Visibility.Visible : Visibility.Collapsed;
        if (!filters.IsActive) return;

        void Add(string name, string value, Func<AssetFilters, AssetFilters> remove)
        {
            var panel = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 6 };
            panel.Children.Add(new TextBlock { Text = $"{name} {value}", MaxWidth = 210,
                TextTrimming = TextTrimming.CharacterEllipsis, VerticalAlignment = VerticalAlignment.Center });
            panel.Children.Add(new FontIcon { Glyph = "\uE711", FontSize = 10, VerticalAlignment = VerticalAlignment.Center });
            var button = new Button { Content = panel, Padding = new Thickness(8, 3, 7, 3) };
            AutomationProperties.SetName(button, $"移除{name}筛选");
            ToolTipService.SetToolTip(button, $"移除{name}筛选 · {value}");
            button.Click += async (_, _) => await RemoveFiltersAsync(remove);
            AppliedFilters.Children.Add(button);
        }

        if (filters.Extensions.Length > 0)
            Add("扩展名", filters.Extensions.Replace(",", "、"), value => value with { Extensions = "" });
        if (!string.IsNullOrEmpty(filters.Colors))
        {
            var colors = filters.Colors.Split(',', StringSplitOptions.RemoveEmptyEntries)
                .Select(color => (catalog?["color_families"]?[color] as JsonArray)?[0]?.ToString() ?? color);
            Add("色系", string.Join("、", colors), value => value with { Colors = "" });
        }
        if (!string.IsNullOrEmpty(filters.Shape))
            Add("形状", filters.Shape switch { "portrait" => "竖版", "landscape" => "横版", "square" => "方形", _ => filters.Shape },
                value => value with { Shape = "" });
        if (!string.IsNullOrEmpty(filters.Rating))
            Add("评分", filters.Rating == "0" ? "未评分" :
                filters.Rating.EndsWith('+') ? $"{filters.Rating[..^1]} 星及以上" : $"{filters.Rating} 星",
                value => value with { Rating = "" });
        if (filters.MinSize.HasValue || filters.MaxSize.HasValue)
            Add("大小", FilterRange(filters.MinSize is { } min ? MediaAsset.FormatSize(min) : null,
                filters.MaxSize is { } max ? MediaAsset.FormatSize(max) : null), value => value with { MinSize = null, MaxSize = null });
        if (filters.ModifiedFrom.HasValue || filters.ModifiedThrough.HasValue)
            Add("修改日期", FilterRange(filters.ModifiedFrom?.ToString("yyyy-MM-dd"), filters.ModifiedThrough?.ToString("yyyy-MM-dd")),
                value => value with { ModifiedFrom = null, ModifiedThrough = null });
        if (filters.MinWidth.HasValue || filters.MaxWidth.HasValue || filters.MinHeight.HasValue || filters.MaxHeight.HasValue)
        {
            var width = filters.MinWidth.HasValue || filters.MaxWidth.HasValue
                ? $"宽 {FilterRange(filters.MinWidth?.ToString(), filters.MaxWidth?.ToString())}" : "";
            var height = filters.MinHeight.HasValue || filters.MaxHeight.HasValue
                ? $"高 {FilterRange(filters.MinHeight?.ToString(), filters.MaxHeight?.ToString())}" : "";
            Add("尺寸", string.Join(" · ", new[] { width, height }.Where(value => value.Length > 0)),
                value => value with { MinWidth = null, MaxWidth = null, MinHeight = null, MaxHeight = null });
        }
        var clear = new Button { Content = "清除高级筛选", Padding = new Thickness(8, 3, 8, 3) };
        clear.Click += async (_, _) => await RemoveFiltersAsync(_ => new AssetFilters());
        AppliedFilters.Children.Add(clear);
    }

    private static string FilterRange(string? minimum, string? maximum) =>
        minimum is null ? $"≤ {maximum}" : maximum is null ? $"≥ {minimum}" : $"{minimum} – {maximum}";

    private async Task RemoveFiltersAsync(Func<AssetFilters, AssetFilters> remove)
    {
        if (!initialized || stopped) return;
        searchDelay.Stop();
        var target = CurrentFilterRule() with { SmartFolderId = route.SmartFolderId, Filters = remove(route.Filters) };
        if (!route.SameQuery(target)) await NavigateAsync(target);
    }

    private static long StartOfLocalDay(DateOnly date)
    {
        var local = date.ToDateTime(TimeOnly.MinValue);
        return (long)((local - DateTime.UnixEpoch).TotalSeconds - TimeZoneInfo.Local.GetUtcOffset(local).TotalSeconds);
    }

    private static (long? After, long? Before) ModifiedBounds(AssetFilters filters) =>
        (filters.ModifiedFrom is { } start ? StartOfLocalDay(start) : null,
         filters.ModifiedThrough is { } end
             ? end == DateOnly.MaxValue ? long.MaxValue : StartOfLocalDay(end.AddDays(1))
             : null);

    private static bool TryParseSize(string text, bool minimum, out long? bytes)
    {
        bytes = null;
        if (string.IsNullOrWhiteSpace(text)) return true;
        if (!decimal.TryParse(text.Trim(), NumberStyles.AllowDecimalPoint | NumberStyles.AllowLeadingSign,
                CultureInfo.CurrentCulture, out var mb) || mb < 0 || mb > long.MaxValue / BytesPerMegabyte) return false;
        bytes = (long)(minimum ? decimal.Ceiling(mb * BytesPerMegabyte) : decimal.Floor(mb * BytesPerMegabyte));
        return true;
    }

    private static string SizeInput(long? bytes) =>
        bytes is { } size ? (size / BytesPerMegabyte).ToString("0.####################", CultureInfo.CurrentCulture) : "";

    private static void AddAdvancedQuery(Dictionary<string, string> query, AssetFilters filters)
    {
        if (filters.Extensions.Length > 0) query["extensions"] = filters.Extensions;
        if (!string.IsNullOrEmpty(filters.Colors)) query["colors"] = filters.Colors;
        if (!string.IsNullOrEmpty(filters.Shape)) query["shape"] = filters.Shape;
        if (!string.IsNullOrEmpty(filters.Rating)) query["rating"] = filters.Rating;
        if (filters.MinWidth is { } minWidth) query["min_width"] = minWidth.ToString(CultureInfo.InvariantCulture);
        if (filters.MaxWidth is { } maxWidth) query["max_width"] = maxWidth.ToString(CultureInfo.InvariantCulture);
        if (filters.MinHeight is { } minHeight) query["min_height"] = minHeight.ToString(CultureInfo.InvariantCulture);
        if (filters.MaxHeight is { } maxHeight) query["max_height"] = maxHeight.ToString(CultureInfo.InvariantCulture);
        var (after, before) = ModifiedBounds(filters);
        if (filters.MinSize is { } minimum) query["min_size"] = minimum.ToString(CultureInfo.InvariantCulture);
        if (filters.MaxSize is { } maximum) query["max_size"] = maximum.ToString(CultureInfo.InvariantCulture);
        if (after.HasValue) query["modified_after"] = after.Value.ToString(CultureInfo.InvariantCulture);
        if (before.HasValue) query["modified_before"] = before.Value.ToString(CultureInfo.InvariantCulture);
    }

    private static Func<JsonNode?, bool> TrashAdvancedFilter(AssetFilters filters)
    {
        if (!filters.IsActive) return _ => true;
        var extensions = filters.Extensions.Split(',', StringSplitOptions.RemoveEmptyEntries).ToHashSet(StringComparer.OrdinalIgnoreCase);
        var (after, before) = ModifiedBounds(filters);
        return item =>
        {
            if (item == null) return false;
            if (extensions.Count > 0 && !extensions.Contains(item["ext"]?.ToString().TrimStart('.') ?? "")) return false;
            var size = item["size"]?.GetValue<long>() ?? 0;
            var modified = item["modified"]?.GetValue<double>() ?? 0;
            return (!filters.MinSize.HasValue || size >= filters.MinSize.Value) &&
                (!filters.MaxSize.HasValue || size <= filters.MaxSize.Value) &&
                (!after.HasValue || modified >= after.Value) && (!before.HasValue || modified < before.Value);
        };
    }

    private async void OnAdvancedFilters(object sender, RoutedEventArgs args)
    {
        if (!initialized || stopped || advancedFiltersDialog != null) return;
        searchDelay.Stop();
        var filters = await EditAdvancedFiltersAsync(route.Filters);
        if (stopped) return;
        var target = CurrentFilterRule() with { SmartFolderId = route.SmartFolderId, Filters = filters ?? route.Filters };
        if (!route.SameView(target)) await NavigateAsync(target);
    }

    private static Grid FilterPair(FrameworkElement first, FrameworkElement second, bool fixedRight = false)
    {
        var grid = new Grid { ColumnSpacing = 8 };
        grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        grid.ColumnDefinitions.Add(new ColumnDefinition { Width = fixedRight ? GridLength.Auto : new GridLength(1, GridUnitType.Star) });
        grid.Children.Add(first);
        Grid.SetColumn(second, 1);
        grid.Children.Add(second);
        return grid;
    }

    private static Grid FilterDateField(CalendarDatePicker picker, string heading, DateOnly? saved)
    {
        picker.Header = heading;
        picker.PlaceholderText = "不限";
        picker.HorizontalAlignment = HorizontalAlignment.Stretch;
        if (saved.HasValue) picker.Date = new DateTimeOffset(saved.Value.ToDateTime(TimeOnly.MinValue));
        var clear = new Button
        {
            Content = new SymbolIcon(Symbol.Clear), Padding = new Thickness(4),
            VerticalAlignment = VerticalAlignment.Bottom, Visibility = picker.Date.HasValue ? Visibility.Visible : Visibility.Collapsed
        };
        AutomationProperties.SetName(clear, "清除" + heading);
        clear.Click += (_, _) => picker.Date = null;
        picker.DateChanged += (_, _) => clear.Visibility = picker.Date.HasValue ? Visibility.Visible : Visibility.Collapsed;
        return FilterPair(picker, clear, fixedRight: true);
    }

    private static TextBox PixelField(string title, int? value)
    {
        var scope = new InputScope();
        scope.Names.Add(new InputScopeName(InputScopeNameValue.Number));
        return new TextBox
        {
            Header = title, PlaceholderText = "不限", MaxLength = 10, InputScope = scope,
            Text = value?.ToString(CultureInfo.InvariantCulture) ?? ""
        };
    }

    private static bool TryParsePixels(string text, out int? value)
    {
        value = null;
        if (string.IsNullOrWhiteSpace(text)) return true;
        if (!int.TryParse(text.Trim(), NumberStyles.None, CultureInfo.InvariantCulture, out var pixels) || pixels < 1)
            return false;
        value = pixels;
        return true;
    }

    private async Task<AssetFilters?> EditAdvancedFiltersAsync(AssetFilters initial)
    {
        var extensionScope = new InputScope();
        extensionScope.Names.Add(new InputScopeName(InputScopeNameValue.AlphanumericHalfWidth));
        var extension = new TextBox
        {
            Header = "扩展名", PlaceholderText = "例如 jpg, png, mp4", Text = initial.Extensions, MaxLength = 800,
            InputScope = extensionScope, IsSpellCheckEnabled = false, IsTextPredictionEnabled = false
        };
        var minimum = new TextBox { Header = "最小大小 (MB)", PlaceholderText = "不限", Text = SizeInput(initial.MinSize), MaxLength = 32 };
        var maximum = new TextBox { Header = "最大大小 (MB)", PlaceholderText = "不限", Text = SizeInput(initial.MaxSize), MaxLength = 32 };
        var modifiedFrom = new CalendarDatePicker();
        var modifiedThrough = new CalendarDatePicker();
        var error = new TextBlock { TextWrapping = TextWrapping.Wrap, Visibility = Visibility.Collapsed };
        var content = new StackPanel { Spacing = 12 };
        content.Children.Add(extension);
        content.Children.Add(FilterPair(minimum, maximum));
        content.Children.Add(FilterPair(
            FilterDateField(modifiedFrom, "修改起始日", initial.ModifiedFrom),
            FilterDateField(modifiedThrough, "修改截止日", initial.ModifiedThrough)));
        var shape = new ComboBox { Header = "画面形状", SelectedIndex = 0 };
        var rating = new ComboBox { Header = "评分" };
        var minWidth = PixelField("最小宽度（像素）", initial.MinWidth);
        var maxWidth = PixelField("最大宽度（像素）", initial.MaxWidth);
        var minHeight = PixelField("最小高度（像素）", initial.MinHeight);
        var maxHeight = PixelField("最大高度（像素）", initial.MaxHeight);
        if (route.Mode != "trash")
        {
            foreach (var (key, label) in new[] { ("", "不限"), ("landscape", "横版"), ("portrait", "竖版"), ("square", "方形") })
            {
                var option = new ComboBoxItem { Tag = key, Content = label };
                shape.Items.Add(option);
                if (key == initial.Shape) shape.SelectedItem = option;
            }
            if (shape.SelectedIndex < 0) shape.SelectedIndex = 0;
            content.Children.Add(shape);
            for (var index = -1; index <= 9; index++)
            {
                var key = index < 0 ? "" : index <= 5 ? $"{index}" : $"{index - 5}+";
                var title = index switch
                {
                    < 0 => "不限", 0 => "未评分", <= 5 => $"{index} 星", _ => $"{index - 5} 星及以上"
                };
                var option = new ComboBoxItem { Tag = key, Content = title };
                rating.Items.Add(option);
                if (key == initial.Rating) rating.SelectedItem = option;
            }
            if (rating.SelectedIndex < 0) rating.SelectedIndex = 0;
            content.Children.Add(rating);
            content.Children.Add(FilterPair(minWidth, maxWidth));
            content.Children.Add(FilterPair(minHeight, maxHeight));
        }
        var selectedColors = (initial.Colors ?? "").Split(',', StringSplitOptions.RemoveEmptyEntries)
            .ToHashSet(StringComparer.Ordinal);
        var swatches = new Dictionary<string, CheckBox>(StringComparer.Ordinal);
        if (route.Mode != "trash" && catalog?["color_families"] is JsonObject families && families.Count > 0)
        {
            content.Children.Add(new TextBlock { Text = "封面色系（可多选）" });
            var palette = new StackPanel { Spacing = 2 };
            foreach (var group in families.Chunk(4))
            {
                var row = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8 };
                foreach (var family in group)
                {
                    var color = family.Value!.AsArray();
                    var rgb = uint.Parse(color[1]!.ToString()[1..], NumberStyles.HexNumber, CultureInfo.InvariantCulture);
                    var swatch = new Grid
                    {
                        Width = 14, Height = 14, CornerRadius = new CornerRadius(3),
                        Background = new SolidColorBrush(Windows.UI.Color.FromArgb(255, (byte)(rgb >> 16), (byte)(rgb >> 8), (byte)rgb))
                    };
                    var label = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 6 };
                    label.Children.Add(swatch);
                    label.Children.Add(new TextBlock { Text = color[0]!.ToString() });
                    var control = new CheckBox { Tag = family.Key, Content = label, MinWidth = 0, Width = 68,
                        IsChecked = selectedColors.Contains(family.Key) };
                    AutomationProperties.SetName(control, color[0]!.ToString() + "色系");
                    swatches.Add(family.Key, control);
                    row.Children.Add(control);
                }
                palette.Children.Add(row);
            }
            content.Children.Add(palette);
        }
        var body = new StackPanel { Spacing = 8 };
        body.Children.Add(new ScrollViewer { Content = content, MaxHeight = 440, HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled });
        body.Children.Add(error);
        var dialog = new ContentDialog
        {
            XamlRoot = RootGrid.XamlRoot, Title = "高级筛选", Content = body,
            PrimaryButtonText = "应用筛选", SecondaryButtonText = initial.IsActive ? "清除筛选" : "",
            CloseButtonText = "取消", DefaultButton = ContentDialogButton.Primary
        };
        AssetFilters? validated = null;
        void Validate()
        {
            validated = null;
            var extensions = extension.Text.Split([',', '，', '、', ' ', '\t', '\r', '\n'],
                    StringSplitOptions.TrimEntries | StringSplitOptions.RemoveEmptyEntries)
                .Select(value => (value.StartsWith('.') ? value[1..] : value).ToLowerInvariant())
                .Distinct(StringComparer.Ordinal).Order(StringComparer.Ordinal).ToArray();
            var from = modifiedFrom.Date is { } start ? DateOnly.FromDateTime(start.Date) : (DateOnly?)null;
            var through = modifiedThrough.Date is { } end ? DateOnly.FromDateTime(end.Date) : (DateOnly?)null;
            if (extensions.Length > 24 || extensions.Any(ext => !Regex.IsMatch(ext, "^[a-z0-9][a-z0-9_+-]{0,31}$")))
                error.Text = "请输入最多 24 个扩展名，用逗号分隔。";
            else if (!TryParseSize(minimum.Text, true, out var min) || !TryParseSize(maximum.Text, false, out var max))
                error.Text = "文件大小请输入大于或等于 0 的数字。";
            else if (min > max) error.Text = "最小大小不能超过最大大小。";
            else if (from > through) error.Text = "修改起始日不能晚于截止日。";
            else if (!TryParsePixels(minWidth.Text, out var widthFrom) || !TryParsePixels(maxWidth.Text, out var widthTo) ||
                     !TryParsePixels(minHeight.Text, out var heightFrom) || !TryParsePixels(maxHeight.Text, out var heightTo))
                error.Text = "请输入有效的像素尺寸，最小为 1。";
            else if (widthFrom > widthTo || heightFrom > heightTo)
                error.Text = "宽度或高度的最小值不能超过最大值。";
            else
            {
                var colors = string.Join(',', swatches.Where(pair => pair.Value.IsChecked == true)
                    .Select(pair => pair.Key).Order(StringComparer.Ordinal));
                var selectedShape = (shape.SelectedItem as ComboBoxItem)?.Tag as string ?? "";
                var selectedRating = (rating.SelectedItem as ComboBoxItem)?.Tag as string ?? "";
                validated = new AssetFilters(string.Join(',', extensions), min, max, from, through, colors,
                    selectedShape, widthFrom, widthTo, heightFrom, heightTo, selectedRating);
            }
            error.Visibility = validated == null ? Visibility.Visible : Visibility.Collapsed;
            dialog.IsPrimaryButtonEnabled = validated != null;
        }
        foreach (var input in new[] { extension, minimum, maximum, minWidth, maxWidth, minHeight, maxHeight })
            input.TextChanged += (_, _) => Validate();
        shape.SelectionChanged += (_, _) => Validate();
        rating.SelectionChanged += (_, _) => Validate();
        modifiedFrom.DateChanged += (_, _) => Validate();
        modifiedThrough.DateChanged += (_, _) => Validate();
        foreach (var swatch in swatches.Values)
        {
            swatch.Checked += (_, _) => Validate();
            swatch.Unchecked += (_, _) => Validate();
        }
        dialog.PrimaryButtonClick += (_, args) =>
        {
            Validate();
            args.Cancel = validated == null;
        };
        dialog.Opened += (_, _) => extension.Focus(FocusState.Programmatic);
        Validate();
        advancedFiltersDialog = dialog;
        try
        {
            return await dialog.ShowAsync() switch
            {
                ContentDialogResult.Primary => validated,
                ContentDialogResult.Secondary => new AssetFilters(),
                _ => null
            };
        }
        finally { advancedFiltersDialog = null; }
    }
}

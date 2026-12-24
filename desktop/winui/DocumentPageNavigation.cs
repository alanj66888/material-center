using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Windows.System;

namespace MaterialCenter.WinUI;

public sealed class DocumentPageNavigation : UserControl
{
    private readonly Button previous = new() { Content = new FontIcon { Glyph = "\uE72B", FontSize = 12 } };
    private readonly Button next = new() { Content = new FontIcon { Glyph = "\uE72A", FontSize = 12 } };
    private readonly TextBox entry = new() { Width = 56, MaxLength = 10, TextAlignment = TextAlignment.Center };
    private readonly TextBlock total = new() { VerticalAlignment = VerticalAlignment.Center };
    private readonly ComboBox artboards = new() { PlaceholderText = "选择画板", MaxWidth = 264,
        HorizontalAlignment = HorizontalAlignment.Center, Visibility = Visibility.Collapsed };
    private readonly StackPanel pageBar = new() { Orientation = Orientation.Horizontal, Spacing = 6, HorizontalAlignment = HorizontalAlignment.Center };
    private readonly Button prepare = new() { HorizontalAlignment = HorizontalAlignment.Center, Visibility = Visibility.Collapsed };
    private readonly TextBlock prepareStatus = new() { TextWrapping = TextWrapping.Wrap, TextAlignment = TextAlignment.Center, Visibility = Visibility.Collapsed };
    private readonly Button keyframes = new() { Content = "关键帧", HorizontalAlignment = HorizontalAlignment.Center, Visibility = Visibility.Collapsed };
    private readonly Flyout keyframeFlyout = new();
    private readonly ListView keyframeList = new() { MaxHeight = 240, MinWidth = 132, IsItemClickEnabled = true, SelectionMode = ListViewSelectionMode.None };
    private readonly TextBlock keyframeStatus = new();
    private Func<int, Task<bool>>? open;
    private Func<CancellationToken, Task<JsonNode>>? buildDocument;
    private Func<int, CancellationToken, Task<JsonNode>>? readKeyframes;
    private Func<int, int, Task<bool>>? openKeyframe;
    private CancellationTokenSource? prepareWait;
    private CancellationTokenSource? keyframeWait;
    private string documentType = "";
    private int keyframeScene = -1, keyframe = -1;
    private int count, page, version;
    private bool pending, settingArtboard;

    internal int PageIndex => page;
    internal bool CanNavigatePages => Visibility == Visibility.Visible && pageBar.Visibility == Visibility.Visible;
    internal bool CanPrepareDocument => prepare.Visibility == Visibility.Visible && prepare.IsEnabled;
    internal int KeyframeIndex => keyframe;
    internal IReadOnlyList<int> SavedKeyframes { get; private set; } = [];

    public DocumentPageNavigation()
    {
        foreach (var button in new[] { previous, next }) button.Padding = new Thickness(7, 5, 7, 5);
        pageBar.Children.Add(previous);
        pageBar.Children.Add(entry);
        pageBar.Children.Add(total);
        pageBar.Children.Add(next);
        var controls = new StackPanel { Spacing = 5 };
        controls.Children.Add(artboards);
        controls.Children.Add(pageBar);
        controls.Children.Add(keyframes);
        controls.Children.Add(prepare);
        controls.Children.Add(prepareStatus);
        var choices = new StackPanel { Spacing = 4 };
        choices.Children.Add(keyframeStatus);
        choices.Children.Add(keyframeList);
        keyframeFlyout.Content = choices;
        keyframes.Flyout = keyframeFlyout;
        AutomationProperties.SetName(keyframeList, "已存关键帧");
        keyframeFlyout.Opened += async (_, _) => await LoadKeyframesAsync();
        keyframeList.ItemClick += async (_, args) =>
        {
            if (args.ClickedItem is int frame)
            {
                keyframeFlyout.Hide();
                await OpenKeyframeAsync(frame - 1);
            }
        };
        Content = controls;
        Margin = new Thickness(4, 5, 4, 5);
        Visibility = Visibility.Collapsed;
        previous.Click += async (_, _) => await OpenAsync(page - 1);
        next.Click += async (_, _) => await OpenAsync(page + 1);
        prepare.Click += async (_, _) => await PreparePreviewAsync();
        entry.KeyDown += async (_, args) =>
        {
            if (args.Key != VirtualKey.Enter) return;
            args.Handled = true;
            if (int.TryParse(entry.Text, out var target) && target > 0) await OpenAsync(target - 1);
            else UpdateControls();
        };
        entry.LostFocus += (_, _) => { if (!pending) UpdateControls(); };
        AutomationProperties.SetName(artboards, "画板");
        artboards.SelectionChanged += async (_, _) =>
        {
            if (!settingArtboard && artboards.SelectedIndex >= 0) await OpenAsync(artboards.SelectedIndex);
        };
    }

    internal void Reset()
    {
        version++;
        prepareWait?.Cancel();
        prepareWait = null;
        buildDocument = null;
        readKeyframes = null;
        openKeyframe = null;
        keyframeFlyout.Hide();
        keyframes.Visibility = Visibility.Collapsed;
        ResetKeyframes();
        prepare.Visibility = prepareStatus.Visibility = Visibility.Collapsed;
        prepare.IsEnabled = true;
        documentType = "";
        open = null;
        artboards.ItemsSource = null;
        artboards.Visibility = Visibility.Collapsed;
        page = count = 0;
        pending = false;
        Visibility = Visibility.Collapsed;
    }

    internal void Configure(MediaAsset row, JsonNode? metadata, Func<int, Task<bool>> show,
        Func<CancellationToken, Task<JsonNode>>? prepareDocument = null,
        Func<int, CancellationToken, Task<JsonNode>>? readFrames = null, Func<int, int, Task<bool>>? showFrame = null)
    {
        if (!row.SupportsDocumentPages) return;
        documentType = row.TypeLabel;
        var drawing = documentType is "DXF" or "DWG";
        if ((drawing || documentType is "SKETCH" or "XD" or "FIG") &&
            (metadata?["artboard_catalogue"] ?? metadata?["sketch_artboards"]) is JsonArray { Count: > 0 } boards)
        {
            if (drawing && boards.Count == 1) return;
            page = drawing ? 0 : -1;
            artboards.PlaceholderText = drawing ? "选择图纸布局" : "选择画板";
            AutomationProperties.SetName(artboards, drawing ? "图纸布局" : "画板");
            artboards.ItemsSource = boards.Select(board => board?["page"] is { } section
                ? $"{section} / {board?["name"]}" : board?["name"]?.ToString() ?? "未命名").ToArray();
            artboards.Visibility = Visibility.Visible;
            ShowPageBar(boards.Count, row.TypeLabel, show);
            return;
        }
        var savedCount = (metadata?["preview_page_count"] ?? metadata?["page_count"])?.GetValue<int>();
        var animate = documentType is "FLA" or "XFL";
        if (animate) page = -1;
        if (savedCount is > 1 || (animate && savedCount is > 0))
            ShowPageBar(savedCount.Value, row.TypeLabel, show);
        if (animate && savedCount is > 0 && readFrames != null && showFrame != null)
        {
            readKeyframes = readFrames;
            openKeyframe = showFrame;
            keyframes.Visibility = Visibility.Visible;
        }
        if (prepareDocument == null || metadata?["document_render_available"]?.GetValue<bool>() != true) return;
        open = show;
        buildDocument = prepareDocument;
        if (savedCount is not > 1) pageBar.Visibility = Visibility.Collapsed;
        prepare.Content = PrepareLabel;
        prepare.Visibility = Visibility.Visible;
        Visibility = Visibility.Visible;
    }

    private string PreviewUnit => documentType is "AI" or "AIT" or "SKETCH" or "XD" or "FIG" ? "画板" : "页面";
    private string PrepareLabel => documentType is "INDD" or "INDT" or "IDML" ? "用 InDesign 生成页面" : $"生成{PreviewUnit}预览";

    private void ShowPageBar(int savedCount, string type, Func<int, Task<bool>> show)
    {
        count = savedCount;
        open = show;
        var artboard = type is "AI" or "AIT" or "SKETCH" or "XD" or "FIG";
        var unit = type switch { "DXF" or "DWG" => "布局", "FLA" or "XFL" => "场景", _ => artboard ? "画板" : "页" };
        total.Text = type is "INDD" or "INDT" or "IDML" or "CDR" or "CDT" ? $"/ {count} 页预览" : $"/ {count} {unit}";
        AutomationProperties.SetName(entry, unit == "页" ? "页码" : $"{unit}编号");
        AutomationProperties.SetName(previous, $"上一{unit}");
        AutomationProperties.SetName(next, $"下一{unit}");
        ToolTipService.SetToolTip(previous, AutomationProperties.GetName(previous));
        ToolTipService.SetToolTip(next, AutomationProperties.GetName(next));
        prepare.Visibility = prepareStatus.Visibility = Visibility.Collapsed;
        pageBar.Visibility = Visibility.Visible;
        Visibility = Visibility.Visible;
        UpdateControls();
    }

    internal async Task PreparePreviewAsync()
    {
        if (buildDocument is not { } build || open is not { } show || prepareWait != null || pending) return;
        var current = version;
        using var wait = new CancellationTokenSource();
        prepareWait = wait;
        prepare.IsEnabled = false;
        prepare.Content = $"正在生成{PreviewUnit}预览…";
        prepareStatus.Visibility = Visibility.Collapsed;
        UpdateControls();
        try
        {
            var metadata = await build(wait.Token);
            if (version != current) return;
            var readyCount = metadata["page_count"]?.GetValue<int>() ?? 0;
            if (readyCount == 0 || !await show(0)) throw new IOException($"无法打开已生成的{PreviewUnit}预览");
            if (version != current) return;
            buildDocument = null;
            page = 0;
            if (readyCount > 1) ShowPageBar(readyCount, documentType, show);
            else Visibility = Visibility.Collapsed;
        }
        catch (OperationCanceledException) when (wait.IsCancellationRequested) { }
        catch (Exception error) when (error is ServiceException or IOException or TimeoutException or ObjectDisposedException)
        {
            if (version != current) return;
            prepareStatus.Text = error.Message;
            prepareStatus.Visibility = Visibility.Visible;
        }
        finally
        {
            if (version == current)
            {
                prepareWait = null;
                prepare.Content = PrepareLabel;
                UpdateControls();
            }
        }
    }

    internal bool Contains(DependencyObject origin)
    {
        for (DependencyObject? node = origin; node != null; node = Microsoft.UI.Xaml.Media.VisualTreeHelper.GetParent(node))
            if (node == this) return true;
        return false;
    }

    internal async Task OpenAsync(int target)
    {
        if (pending || prepareWait != null || open is not { } show) return;
        if ((target == page && keyframe < 0) || target < 0 || target >= count) { UpdateControls(); return; }
        var current = version;
        pending = true;
        UpdateControls();
        try
        {
            if (await show(target) && current == version)
            {
                page = target;
                ResetKeyframes();
            }
        }
        finally
        {
            if (current == version)
            {
                pending = false;
                UpdateControls();
            }
        }
    }

    private void ResetKeyframes()
    {
        keyframeWait?.Cancel();
        keyframeWait = null;
        keyframeScene = keyframe = -1;
        SavedKeyframes = [];
        keyframeList.ItemsSource = null;
        keyframes.Content = "关键帧";
    }

    internal async Task LoadKeyframesAsync()
    {
        var scene = Math.Max(page, 0);
        if (keyframeWait != null || keyframeScene == scene || readKeyframes is not { } load) return;
        using var wait = new CancellationTokenSource();
        keyframeWait = wait;
        keyframeStatus.Text = "正在读取关键帧…";
        keyframeStatus.Visibility = Visibility.Visible;
        try
        {
            var result = await load(scene, wait.Token);
            if (!ReferenceEquals(keyframeWait, wait)) return;
            if (result["frames"] is not JsonArray frames)
            {
                keyframeStatus.Text = "本机尚未缓存关键帧目录";
                return;
            }
            SavedKeyframes = frames.Select(frame => frame!.GetValue<int>()).ToArray();
            keyframeScene = scene;
            keyframeList.ItemsSource = SavedKeyframes.Select(frame => frame + 1).ToArray();
            keyframeStatus.Text = "本场景没有已存关键帧";
            if (SavedKeyframes.Count > 0) keyframeStatus.Visibility = Visibility.Collapsed;
        }
        catch (Exception error) when (error is ServiceException or IOException or TimeoutException or OperationCanceledException or ObjectDisposedException)
        {
            if (ReferenceEquals(keyframeWait, wait)) keyframeStatus.Text = error.Message;
        }
        finally
        {
            if (ReferenceEquals(keyframeWait, wait)) keyframeWait = null;
        }
    }

    internal async Task OpenKeyframeAsync(int frame)
    {
        if (pending || frame == keyframe || !SavedKeyframes.Contains(frame) || openKeyframe is not { } show) return;
        var current = version;
        var scene = keyframeScene;
        pending = true;
        UpdateControls();
        try
        {
            if (await show(scene, frame) && current == version)
            {
                page = scene;
                keyframe = frame;
                keyframes.Content = $"第 {frame + 1} 帧";
            }
        }
        finally
        {
            if (current == version)
            {
                pending = false;
                UpdateControls();
            }
        }
    }

    private void UpdateControls()
    {
        entry.Text = page < 0 ? "" : (page + 1).ToString();
        var active = !pending && prepareWait == null;
        prepare.IsEnabled = active;
        keyframes.IsEnabled = active;
        entry.IsEnabled = active;
        previous.IsEnabled = active && page > 0;
        next.IsEnabled = active && page + 1 < count;
        if (artboards.Visibility == Visibility.Visible)
        {
            artboards.IsEnabled = active;
            settingArtboard = true;
            artboards.SelectedIndex = page;
            settingArtboard = false;
        }
    }
}

using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Controls.Primitives;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media.Imaging;
using Windows.Foundation;
using Windows.System;

namespace MaterialCenter.WinUI;

public sealed class SquareThumbnailGrid : Grid
{
    protected override Size MeasureOverride(Size availableSize)
    {
        if (!double.IsFinite(availableSize.Width)) return base.MeasureOverride(availableSize);
        var square = new Size(availableSize.Width, availableSize.Width);
        base.MeasureOverride(square);
        return square;
    }
}

public sealed class WorkspaceDivider : Control
{
    public WorkspaceDivider() => HorizontalBar = false;

    public bool HorizontalBar
    {
        get => horizontalBar;
        set
        {
            horizontalBar = value;
            ProtectedCursor = Microsoft.UI.Input.InputSystemCursor.Create(value
                ? Microsoft.UI.Input.InputSystemCursorShape.SizeNorthSouth
                : Microsoft.UI.Input.InputSystemCursorShape.SizeWestEast);
        }
    }
    private bool horizontalBar;
}

public sealed partial class MainWindow
{
    private static readonly (string Key, string Label, bool Default)[] CardFields =
    [
        ("name", "文件名", true), ("type", "文件格式", true), ("tags", "标签", true),
        ("size", "文件大小", false), ("dimensions", "尺寸", false), ("duration", "时长", false)
    ];
    private readonly Dictionary<string, bool> cardFields = CardFields.ToDictionary(field => field.Key, field => field.Default);
    private readonly HashSet<string> metadataPending = [];
    private readonly Dictionary<string, (JsonNode Data, DateTime Expires)> cardMetadata = [];
    private readonly DispatcherTimer layoutDelay = new() { Interval = TimeSpan.FromMilliseconds(180) };
    private readonly DispatcherTimer hoverDelay = new() { Interval = TimeSpan.FromMilliseconds(65) };
    private readonly Dictionary<(string, int), (BitmapImage Image, string Time)> hoverFrames = [];
    private MediaAsset? hoverRow;
    private FrameworkElement? hoverCover;
    private (string, int)? lastFrameRequest;
    private bool hoverBusy;
    private int hoverPosition;
    private const double DefaultSidebarWidth = 224, DefaultInspectorWidth = 304, DefaultDirectoryRatio = 0.64, DefaultThumbnailSize = 196;
    private const double MinimumSidebarWidth = 154, MinimumInspectorWidth = 214, MinimumGalleryWidth = 264;
    private const double MinimumSidebarSectionHeight = 68;
    private double sidebarWidth = DefaultSidebarWidth, inspectorWidth = DefaultInspectorWidth, thumbnailSize = DefaultThumbnailSize;
    private string? paneWidthPriority;
    private double directoryRatio = DefaultDirectoryRatio;
    private double dividerStart, dividerExtent;
    private uint? dividerPointer;
    private (int Index, double? FolderOffset)? layoutAnchor;
    private CatalogCollection? queuedLayoutRestore;

    private void InitializeGalleryControls()
    {
        layoutDelay.Tick += (_, _) =>
        {
            layoutDelay.Stop();
            layoutAnchor = null;
            _ = PersistAsync();
        };
        hoverDelay.Tick += async (_, _) =>
        {
            hoverDelay.Stop();
            await RequestHoverFrameAsync();
        };
    }

    private void RestoreGalleryPreferences(JsonNode workspace)
    {
        if (workspace["thumbnail_size"] is JsonValue size && size.TryGetValue<double>(out var width))
            thumbnailSize = Math.Clamp(width, 120, 300);
        ThumbnailSlider.Value = thumbnailSize;
        if (workspace["panel_widths"] is JsonObject widths)
        {
            if (widths["sidebar"] is JsonValue sidebar && sidebar.TryGetValue<double>(out var left) && double.IsFinite(left) && left > 0)
                sidebarWidth = left;
            if (widths["inspector"] is JsonValue inspector && inspector.TryGetValue<double>(out var right) && double.IsFinite(right) && right > 0)
                inspectorWidth = right;
            if (widths["priority"] is JsonValue priority && priority.TryGetValue<string>(out var pane) && pane is "sidebar" or "inspector")
                paneWidthPriority = pane;
        }
        if (workspace["card_information"] is JsonObject fields)
            foreach (var (key, _, _) in CardFields)
                if (fields[key] is JsonValue value && value.TryGetValue<bool>(out var enabled)) cardFields[key] = enabled;
        if (workspace["directory_ratio"] is JsonValue split && split.TryGetValue<double>(out var ratio) && double.IsFinite(ratio))
            directoryRatio = Math.Clamp(ratio, 0, 1);
        if (workspace["preview_height"] is JsonValue preview && preview.TryGetValue<double>(out var height) &&
            double.IsFinite(height) && height > 0)
            preferredPreviewHeight = height;
        ApplyPaneWidths();
        ApplySidebarSplit();
        ApplyPreviewHeight();
        ApplyGallerySize();
    }

    private void OnBodySizeChanged(object sender, SizeChangedEventArgs args) => ApplyPaneWidths();
    private void OnSidebarSectionsSizeChanged(object sender, SizeChangedEventArgs args) => ApplySidebarSplit();

    private void ClipSidebarSection(object sender, SizeChangedEventArgs args)
    {
        if (sender is FrameworkElement { Clip: Microsoft.UI.Xaml.Media.RectangleGeometry clip })
            clip.Rect = new(0, 0, args.NewSize.Width, args.NewSize.Height);
    }

    private double SidebarContentHeight => SidebarSections.ActualHeight - SidebarSections.RowDefinitions[1].Height.Value;

    private void ApplySidebarSplit()
    {
        if (SidebarSections == null || SidebarContentHeight <= 0) return;
        var available = SidebarContentHeight;
        var min = Math.Min(MinimumSidebarSectionHeight, available / 2);
        var tree = !layoutPanels.Folders ? 0 : !(layoutPanels.Categories || layoutPanels.Tags) ? available :
            Math.Clamp(available * directoryRatio, min, available - min);
        SidebarSections.RowDefinitions[0].Height = new(layoutPanels.FoldersOnTop ? tree : available - tree);
    }

    private void ChangeDirectoryHeight(double height)
    {
        var available = SidebarContentHeight;
        if (available <= 0) return;
        var minimum = Math.Min(MinimumSidebarSectionHeight, available / 2);
        directoryRatio = Math.Clamp(height, minimum, available - minimum) / available;
        ApplySidebarSplit();
    }

    private (double Budget, double LeftMinimum, double RightMinimum) PaneWidthLimits()
    {
        var padding = BodyGrid.Padding;
        var content = Math.Max(0, BodyGrid.ActualWidth - padding.Left - padding.Right -
            BodyGrid.ColumnDefinitions[1].Width.Value - BodyGrid.ColumnDefinitions[3].Width.Value);
        var budget = content - Math.Min(MinimumGalleryWidth, content * 0.38);
        var left = ShowsSidebar ? MinimumSidebarWidth : 0;
        var right = layoutPanels.Inspector ? MinimumInspectorWidth : 0;
        var minimumScale = Math.Min(1, budget / Math.Max(1, left + right));
        return (budget, left * minimumScale, right * minimumScale);
    }

    private void ApplyPaneWidths()
    {
        if (BodyGrid is null || BodyGrid.ActualWidth <= 0) return;
        var connected = catalog == null || Roots.Any();
        BodyGrid.ColumnDefinitions[1].Width = new(connected && ShowsSidebar ? 12 : 0);
        BodyGrid.ColumnDefinitions[3].Width = new(connected && layoutPanels.Inspector ? 12 : 0);
        if (!connected)
        {
            BodyGrid.ColumnDefinitions[0].Width = BodyGrid.ColumnDefinitions[4].Width = new(0);
            return;
        }
        var (budget, leftMinimum, rightMinimum) = PaneWidthLimits();
        var extra = Math.Max(0, budget - leftMinimum - rightMinimum);
        var left = ShowsSidebar ? Math.Min(extra, Math.Max(0, sidebarWidth - leftMinimum)) : 0;
        var right = layoutPanels.Inspector ? Math.Min(extra, Math.Max(0, inspectorWidth - rightMinimum)) : 0;
        // 空间不足时优先满足最后调整的分栏，对侧空出来后恢复保存的宽度。
        if (paneWidthPriority == "sidebar") right = Math.Min(right, extra - left);
        else if (paneWidthPriority == "inspector") left = Math.Min(left, extra - right);
        else if (left + right > extra)
        {
            var scale = extra / (left + right);
            left *= scale;
            right *= scale;
        }
        BodyGrid.ColumnDefinitions[0].Width = new(leftMinimum + left);
        BodyGrid.ColumnDefinitions[4].Width = new(rightMinimum + right);
    }

    private void OnDividerPressed(object sender, PointerRoutedEventArgs args)
    {
        if (sender is not WorkspaceDivider divider || !args.GetCurrentPoint(divider).Properties.IsLeftButtonPressed || !divider.CapturePointer(args.Pointer)) return;
        dividerPointer = args.Pointer.PointerId;
        divider.Focus(FocusState.Pointer);
        var sidebar = ReferenceEquals(sender, SidebarDivider);
        var position = args.GetCurrentPoint(BodyGrid).Position;
        dividerStart = divider.HorizontalBar ? position.Y : position.X;
        dividerExtent = divider == PreviewDivider ? PreviewWell.ActualHeight :
            divider == TagDivider ? DirectorySection.ActualHeight :
            BodyGrid.ColumnDefinitions[sidebar ? 0 : 4].ActualWidth;
        if (!divider.HorizontalBar) layoutAnchor = CaptureLayoutAnchor();
        args.Handled = true;
    }

    private void OnDividerMoved(object sender, PointerRoutedEventArgs args)
    {
        if (dividerPointer != args.Pointer.PointerId) return;
        var position = args.GetCurrentPoint(BodyGrid).Position;
        if (ReferenceEquals(sender, PreviewDivider)) ChangePreviewHeight(dividerExtent + position.Y - dividerStart);
        else if (ReferenceEquals(sender, TagDivider))
            ChangeDirectoryHeight(dividerExtent + (position.Y - dividerStart) * (layoutPanels.FoldersOnTop ? 1 : -1));
        else
        {
            var sidebar = ReferenceEquals(sender, SidebarDivider);
            var delta = position.X - dividerStart;
            ChangePaneWidth(sidebar, dividerExtent + (sidebar ? delta : -delta));
        }
        args.Handled = true;
    }

    private void OnDividerReleased(object sender, PointerRoutedEventArgs args)
    {
        if (dividerPointer != args.Pointer.PointerId || sender is not Control divider) return;
        FinishDividerDrag();
        divider.ReleasePointerCapture(args.Pointer);
        args.Handled = true;
    }

    private void OnDividerCaptureLost(object sender, PointerRoutedEventArgs args)
    {
        if (dividerPointer == args.Pointer.PointerId) FinishDividerDrag();
    }

    private void FinishDividerDrag()
    {
        dividerPointer = null;
        RestoreLayoutAnchor();
        QueueLayoutSave();
    }

    private void OnDividerKeyDown(object sender, KeyRoutedEventArgs args)
    {
        if (args.Key == VirtualKey.Home)
        {
            ResetDivider(sender);
            args.Handled = true;
            return;
        }
        if (sender is WorkspaceDivider { HorizontalBar: true })
        {
            if (args.Key is not (VirtualKey.Up or VirtualKey.Down)) return;
            var verticalStep = args.Key == VirtualKey.Up ? -12 : 12;
            if (ReferenceEquals(sender, PreviewDivider)) ChangePreviewHeight(PreviewWell.ActualHeight + verticalStep);
            else ChangeDirectoryHeight(DirectorySection.ActualHeight + verticalStep * (layoutPanels.FoldersOnTop ? 1 : -1));
            QueueLayoutSave();
            args.Handled = true;
            return;
        }
        if (args.Key is not (VirtualKey.Left or VirtualKey.Right)) return;
        var sidebar = ReferenceEquals(sender, SidebarDivider);
        var step = args.Key == VirtualKey.Left ? -12 : 12;
        layoutAnchor = CaptureLayoutAnchor();
        var width = BodyGrid.ColumnDefinitions[sidebar ? 0 : 4].Width.Value;
        ChangePaneWidth(sidebar, width + (sidebar ? step : -step));
        RestoreLayoutAnchor();
        QueueLayoutSave();
        args.Handled = true;
    }

    private void OnDividerDoubleTapped(object sender, DoubleTappedRoutedEventArgs args)
    {
        ResetDivider(sender);
        args.Handled = true;
    }

    private void ResetDivider(object divider)
    {
        if (ReferenceEquals(divider, PreviewDivider))
        {
            preferredPreviewHeight = null;
            ApplyPreviewHeight();
        }
        else if (ReferenceEquals(divider, TagDivider))
        {
            directoryRatio = DefaultDirectoryRatio;
            ApplySidebarSplit();
        }
        else
        {
            layoutAnchor ??= CaptureLayoutAnchor();
            if (ReferenceEquals(divider, SidebarDivider))
            {
                sidebarWidth = DefaultSidebarWidth;
                paneWidthPriority = "sidebar";
            }
            if (ReferenceEquals(divider, InspectorDivider))
            {
                inspectorWidth = DefaultInspectorWidth;
                paneWidthPriority = "inspector";
            }
            ApplyPaneWidths();
        }
        RestoreLayoutAnchor();
        QueueLayoutSave();
    }

    private void ChangePaneWidth(bool sidebar, double width)
    {
        var (budget, leftMinimum, rightMinimum) = PaneWidthLimits();
        var minimum = sidebar ? leftMinimum : rightMinimum;
        var otherMinimum = sidebar ? rightMinimum : leftMinimum;
        var target = Math.Clamp(width, minimum, Math.Max(minimum, budget - otherMinimum));
        if (Math.Abs(target - BodyGrid.ColumnDefinitions[sidebar ? 0 : 4].Width.Value) < 0.5) return;
        if (sidebar) sidebarWidth = target;
        else inspectorWidth = target;
        paneWidthPriority = sidebar ? "sidebar" : "inspector";
        ApplyPaneWidths();
    }

    private void QueueLayoutSave()
    {
        layoutDelay.Stop();
        layoutDelay.Start();
    }

    private void OnGalleryPanelLoaded(object sender, RoutedEventArgs args)
    {
        if (sender is ItemsWrapGrid panel) SizeGalleryPanel(panel);
    }

    private void OnGallerySizeChanged(object sender, SizeChangedEventArgs args)
    {
        if (sender is GridView { ItemsPanelRoot: ItemsWrapGrid panel }) UpdateGalleryCacheLength(panel);
    }

    private void UpdateGalleryCacheLength(ItemsWrapGrid panel)
    {
        if (!(panel.ItemWidth > 0 && panel.ItemHeight > 0 && Gallery.ActualWidth > 0 && Gallery.ActualHeight > 0)) return;
        var width = Gallery.ActualWidth - Gallery.Padding.Left - Gallery.Padding.Right;
        var columns = Math.Min(panel.MaximumRowsOrColumns, Math.Max(1, Math.Floor(width / panel.ItemWidth)));
        var visible = columns * Math.Ceiling(Gallery.ActualHeight / panel.ItemHeight);
        // 缩略图预读独立进行，密集窗口只保留少量屏外的实体卡片。
        var cacheLength = visible >= RecentPosterCapacity ? 0.5 : visible >= RecentPosterCapacity / 2 ? 1 : 4;
        if (panel.CacheLength != cacheLength) panel.CacheLength = cacheLength;
    }

    private void SizeGalleryPanel(ItemsWrapGrid panel)
    {
        var lines = (cardFields["name"] ? 1 : 0) + (cardFields["tags"] ? 1 : 0)
            + (cardFields["size"] || cardFields["dimensions"] || cardFields["duration"] ? 1 : 0);
        panel.ItemWidth = thumbnailSize + 12;
        panel.ItemHeight = thumbnailSize - 8 + 21 + lines * 19;
        UpdateGalleryCacheLength(panel);
    }

    private void ApplyGallerySize()
    {
        if (Gallery.ItemsPanelRoot is ItemsWrapGrid panel) SizeGalleryPanel(panel);
        var folderWidth = Math.Round(thumbnailSize / 4) + 54;
        DirectFolderLayout.MinItemWidth = folderWidth;
        DirectFolderLayout.MinItemHeight = folderWidth + 24;
    }

    private void OnThumbnailSizeChanged(object sender, RangeBaseValueChangedEventArgs args)
    {
        if (!initialized || updating || stopped) return;
        layoutAnchor ??= CaptureLayoutAnchor();
        thumbnailSize = args.NewValue;
        ApplyGallerySize();
        RestoreLayoutAnchor();
        QueueLayoutSave();
    }

    private static double AssetContentTop(ListViewBase view) =>
        view.Header is FrameworkElement { Visibility: Visibility.Visible } header ? header.ActualHeight : 0;

    private static double? CaptureFolderOffset(ListViewBase view) =>
        FindGalleryScroller(view) is { } scroll && scroll.VerticalOffset < AssetContentTop(view)
            ? scroll.VerticalOffset : null;

    private (int Index, double? FolderOffset) CaptureLayoutAnchor() =>
        (VisibleIndex, CaptureFolderOffset(ActiveView));

    private void RestoreBrowserPosition(ListViewBase view, int index, double? folderOffset)
    {
        if (collection is not { } data) return;
        DispatcherQueue.TryEnqueue(() =>
        {
            if (collection != data || ActiveView != view || stopped) return;
            if (folderOffset is { } offset)
            {
                var scroll = FindGalleryScroller(view);
                if (offset > 0 || scroll == null) view.UpdateLayout();
                (scroll ?? FindGalleryScroller(view))?.ChangeView(null, Math.Min(offset, AssetContentTop(view)), null, disableAnimation: true);
            }
            else if (data.Count > 0)
                view.ScrollIntoView(data.Row(Math.Clamp(index, 0, data.Count - 1)), ScrollIntoViewAlignment.Leading);
        });
    }

    private void RestoreLayoutAnchor()
    {
        if (layoutAnchor is not { } anchor || collection is not { } data) return;
        if (anchor.FolderOffset != null || data.Count == 0 || ActiveView != Gallery)
        {
            RestoreBrowserPosition(ActiveView, anchor.Index, anchor.FolderOffset);
            return;
        }
        if (queuedLayoutRestore == data) return;
        queuedLayoutRestore = data;
        DispatcherQueue.TryEnqueue(() =>
        {
            if (queuedLayoutRestore != data) return;
            queuedLayoutRestore = null;
            if (collection != data || ActiveView != Gallery || stopped) return;
            var target = Math.Clamp((layoutAnchor ?? anchor).Index, 0, data.Count - 1);
            _ = data.EnsureAsync(target);
            // 重建虚拟化面板的布局，避免沿用缩放前的物理滚动距离。
            var wasUpdating = updating;
            updating = true;
            try
            {
                Gallery.ItemsSource = null;
                Gallery.ItemsSource = data;
                SyncSelectionToView();
            }
            finally { updating = wasUpdating; }
            RestoreBrowserPosition(Gallery, target, null);
        });
    }

    private static ScrollViewer? FindGalleryScroller(DependencyObject root)
    {
        for (var index = 0; index < Microsoft.UI.Xaml.Media.VisualTreeHelper.GetChildrenCount(root); index++)
        {
            var child = Microsoft.UI.Xaml.Media.VisualTreeHelper.GetChild(root, index);
            if (child is ScrollViewer scroll) return scroll;
            if (FindGalleryScroller(child) is { } viewer) return viewer;
        }
        return null;
    }

    private void ShowCardFields(object sender, RoutedEventArgs args)
    {
        var menu = new MenuFlyout();
        if (ThumbnailSlider.Visibility == Visibility.Collapsed)
        {
            var smaller = new MenuFlyoutItem { Text = "缩小缩略图", IsEnabled = thumbnailSize > ThumbnailSlider.Minimum };
            smaller.Click += (_, _) => ThumbnailSlider.Value = Math.Max(ThumbnailSlider.Minimum, thumbnailSize - 16);
            var larger = new MenuFlyoutItem { Text = "放大缩略图", IsEnabled = thumbnailSize < ThumbnailSlider.Maximum };
            larger.Click += (_, _) => ThumbnailSlider.Value = Math.Min(ThumbnailSlider.Maximum, thumbnailSize + 16);
            menu.Items.Add(smaller);
            menu.Items.Add(larger);
            menu.Items.Add(new MenuFlyoutSeparator());
        }
        foreach (var (key, label, _) in CardFields)
        {
            var item = new ToggleMenuFlyoutItem { Text = label, IsChecked = cardFields[key] };
            item.Click += (_, _) => SetCardField(key, item.IsChecked);
            menu.Items.Add(item);
        }
        menu.ShowAt(CardFieldsButton);
    }

    private void SetCardField(string key, bool enabled)
    {
        layoutAnchor ??= CaptureLayoutAnchor();
        cardFields[key] = enabled;
        if (collection is { } data)
            foreach (var row in data.LoadedRows) row.ConfigureCard(cardFields, refresh: true);
        FillVisibleCardMetadata();
        ApplyGallerySize();
        RestoreLayoutAnchor();
        QueueLayoutSave();
    }

    private async Task LoadCardMetadataAsync(MediaAsset row)
    {
        if (service == null || !row.Loaded || !row.SupportsMetadata || ListModeButton.IsChecked == true || stopped) return;
        var needsSize = cardFields["dimensions"] && row.Kind != "audio";
        var needsDuration = cardFields["duration"] && row.Kind is "video" or "audio";
        if (!needsSize && !needsDuration || row.Metadata != null) return;
        var key = row.CacheKey;
        if (cardMetadata.TryGetValue(key, out var cached) && cached.Expires > DateTime.UtcNow)
        {
            if (cached.Data["unavailable"]?.GetValue<bool>() != true) row.SetMetadata(cached.Data);
            return;
        }
        if (metadataPending.Count >= 2 || !metadataPending.Add(key)) return;
        try
        {
            var result = await ReadMetadataAsync(row, interactive: false);
            if (stopped) return;
            var unavailable = result["unavailable"]?.GetValue<bool>() == true;
            cardMetadata[key] = (result, unavailable ? DateTime.UtcNow.AddSeconds(10) : DateTime.MaxValue);
            if (!unavailable) row.SetMetadata(result);
        }
        catch (Exception error) when (error is ServiceException or IOException or TimeoutException)
        {
            cardMetadata[key] = (new JsonObject { ["unavailable"] = true }, DateTime.UtcNow.AddSeconds(10));
        }
        finally
        {
            metadataPending.Remove(key);
            if (cardMetadata.Count > 768) cardMetadata.Remove(cardMetadata.Keys.First());
            FillVisibleCardMetadata();
        }
    }

    private void FillVisibleCardMetadata()
    {
        if (stopped || collection is not { } data || Gallery.ItemsPanelRoot is not ItemsWrapGrid panel) return;
        var first = Math.Max(0, panel.FirstVisibleIndex);
        var last = Math.Min(data.Count - 1, panel.LastVisibleIndex);
        for (var index = first; index <= last && metadataPending.Count < 2; index++)
            if (Gallery.ContainerFromIndex(index) is ContentControl { Content: MediaAsset row }) _ = LoadCardMetadataAsync(row);
    }

    private Task<JsonNode> ReadMetadataAsync(MediaAsset row, bool interactive)
    {
        var readable = row.IsTrash || Roots.Any(root => root["id"]?.GetValue<long>() == row.Root && root["available"]?.GetValue<bool>() != false);
        return service!.CallAsync("metadata", new { id = row.IsTrash ? (object)row.Identifier : row.Id, path = row.Path, root = row.Root, trash = row.IsTrash,
            project_preview_revision = row.ProjectPreviewRevision, interactive, readable });
    }

    private void OnCoverPointerMoved(object sender, PointerRoutedEventArgs args)
    {
        if (sender is not FrameworkElement { Tag: MediaAsset row } cover || row.Kind != "video" || row.IsTrash || args.Pointer.PointerDeviceType != Microsoft.UI.Input.PointerDeviceType.Mouse) return;
        var point = args.GetCurrentPoint(cover);
        if (point.Properties.IsLeftButtonPressed || cover.ActualWidth <= 0) { ClearHover(); return; }
        AimHover(row, point.Position.X / cover.ActualWidth, cover);
    }

    private void OnCoverPointerExited(object sender, PointerRoutedEventArgs args)
    {
        if (ReferenceEquals(sender, hoverCover)) ClearHover();
    }

    private void AimHover(MediaAsset row, double fraction, FrameworkElement? cover = null)
    {
        if (stopped || service == null || catalog?["capabilities"]?["ffmpeg"]?.GetValue<bool>() != true) return;
        var position = (int)Math.Round(Math.Clamp(fraction, 0, 1) * 40) * 2;
        if (row == hoverRow && position == hoverPosition) return;
        if (row != hoverRow)
        {
            hoverRow?.SetHover(null);
            lastFrameRequest = null;
        }
        hoverRow = row;
        hoverCover = cover;
        hoverPosition = position;
        if (hoverFrames.TryGetValue((row.CacheKey, position), out var cached)) row.SetHover(cached.Image, cached.Time);
        else if (!hoverBusy && !hoverDelay.IsEnabled) hoverDelay.Start();
    }

    private async Task RequestHoverFrameAsync()
    {
        if (stopped || service == null || hoverRow is not { } row || hoverBusy) return;
        var key = (row.CacheKey, hoverPosition);
        if (hoverFrames.ContainsKey(key) || key == lastFrameRequest) return;
        lastFrameRequest = key;
        hoverBusy = true;
        try
        {
            await service.CallAsync("hover_focus", new { ids = new[] { row.Id } });
            if (hoverRow != row || stopped) return;
            var result = await service.CallAsync("hover_frame", new { id = row.Id, path = row.Path, root = row.Root, position = key.Item2 });
            if (stopped) return;
            var image = new BitmapImage { DecodePixelWidth = 400, UriSource = new Uri(result["path"]!.ToString()) };
            var time = MediaAsset.Duration(result["duration"], key.Item2 / 80.0);
            hoverFrames[key] = (image, time);
            if (hoverFrames.Count > 24) hoverFrames.Remove(hoverFrames.Keys.First());
            if (hoverRow == row && (hoverPosition == key.Item2 || !hoverFrames.ContainsKey((row.CacheKey, hoverPosition)))) row.SetHover(image, time);
        }
        catch (Exception error) when (error is ServiceException or IOException or TimeoutException) { }
        finally
        {
            hoverBusy = false;
            if (!stopped && hoverRow != null && (hoverRow.CacheKey, hoverPosition) != lastFrameRequest) hoverDelay.Start();
        }
    }

    private void ClearHover()
    {
        hoverDelay.Stop();
        hoverRow?.SetHover(null);
        hoverRow = null;
        hoverCover = null;
        lastFrameRequest = null;
    }
}

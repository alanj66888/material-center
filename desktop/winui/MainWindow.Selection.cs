using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Controls.Primitives;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Input;
using System.Runtime.InteropServices;
using Windows.Foundation;
using Windows.System;
using Windows.UI.Core;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private const int SelectionLimit = 5000;
    private CancellationTokenSource? selectionRead;
    private int? rangeAnchor;
    private uint? rectanglePointer;
    private ScrollViewer? rectangleScroll;
    private Point rectangleStart, pointerPosition;
    private double rectangleStartVisibleY;
    private bool rectangleAdditive, rectangleMoved;
    private (uint Id, ListViewBase View, CatalogCollection Catalog, int Index, Point Origin, ulong Time, bool Control, bool Shift)? assetPointer;
    private (ListViewBase View, CatalogCollection Catalog, int Index, Point Origin, ulong Time)? lastAssetClick;
    private int assetContextRevision;

    [DllImport("user32.dll")]
    private static extern uint GetDoubleClickTime();

    [DllImport("user32.dll")]
    private static extern int GetSystemMetricsForDpi(int index, uint dpi);
    private readonly DispatcherTimer marqueeTimer = new() { Interval = TimeSpan.FromMilliseconds(24) };

    private void InitializeSelectionControls()
    {
        foreach (var view in new ListViewBase[] { Gallery, DetailsList })
        {
            view.AddHandler(UIElement.PointerPressedEvent, new PointerEventHandler(OnSelectionPointerPressed), true);
            view.AddHandler(UIElement.PointerReleasedEvent, new PointerEventHandler(OnSelectionPointerReleased), true);
            view.PreviewKeyDown += OnViewPreviewKeyDown;
        }
        Gallery.PointerMoved += OnRectangleMoved;
        Gallery.PointerReleased += OnRectangleReleased;
        Gallery.PointerCaptureLost += (_, _) => EndRectangle();
        Gallery.PointerCanceled += (_, _) => EndRectangle();
        marqueeTimer.Tick += (_, _) => ScrollRectangle();
    }

    private static bool IsDown(VirtualKey key) => (InputKeyboardSource.GetKeyStateForCurrentThread(key) & CoreVirtualKeyStates.Down) != 0;

    private static T? FindParent<T>(object? source, DependencyObject scope) where T : DependencyObject
    {
        for (var node = source as DependencyObject; node != null && node != scope; node = VisualTreeHelper.GetParent(node))
            if (node is T parent) return parent;
        return null;
    }

    private static SelectorItem? AssetContainerAt(ListViewBase view, object? origin, Point point)
    {
        if (FindParent<SelectorItem>(origin, view) is { } direct && view.IndexFromContainer(direct) >= 0) return direct;
        if (view.ItemsPanelRoot is not { } panel || FindParent<ScrollBar>(origin, view) != null) return null;
        // 统一卡片留白、文字与缩略图的命中范围，仅检查视口已创建的容器。
        foreach (var item in panel.Children.OfType<SelectorItem>())
        {
            if (item.Visibility != Visibility.Visible || item.ActualWidth <= 0 || item.ActualHeight <= 0 ||
                view.IndexFromContainer(item) < 0) continue;
            var bounds = item.TransformToVisual(view).TransformBounds(new Rect(0, 0, item.ActualWidth, item.ActualHeight));
            if (bounds.Contains(point)) return item;
        }
        return null;
    }

    private void CancelSelectionRead() => selectionRead?.Cancel();

    private async Task<MediaAsset?> SelectPositionsAsync(IEnumerable<int> positions, int? activeIndex, bool additive)
    {
        if (collection is not { } source || loading || stopped) return null;
        CancelSelectionRead();
        var requested = positions.Distinct().Take(SelectionLimit + 1).ToArray();
        if (requested.Length > SelectionLimit) { SelectionLimitNotice(); return null; }
        if (additive && requested.Length == 0) return null;
        using var request = new CancellationTokenSource();
        selectionRead = request;
        try
        {
            var rows = await source.ReadPositionsAsync(requested, request.Token);
            if (request.IsCancellationRequested || source != collection || loading || stopped) return null;
            var result = additive ? new Dictionary<string, MediaAsset>(chosen) : new Dictionary<string, MediaAsset>();
            foreach (var row in rows) result[row.Path] = row;
            if (result.Count > SelectionLimit) { SelectionLimitNotice(); return null; }
            chosen.Clear();
            foreach (var (path, row) in result) chosen[path] = row;
            SyncSelectionToView();
            var current = rows.FirstOrDefault(row => row.Index == activeIndex) ?? rows.LastOrDefault() ?? chosen.Values.FirstOrDefault();
            RenderSelection(current);
            RefreshSelectionText();
            return current;
        }
        catch (OperationCanceledException) { }
        catch (ServiceException error) when (error.Status == 409 && collection == source && !request.IsCancellationRequested)
        {
            ShowNotice("素材索引已更新，请重新选择范围。", InfoBarSeverity.Warning);
            await ReloadAsync();
        }
        catch (Exception error)
        {
            if (!request.IsCancellationRequested) ShowNotice(error.Message, InfoBarSeverity.Error);
        }
        finally { if (ReferenceEquals(selectionRead, request)) selectionRead = null; }
        return null;
    }

    private void SelectionLimitNotice() => ShowNotice($"最多可选择 {SelectionLimit:N0} 个素材，请先缩小范围。", InfoBarSeverity.Warning);

    private void SyncSelectionToView()
    {
        if (collection == null) return;
        var previous = updating;
        updating = true;
        try
        {
            ActiveView.SelectedItems.Clear();
            foreach (var row in collection.LoadedRows)
                if (chosen.ContainsKey(row.Path)) ActiveView.SelectedItems.Add(row);
        }
        finally { updating = previous; }
    }

    private void SelectLoadedAsset(MediaAsset row, bool additive, bool toggle = false)
    {
        CancelSelectionRead();
        if (!additive && chosen.Count == 1 && chosen.ContainsKey(row.Path) && selected?.Path == row.Path) return;
        if (additive && !chosen.ContainsKey(row.Path) && chosen.Count >= SelectionLimit)
        {
            SelectionLimitNotice();
            return;
        }
        var previous = updating;
        updating = true;
        try
        {
            if (!additive)
            {
                chosen.Clear();
                ActiveView.SelectedItems.Clear();
            }
            if (toggle && chosen.Remove(row.Path)) ActiveView.SelectedItems.Remove(row);
            else
            {
                chosen[row.Path] = row;
                if (collection?.LoadedAt(row.Index) is { } visible && visible.Path == row.Path &&
                    !ActiveView.SelectedItems.Contains(visible)) ActiveView.SelectedItems.Add(visible);
            }
        }
        finally { updating = previous; }
        RenderSelection(chosen.ContainsKey(row.Path) ? row : chosen.Values.LastOrDefault());
        RefreshSelectionText();
    }

    private Task SelectRangeAsync(int anchor, int target, bool additive)
    {
        var first = Math.Min(anchor, target);
        return SelectPositionsAsync(Enumerable.Range(first, Math.Abs(anchor - target) + 1), target, additive);
    }

    private Task SelectAllAsync()
    {
        if (collection is not { Count: > 0 } data) return Task.CompletedTask;
        if (data.Count > SelectionLimit) { SelectionLimitNotice(); return Task.CompletedTask; }
        rangeAnchor ??= Math.Clamp(VisibleIndex, 0, data.Count - 1);
        return SelectPositionsAsync(Enumerable.Range(0, data.Count), rangeAnchor, additive: false);
    }

    private async void OnViewPreviewKeyDown(object sender, KeyRoutedEventArgs args)
    {
        if (loading || stopped) return;
        var control = IsDown(VirtualKey.Control);
        var shift = IsDown(VirtualKey.Shift);
        if (args.Key == VirtualKey.Back && !control && !shift && history.CanBack)
        {
            args.Handled = true;
            GoBack(this, args);
            return;
        }
        if (args.Key == VirtualKey.Escape && PlayerElement?.IsFullWindow != true && (selectedFolder != null || chosen.Count > 0))
        {
            args.Handled = true;
            if (selectedFolder != null) SelectFolderCard(null);
            else await SelectPositionsAsync([], null, additive: false);
            return;
        }
        if (FindParent<Button>(args.OriginalSource, ActiveView)?.Tag is FolderEntry) return;
        if (selectedFolder is { } folder && args.Key == VirtualKey.Enter && !control && !shift)
        {
            args.Handled = true;
            await OpenBrowseFolderAsync(new("folder", folder.Source, folder.Folder));
            return;
        }
        if (collection is not { Count: > 0 } data) return;
        if (args.Key == VirtualKey.A && control)
        {
            args.Handled = true;
            await SelectAllAsync();
            return;
        }
        if (args.Key == VirtualKey.Enter && !control && !shift && selected is { Index: >= 0, IsTrash: false } original)
        {
            if (FindParent<Button>(args.OriginalSource, ActiveView) != null) return;
            args.Handled = true;
            await OpenAssetAsync("open", original);
            return;
        }
        if (!shift || args.Key is not (VirtualKey.Left or VirtualKey.Right or VirtualKey.Up or VirtualKey.Down or VirtualKey.Home or VirtualKey.End)) return;
        args.Handled = true;
        var from = selected is { Index: >= 0 } row ? row.Index : Math.Clamp(VisibleIndex, 0, data.Count - 1);
        rangeAnchor ??= from;
        var columns = ReferenceEquals(sender, Gallery) ? GalleryColumns() : 1;
        var target = args.Key switch
        {
            VirtualKey.Left => from - 1, VirtualKey.Right => from + 1,
            VirtualKey.Up => from - columns, VirtualKey.Down => from + columns,
            VirtualKey.Home => 0, _ => data.Count - 1
        };
        target = Math.Clamp(target, 0, data.Count - 1);
        await SelectRangeAsync(rangeAnchor.Value, target, control);
        if (collection == data) ActiveView.ScrollIntoView(data.Row(target));
    }

    private async void OnFolderCardKeyDown(object sender, KeyRoutedEventArgs args)
    {
        if (sender is not Button { Tag: FolderEntry folder } card || loading || stopped ||
            IsDown(VirtualKey.Menu) || IsDown(VirtualKey.Control) || IsDown(VirtualKey.Shift)) return;
        if (args.Key == VirtualKey.Enter)
        {
            args.Handled = true;
            SelectFolderCard(folder);
            await OpenBrowseFolderAsync(new("folder", folder.Source, folder.Folder));
            return;
        }
        if (args.Key is not (VirtualKey.Left or VirtualKey.Right or VirtualKey.Up or VirtualKey.Down or VirtualKey.Home or VirtualKey.End) ||
            DirectFolders.ItemsSource is not FolderEntry[] { Length: > 0 } entries) return;
        var current = DirectFolders.GetElementIndex(card);
        if (current < 0) return;
        var spacing = DirectFolderLayout.MinColumnSpacing;
        var columns = Math.Max(1, (int)((DirectFolders.ActualWidth + spacing) / (DirectFolderLayout.MinItemWidth + spacing)));
        var next = args.Key switch
        {
            VirtualKey.Left => current - 1, VirtualKey.Right => current + 1,
            VirtualKey.Up => current - columns, VirtualKey.Down => current + columns,
            VirtualKey.Home => 0, _ => entries.Length - 1
        };
        args.Handled = true;
        next = Math.Clamp(next, 0, entries.Length - 1);
        if (next == current) return;
        var target = DirectFolders.GetOrCreateElement(next);
        SelectFolderCard(entries[next]);
        target.StartBringIntoView(new BringIntoViewOptions { AnimationDesired = false });
        DirectFolders.UpdateLayout();
        target.Focus(FocusState.Keyboard);
    }

    private void OnSelectionPointerPressed(object sender, PointerRoutedEventArgs args)
    {
        if (loading || args.Pointer.PointerDeviceType != PointerDeviceType.Mouse) return;
        var view = (ListViewBase)sender;
        var point = args.GetCurrentPoint(view);
        if (!point.Properties.IsLeftButtonPressed || FindParent<ScrollBar>(args.OriginalSource, view) != null ||
            FindParent<Button>(args.OriginalSource, view) != null) return;
        assetContextRevision++;
        var container = AssetContainerAt(view, args.OriginalSource, point.Position);
        if (container == null && selectedFolder != null) SelectFolderCard(null);
        if (collection is not { Count: > 0 } data) return;
        CancelSelectionRead();
        var additive = (args.KeyModifiers & VirtualKeyModifiers.Control) != 0;
        var extendRange = (args.KeyModifiers & VirtualKeyModifiers.Shift) != 0;
        if (container != null)
        {
            var index = view.IndexFromContainer(container);
            if (index < 0 || index >= data.Count) return;
            // 卡片内部的原生拖放控件也会接收鼠标按下。只在同一张卡片上释放时提交点击。
            assetPointer = (args.Pointer.PointerId, view, data, index, point.Position, point.Timestamp, additive, extendRange);
            container.Focus(FocusState.Pointer);
            if (!additive && !extendRange && data.LoadedAt(index) is { } row && !chosen.ContainsKey(row.Path))
                SelectLoadedAsset(row, additive: false);
            args.Handled = true;
            return;
        }
        lastAssetClick = null;
        if (view == DetailsList && !additive && !extendRange)
        {
            _ = SelectPositionsAsync([], null, additive: false);
            return;
        }
        if (view != Gallery || extendRange || FindGalleryScroller(Gallery) is not { } scroll) return;
        if (point.Position.X >= scroll.ViewportWidth || point.Position.Y >= scroll.ViewportHeight) return;
        if (point.Position.Y + scroll.VerticalOffset < AssetContentTop(Gallery)) return;
        if (!Gallery.CapturePointer(args.Pointer)) return;
        args.Handled = true;
        rectanglePointer = args.Pointer.PointerId;
        rectangleScroll = scroll;
        rectangleAdditive = additive;
        rectangleMoved = false;
        pointerPosition = point.Position;
        rectangleStartVisibleY = pointerPosition.Y;
        rectangleStart = new Point(pointerPosition.X, pointerPosition.Y + scroll.VerticalOffset);
    }

    private async void OnSelectionPointerReleased(object sender, PointerRoutedEventArgs args)
    {
        if (assetPointer is not { } press || press.Id != args.Pointer.PointerId || !ReferenceEquals(sender, press.View)) return;
        var released = args.GetCurrentPoint(press.View);
        if (released.Properties.PointerUpdateKind != PointerUpdateKind.LeftButtonReleased) return;
        assetPointer = null;
        if (collection is not { } data || data != press.Catalog || loading) return;
        var location = released.Position;
        if (Math.Abs(location.X - press.Origin.X) > 7 || Math.Abs(location.Y - press.Origin.Y) > 7 ||
            AssetContainerAt(press.View, args.OriginalSource, location) is not { } container ||
            press.View.IndexFromContainer(container) != press.Index)
        {
            lastAssetClick = null;
            return;
        }
        args.Handled = true;
        if (press.Shift)
        {
            lastAssetClick = null;
            rangeAnchor ??= selected is { Index: >= 0 } active ? active.Index : press.Index;
            await SelectRangeAsync(rangeAnchor.Value, press.Index, press.Control);
            return;
        }
        rangeAnchor = press.Index;
        // 用当前目录快照和卡片位置辨认双击，第一下点击时索引可能还在读取。
        var scale = press.View.XamlRoot.RasterizationScale;
        var dpi = (uint)Math.Round(scale * 96);
        var doubleClick = !press.Control && lastAssetClick is { } previous && previous.View == press.View &&
            previous.Catalog == data && previous.Index == press.Index &&
            press.Time >= previous.Time && press.Time - previous.Time <= GetDoubleClickTime() * 1000UL &&
            Math.Abs(previous.Origin.X - press.Origin.X) * scale <= GetSystemMetricsForDpi(36, dpi) / 2.0 &&
            Math.Abs(previous.Origin.Y - press.Origin.Y) * scale <= GetSystemMetricsForDpi(37, dpi) / 2.0;
        lastAssetClick = doubleClick || press.Control ? null : (press.View, data, press.Index, press.Origin, press.Time);
        var revision = assetContextRevision;
        var row = data.LoadedAt(press.Index);
        if (row != null) SelectLoadedAsset(row, additive: press.Control, toggle: press.Control);
        else
        {
            row = await SelectPositionsAsync([press.Index], press.Index, press.Control);
            if (stopped || loading || data != collection || press.View != ActiveView || revision != assetContextRevision) return;
        }
        if (doubleClick && row != null && selected?.Path == row.Path) await OpenQuickPreviewAsync();
    }

    private void OnRectangleMoved(object sender, PointerRoutedEventArgs args)
    {
        if (rectanglePointer != args.Pointer.PointerId) return;
        pointerPosition = args.GetCurrentPoint(Gallery).Position;
        rectangleMoved |= Math.Abs(pointerPosition.X - rectangleStart.X) > 4 || Math.Abs(pointerPosition.Y - rectangleStartVisibleY) > 4;
        if (!rectangleMoved) return;
        if (!marqueeTimer.IsEnabled) marqueeTimer.Start();
        PaintRectangle();
        args.Handled = true;
    }

    private void PaintRectangle()
    {
        if (rectangleScroll is not { } scroll) return;
        var x = Math.Clamp(pointerPosition.X, 0, scroll.ViewportWidth);
        var y = Math.Clamp(pointerPosition.Y, 0, scroll.ViewportHeight);
        var startY = Math.Clamp(rectangleStart.Y - scroll.VerticalOffset, 0, scroll.ViewportHeight);
        Canvas.SetLeft(SelectionRectangle, Math.Min(x, rectangleStart.X));
        Canvas.SetTop(SelectionRectangle, Math.Min(y, startY));
        SelectionRectangle.Width = Math.Abs(x - rectangleStart.X);
        SelectionRectangle.Height = Math.Abs(y - startY);
        SelectionRectangle.Visibility = Visibility.Visible;
    }

    private void ScrollRectangle()
    {
        if (rectangleScroll is not { } scroll) return;
        const double edge = 34;
        var direction = pointerPosition.Y < edge ? -1 : pointerPosition.Y > scroll.ViewportHeight - edge ? 1 : 0;
        if (direction != 0) scroll.ChangeView(null, Math.Clamp(scroll.VerticalOffset + 28 * direction, 0, scroll.ScrollableHeight), null, true);
        PaintRectangle();
    }

    private async void OnRectangleReleased(object sender, PointerRoutedEventArgs args)
    {
        if (rectanglePointer != args.Pointer.PointerId || rectangleScroll is not { } scroll) return;
        var additive = rectangleAdditive;
        var end = new Point(Math.Clamp(pointerPosition.X, 0, scroll.ViewportWidth), Math.Clamp(pointerPosition.Y, 0, scroll.ViewportHeight) + scroll.VerticalOffset);
        var indices = rectangleMoved ? HitRectangle(rectangleStart, end) : [];
        EndRectangle();
        Gallery.ReleasePointerCapture(args.Pointer);
        args.Handled = true;
        if (indices.Length > 0) rangeAnchor = indices[0];
        await SelectPositionsAsync(indices, indices.LastOrDefault(), additive);
    }

    private void EndRectangle()
    {
        marqueeTimer.Stop();
        rectanglePointer = null;
        rectangleScroll = null;
        if (SelectionRectangle != null) SelectionRectangle.Visibility = Visibility.Collapsed;
    }

    private int GalleryColumns()
    {
        if (Gallery.ItemsPanelRoot is not ItemsWrapGrid { ItemWidth: > 0 } panel || FindGalleryScroller(Gallery) is not { } scroll) return 1;
        return Math.Clamp((int)(scroll.ViewportWidth / panel.ItemWidth), 1, panel.MaximumRowsOrColumns);
    }

    private int[] HitRectangle(Point start, Point end)
    {
        if (collection is not { Count: > 0 } data || Gallery.ItemsPanelRoot is not ItemsWrapGrid { ItemWidth: > 0, ItemHeight: > 0 } panel) return [];
        var columns = GalleryColumns();
        var left = Math.Min(start.X, end.X);
        var right = Math.Max(start.X, end.X);
        var assetTop = AssetContentTop(Gallery);
        var top = Math.Max(0, Math.Min(start.Y, end.Y) - assetTop);
        var bottom = Math.Max(start.Y, end.Y) - assetTop;
        if (left == right || top >= bottom) return [];
        var indices = new List<int>();
        var firstRow = Math.Max(0, (int)(top / panel.ItemHeight));
        var lastRow = Math.Min((data.Count - 1) / columns, (int)(bottom / panel.ItemHeight));
        for (var row = firstRow; row <= lastRow; row++)
        {
            var y = row * panel.ItemHeight;
            if (y >= bottom || y + panel.ItemHeight - 8 <= top) continue;
            for (var column = 0; column < columns; column++)
            {
                var index = row * columns + column;
                var x = column * panel.ItemWidth;
                if (index >= data.Count || x >= right || x + panel.ItemWidth - 8 <= left) continue;
                indices.Add(index);
                if (indices.Count > SelectionLimit) return indices.ToArray();
            }
        }
        return indices.ToArray();
    }
}

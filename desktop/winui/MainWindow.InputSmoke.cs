using System.Runtime.InteropServices;
using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Windows.Foundation;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private string smokeDragState = "";
    private string? smokeOpenedOriginal;
    private int smokeOriginalOpenCount;
    private int smokeCopiedFiles;
    private string? smokeFileCopy;
    private string? smokeContextTarget;
    // 用测试窗口的实际布局将 DIP 换算成屏幕坐标，驱动不需要猜测控件位置。
    [StructLayout(LayoutKind.Sequential)] private struct ScreenPoint { public int X, Y; }
    [DllImport("user32.dll")] private static extern bool ClientToScreen(IntPtr window, ref ScreenPoint origin);

    private static Button? FindCardFavorite(DependencyObject root)
    {
        for (var i = 0; i < VisualTreeHelper.GetChildrenCount(root); i++)
        {
            var child = VisualTreeHelper.GetChild(root, i);
            if (child is Button { Tag: MediaAsset, ActualWidth: > 0 } favorite) return favorite;
            if (FindCardFavorite(child) is { } nested) return nested;
        }
        return null;
    }

    private static IEnumerable<MenuFlyoutItemBase> ReadMenuItems(DependencyObject? root)
    {
        if (root == null) yield break;
        if (root is MenuFlyoutItemBase { Visibility: Visibility.Visible } item && item is MenuFlyoutItem or MenuFlyoutSubItem)
            yield return item;
        for (var index = 0; index < VisualTreeHelper.GetChildrenCount(root); index++)
            foreach (var child in ReadMenuItems(VisualTreeHelper.GetChild(root, index))) yield return child;
    }

    private static Button? FindDialogButton(DependencyObject root, string label)
    {
        if (root is Button { Content: string text, ActualWidth: > 0, IsEnabled: true } button && text == label)
            return button;
        for (var index = 0; index < VisualTreeHelper.GetChildrenCount(root); index++)
            if (FindDialogButton(VisualTreeHelper.GetChild(root, index), label) is { } match) return match;
        return null;
    }

    private async Task RunInputSmokeAsync(string report)
    {
        var source = Option("--smoke-samples") ?? throw new ArgumentException("缺少隔离输入样例");
        await ConnectPathAsync(source);
        await NavigateAsync(new("folder", route.Source, Sort: "name", Recursive: Option("--smoke-input-recursive") == "enabled"));
        await UntilAsync(() => collection?.Count == 90 && Gallery.ContainerFromIndex(2) is FrameworkElement { ActualWidth: > 0 }, "输入测试布局");
        var taggedSamples = new[] { collection!.Row(0), collection.Row(2) };
        await service!.ActionAsync("tags", new
        {
            ids = taggedSamples.Select(row => row.Id), tags = new[] { "右键验收" }, expected_paths = ExpectedPaths(taggedSamples)
        });
        await ReloadAsync();
        if (Option("--smoke-input-pending") == "enabled" && collection is { } loaded)
        {
            // 模拟素材卡片已经显示，后台整页索引还未返回。单项读取仍走真实服务。
            var pending = new CatalogCollection(service, loaded.Query, DispatcherQueue, () => VisibleIndex);
            pending.Initialize(new System.Text.Json.Nodes.JsonObject
            {
                ["total"] = loaded.Count, ["size"] = loaded.TotalSize, ["offset"] = 0,
                ["files"] = new System.Text.Json.Nodes.JsonArray()
            });
            loaded.Cancelled = true;
            collection = pending;
            ActiveView.ItemsSource = pending;
        }
        var hwnd = WinRT.Interop.WindowNative.GetWindowHandle(this);
        var pointerLog = "";
        var moveLog = "";
        var dropLog = "";
        RootGrid.AddHandler(UIElement.PointerPressedEvent, new PointerEventHandler((_, args) =>
        {
            var position = args.GetCurrentPoint(RootGrid).Position;
            pointerLog = $"{position} · {args.OriginalSource?.GetType().Name} · {args.Handled}";
        }), true);
        RootGrid.AddHandler(UIElement.DragOverEvent, new DragEventHandler((_, args) =>
            dropLog = string.Join(",", args.DataView.AvailableFormats) + " · " + args.AcceptedOperation), true);
        RootGrid.AddHandler(UIElement.PointerMovedEvent, new PointerEventHandler((_, args) =>
        {
            var position = args.GetCurrentPoint(RootGrid).Position;
            moveLog = $"{position} · {args.OriginalSource?.GetType().Name} · {args.Pointer.PointerId} · {args.GetCurrentPoint(RootGrid).Properties.IsLeftButtonPressed}";
        }), true);
        var timer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(90) };
        timer.Tick += (_, _) =>
        {
            if (stopped) { timer.Stop(); return; }
            var scale = RootGrid.XamlRoot.RasterizationScale;
            var origin = new ScreenPoint();
            if (!ClientToScreen(hwnd, ref origin)) return;
            int[] Coordinate(FrameworkElement element, double x = 0.5, double y = 0.5)
            {
                var point = element.TransformToVisual(RootGrid).TransformPoint(new Point(element.ActualWidth * x, element.ActualHeight * y));
                return [origin.X + (int)Math.Round(point.X * scale), origin.Y + (int)Math.Round(point.Y * scale)];
            }
            var cards = new Dictionary<int, int[]>();
            var favoriteButtons = new Dictionary<int, int[]>();
            var folderCards = new Dictionary<string, int[]>();
            var folderOutlined = "";
            if (DirectFolders.ItemsSource is FolderEntry[] entries)
            {
                for (var index = 0; index < entries.Length; index++)
                {
                    if (DirectFolders.TryGetElement(index) is not Button { ActualWidth: > 0, Tag: FolderEntry folder } card) continue;
                    folderCards[folder.Folder] = Coordinate(card);
                    if (card.Content is Grid content && content.Children.LastOrDefault() is Border { Visibility: Visibility.Visible })
                        folderOutlined = folder.Folder;
                }
            }
            for (var index = 0; index < Math.Min(9, collection?.Count ?? 0); index++)
                if (ActiveView.ContainerFromIndex(index) is FrameworkElement { ActualWidth: > 0 } card)
                {
                    cards[index] = Coordinate(card, 0.38, 0.35);
                    if (FindCardFavorite(card) is { } favorite) favoriteButtons[index] = Coordinate(favorite);
                }
            var visible = FindGalleryScroller(Gallery);
            var focused = FocusManager.GetFocusedElement(RootGrid.XamlRoot);
            var popups = VisualTreeHelper.GetOpenPopupsForXamlRoot(RootGrid.XamlRoot);
            var menuItems = popups.SelectMany(popup => ReadMenuItems(popup.Child)).ToArray();
            var locateMenu = menuItems.OfType<MenuFlyoutItem>().FirstOrDefault(item =>
                item.Text == "在素材库中定位" && item.ActualWidth > 0);
            var refreshFolderMenu = menuItems.OfType<MenuFlyoutItem>().FirstOrDefault(item =>
                item.Text == "刷新此文件夹" && item.ActualWidth > 0);
            var removeTagMenu = menuItems.OfType<MenuFlyoutItem>().FirstOrDefault(item => item.Text == "移除标签…" && item.ActualWidth > 0);
            var pinMenu = menuItems.OfType<MenuFlyoutItem>().FirstOrDefault(item =>
                item.ActualWidth > 0 && item.Text is "固定到快速访问" or "从快速访问取消固定");
            var pinnedFolder = PinnedFolders.ContainerFromIndex(0) as FrameworkElement;
            var smartRow = SmartFolderList.ContainerFromIndex(0) as FrameworkElement;
            var removeSmart = menuItems.OfType<MenuFlyoutItem>().FirstOrDefault(item => item.Text == "移除智能文件夹" && item.ActualWidth > 0);
            var updateSmart = menuItems.OfType<MenuFlyoutItem>().FirstOrDefault(item => item.Text == "用当前筛选更新" && item.ActualWidth > 0);
            var renameSmart = menuItems.OfType<MenuFlyoutItem>().FirstOrDefault(item => item.Text == "重命名…" && item.ActualWidth > 0);
            var rootItem = FolderTree.RootNodes.FirstOrDefault() is { } node ? FolderTree.ContainerFromNode(node) as FrameworkElement : null;
            var tagLine = VisualTreeHelper.GetChildrenCount(TagDivider) > 0 &&
                VisualTreeHelper.GetChild(TagDivider, 0) is Grid { Children.Count: > 0 } dividerTemplate
                ? dividerTemplate.Children[0] as Border : null;
            var galleryBottom = Coordinate(Gallery, 1, 1);
            var auditionClose = AuditionTray.Visibility == Visibility.Visible && CloseAuditionButton.ActualHeight > 0
                ? Coordinate(CloseAuditionButton) : null;
            var sidebarTag = TagsList.ContainerFromIndex(0) as FrameworkElement;
            var removalChoices = tagRemovalDialog?.Content as ListView;
            var firstRemovalChoice = removalChoices?.ContainerFromIndex(0) as FrameworkElement;
            var smartSubmit = smartFolderDialog is { IsLoaded: true } nameDialog
                ? FindDialogButton(nameDialog, nameDialog.PrimaryButtonText) : null;
            var renameSubmit = renameAssetDialog is { IsLoaded: true } renameDialog
                ? FindDialogButton(renameDialog, renameDialog.PrimaryButtonText) : null;
            var state = new
            {
                ok = true, hwnd = hwnd.ToInt64(), scale, cards, pointerLog, moveLog, dividerPointer, dropLog, shellDropStatus,
                favorite_buttons = favoriteButtons, drag_state = smokeDragState, folder_cards = folderCards,
                folder = route.Folder, folder_selected = selectedFolder?.Folder, folder_outlined = folderOutlined,
                pin_menu = pinMenu == null ? null : Coordinate(pinMenu),
                refresh_folder_menu = refreshFolderMenu == null ? null : Coordinate(refreshFolderMenu),
                pinned_folder = pinnedFolder is { ActualHeight: > 0 } ? Coordinate(pinnedFolder) : null,
                pinned_count = PinnedFolders.Items.Count,
                smart_save = SaveSmartFolderButton is { Visibility: Visibility.Visible, ActualHeight: > 0 } ? Coordinate(SaveSmartFolderButton) : null,
                smart_row = smartRow is { ActualHeight: > 0 } ? Coordinate(smartRow) : null,
                smart_count = SmartFolderList.Items.Count, smart_active = ActiveSmartFolder?.Name,
                smart_dialog = smartFolderDialog?.IsLoaded == true && ReferenceEquals(focused, smartFolderDialog.Content),
                smart_submit = smartSubmit == null ? null : Coordinate(smartSubmit),
                smart_remove = removeSmart == null ? null : Coordinate(removeSmart),
                smart_update = updateSmart == null ? null : Coordinate(updateSmart),
                smart_rename = renameSmart == null ? null : Coordinate(renameSmart),
                asset_count = collection?.Count ?? 0,
                advanced_button = Coordinate(AdvancedFiltersButton),
                advanced_active = AdvancedFilterIndicator.Visibility == Visibility.Visible,
                advanced_open = advancedFiltersDialog?.IsLoaded == true && focused is TextBox,
                advanced_text = advancedFiltersDialog?.IsLoaded == true ? (focused as TextBox)?.Text : null,
                folder_focus = focused is Button { Tag: FolderEntry targetedFolder } ? targetedFolder.Folder : null,
                sidebar_tag = sidebarTag is { ActualHeight: > 0 } ? Coordinate(sidebarTag) : null,
                tag_batch_button = BatchTagsButton is { Visibility: Visibility.Visible, ActualHeight: > 0 } ? Coordinate(BatchTagsButton) : null,
                tag_remove_choice = firstRemovalChoice is { ActualHeight: > 0 } ? Coordinate(firstRemovalChoice) : null,
                tag_remove_menu = removeTagMenu == null ? null : Coordinate(removeTagMenu),
                locate_menu = locateMenu == null ? null : Coordinate(locateMenu),
                windows_menu = menuItems.OfType<MenuFlyoutItem>().FirstOrDefault(item => item.Text == "显示更多选项")
                    is { } windowsMenu ? Coordinate(windowsMenu) : null,
                windows_menu_by_folder = menuItems.OfType<MenuFlyoutSubItem>().FirstOrDefault(item => item.Text == "按文件夹显示更多选项")
                    is { } folderWindowsMenu ? Coordinate(folderWindowsMenu) : null,
                windows_menu_groups = menuItems.OfType<MenuFlyoutItem>()
                    .Where(item => item.CommandParameter is string folder && item.Text.StartsWith(folder + " · ", StringComparison.Ordinal))
                    .ToDictionary(item => (string)item.CommandParameter, item => Coordinate(item)),
                tag_remove_ok = tagRemovalDialog?.IsPrimaryButtonEnabled == true,
                tag_remove_open = tagRemovalDialog != null,
                tagged_selected = chosen.Values.Count(row => SplitTags(row.Tags).Contains("右键验收")),
                details_title = AssetTitle.Text, details_heading = PreviewHeading.Text,
                rename_input = (focused as TextBox)?.Name == "RenameAssetInput",
                rename_submit = renameSubmit == null ? null : Coordinate(renameSubmit),
                loading, scanning, status = StatusText.Text,
                back_button = Coordinate(BackButton), forward_button = Coordinate(ForwardButton),
                list_mode = ListModeButton.IsChecked == true,
                favorites = collection?.LoadedRows.Where(row => row.Favorite).Select(row => row.Index).ToArray(),
                chosen = chosen.Values.Select(row => row.Index).Order().ToArray(),
                title = ScopeTitle.Text, query = SearchBox.Text,
                focus = (focused as FrameworkElement)?.Name,
                focus_search = FindParent<AutoSuggestBox>(focused, RootGrid) == SearchBox,
                audition_state = auditionPlayer?.PlaybackSession.PlaybackState.ToString(),
                audition_menu = menuItems.OfType<MenuFlyoutItem>().FirstOrDefault(item => item.Text == "试听音频") is { } auditionMenu
                    ? Coordinate(auditionMenu) : null,
                audition_close = auditionClose != null && auditionClose[1] > galleryBottom[1] ? auditionClose : null,
                gallery_a = Coordinate(Gallery, 0, 0), gallery_b = galleryBottom,
                sidebar = Coordinate(SidebarDivider), inspector = Coordinate(InspectorDivider),
                tag_divider = tagLine == null ? null : Coordinate(tagLine, 0.9),
                tag_divider_width = tagLine?.ActualWidth ?? 0,
                tag_section_width = SidebarSections.ActualWidth,
                tag_boundary = Coordinate(DirectorySection, 0.5, 1)[1],
                folder_tree_bottom = Coordinate(FolderTree, 0.5, 1)[1],
                tag_divider_tooltip = ToolTipService.GetToolTip(TagDivider) != null,
                preview_divider = Coordinate(PreviewDivider), preview_height = PreviewWell.ActualHeight,
                connect_visible = ConnectButton.Visibility == Visibility.Visible,
                drop_target = Coordinate(ScopeTitle),
                settings = Coordinate(SettingsButton), library_manage = Coordinate(LibraryManageButton),
                layout_menu = Coordinate(LayoutMenuButton), layout_dialog = showingLayoutDialog,
                layout_save = menuItems.OfType<MenuFlyoutItem>().FirstOrDefault(item => item.Text == "另存为新布局…")
                    is { } saveLayout ? Coordinate(saveLayout) : null,
                layout_choices = menuItems.OfType<ToggleMenuFlyoutItem>().Where(item => savedLayouts.ContainsKey(item.Text))
                    .ToDictionary(item => item.Text, item => Coordinate(item)),
                active_layout = activeLayoutName, layout_panels = layoutPanels,
                library_node = rootItem == null ? null : Coordinate(rootItem, 0.6),
                settings_open = settingsDialog?.IsLoaded == true,
                sidebar_width = sidebarWidth, inspector_width = inspectorWidth,
                directory_height = SidebarSections.RowDefinitions[0].ActualHeight,
                offset = visible?.VerticalOffset ?? 0, columns = GalleryColumns(),
                marquee = SelectionRectangle.Visibility == Visibility.Visible,
                preview = quickPreview == null ? 0 : WinRT.Interop.WindowNative.GetWindowHandle(quickPreview).ToInt64(),
                preview_index = quickPreview?.Asset?.Index,
                opened_original = smokeOpenedOriginal,
                original_open_count = smokeOriginalOpenCount,
                copied_files = smokeCopiedFiles,
                file_copy = smokeFileCopy,
                context_target = smokeContextTarget,
                context_menu = popups.Count,
                menu_commands = menuItems.Select(item => item is MenuFlyoutItem command ? command.Text : ((MenuFlyoutSubItem)item).Text).ToArray()
            };
            var temp = report + ".tmp";
            try
            {
                File.WriteAllText(temp, JsonSerializer.Serialize(state));
                File.Move(temp, report, overwrite: true);
            }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException)
            {
                // 下一次轮询重试，驱动可能正在读取上一个快照。
            }
        };
        Closed += (_, _) => timer.Stop();
        timer.Start();
        Activate();
    }
}

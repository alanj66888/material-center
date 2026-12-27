using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private sealed record LayoutPanels(bool Sidebar = true, bool Inspector = true, bool Folders = true,
        bool Categories = true, bool Tags = true, bool FoldersOnTop = true)
    {
        [System.Text.Json.Serialization.JsonIgnore]
        public bool HasSidebarSections => Folders || Categories || Tags;
    }

    private sealed record WorkspaceLayout(double SidebarWidth, double InspectorWidth, string? WidthPriority,
        double DirectoryRatio, double? PreviewHeight, double ThumbnailSize, bool List,
        Dictionary<string, bool> CardInformation, LayoutPanels Panels);

    private readonly Dictionary<string, WorkspaceLayout> savedLayouts = new(StringComparer.OrdinalIgnoreCase);
    private LayoutPanels layoutPanels = new();
    private string? activeLayoutName;
    private bool showingLayoutDialog;
    private bool ShowsSidebar => layoutPanels.Sidebar && layoutPanels.HasSidebarSections;

    private static T? ReadLayoutState<T>(JsonNode? value) where T : class
    {
        try { return value?.Deserialize<T>(); }
        catch (JsonException) { return null; }
    }

    private void RestoreLayoutPresets(JsonNode workspace)
    {
        layoutPanels = ReadLayoutState<LayoutPanels>(workspace["layout_panels"]) ?? new();
        if (workspace["layout_presets"] is JsonObject layouts)
        {
            foreach (var (name, value) in layouts)
                if (!string.IsNullOrWhiteSpace(name) && ReadLayoutState<WorkspaceLayout>(value) is { } layout)
                    savedLayouts[name] = layout;
        }
        var active = workspace["active_layout"]?.ToString();
        activeLayoutName = active != null && savedLayouts.ContainsKey(active) ? active : null;
    }

    private WorkspaceLayout CaptureWorkspaceLayout() =>
        new(sidebarWidth, inspectorWidth, paneWidthPriority, directoryRatio, preferredPreviewHeight, thumbnailSize,
            ListModeButton.IsChecked == true, new Dictionary<string, bool>(cardFields), layoutPanels);

    private void ApplyWorkspaceLayout(string? name, WorkspaceLayout layout)
    {
        var anchor = CaptureLayoutAnchor();
        var changeView = (ListModeButton.IsChecked == true) != layout.List;
        activeLayoutName = name;
        layoutPanels = layout.Panels ?? new();
        sidebarWidth = double.IsFinite(layout.SidebarWidth) && layout.SidebarWidth > 0 ? layout.SidebarWidth : DefaultSidebarWidth;
        inspectorWidth = double.IsFinite(layout.InspectorWidth) && layout.InspectorWidth > 0 ? layout.InspectorWidth : DefaultInspectorWidth;
        paneWidthPriority = layout.WidthPriority is "sidebar" or "inspector" ? layout.WidthPriority : null;
        directoryRatio = double.IsFinite(layout.DirectoryRatio) ? Math.Clamp(layout.DirectoryRatio, 0, 1) : DefaultDirectoryRatio;
        preferredPreviewHeight = layout.PreviewHeight is { } height && double.IsFinite(height) && height > 0 ? height : null;
        thumbnailSize = double.IsFinite(layout.ThumbnailSize) ? Math.Clamp(layout.ThumbnailSize, 120, 300) : DefaultThumbnailSize;
        foreach (var (key, _, fallback) in CardFields)
            cardFields[key] = layout.CardInformation?.GetValueOrDefault(key, fallback) ?? fallback;
        if (collection is { } data)
            foreach (var row in data.LoadedRows) row.ConfigureCard(cardFields, refresh: true);

        var wasUpdating = updating;
        updating = true;
        ThumbnailSlider.Value = thumbnailSize;
        ListModeButton.IsChecked = layout.List;
        updating = wasUpdating;
        ApplyWorkspacePanels();
        ApplyPreviewHeight();
        ApplyGallerySize();
        if (changeView) ToggleView(this, new RoutedEventArgs());
        RestoreBrowserPosition(ActiveView, anchor.Index, anchor.FolderOffset);
        FillVisibleCardMetadata();
        QueueLayoutSave();
    }

    private void ApplyWorkspacePanels()
    {
        var connected = catalog == null || Roots.Any();
        SidebarPane.Visibility = SidebarDivider.Visibility = connected && ShowsSidebar ? Visibility.Visible : Visibility.Collapsed;
        InspectorPane.Visibility = InspectorDivider.Visibility = connected && layoutPanels.Inspector ? Visibility.Visible : Visibility.Collapsed;
        DirectorySection.Visibility = layoutPanels.Folders ? Visibility.Visible : Visibility.Collapsed;
        SidebarCategories.Visibility = layoutPanels.Categories ? Visibility.Visible : Visibility.Collapsed;
        SidebarTagsSection.Visibility = layoutPanels.Tags ? Visibility.Visible : Visibility.Collapsed;
        var showLower = layoutPanels.Categories || layoutPanels.Tags;
        SidebarLowerSection.Visibility = showLower ? Visibility.Visible : Visibility.Collapsed;
        TagDivider.Visibility = layoutPanels.Folders && showLower ? Visibility.Visible : Visibility.Collapsed;
        SidebarSections.RowDefinitions[1].Height = new(TagDivider.Visibility == Visibility.Visible ? 6 : 0);
        Grid.SetRow(DirectorySection, layoutPanels.FoldersOnTop ? 0 : 2);
        Grid.SetRow(SidebarLowerSection, layoutPanels.FoldersOnTop ? 2 : 0);
        ApplySidebarSplit();
        ApplyPaneWidths();
    }

    private void OnLayoutMenuOpening(object sender, object args)
    {
        if (sender is not MenuFlyout menu) return;
        menu.Items.Clear();
        foreach (var (name, layout) in savedLayouts.OrderBy(pair => pair.Key, StringComparer.CurrentCultureIgnoreCase))
        {
            var item = new ToggleMenuFlyoutItem { Text = name, IsChecked = activeLayoutName == name };
            item.Click += (_, _) => ApplyWorkspaceLayout(name, layout);
            menu.Items.Add(item);
        }
        if (savedLayouts.Count > 0) menu.Items.Add(new MenuFlyoutSeparator());

        var panes = new MenuFlyoutSubItem { Text = "调整面板" };
        AddPanelSwitch("左侧栏", layoutPanels.Sidebar, enabled => layoutPanels with { Sidebar = enabled });
        AddPanelSwitch("右侧预览与详情", layoutPanels.Inspector, enabled => layoutPanels with { Inspector = enabled });
        panes.Items.Add(new MenuFlyoutSeparator());
        AddPanelSwitch("文件夹树", layoutPanels.Folders, enabled => layoutPanels with { Folders = enabled, Sidebar = true });
        AddPanelSwitch("分类和收藏", layoutPanels.Categories, enabled => layoutPanels with { Categories = enabled, Sidebar = true });
        AddPanelSwitch("标签", layoutPanels.Tags, enabled => layoutPanels with { Tags = enabled, Sidebar = true });
        AddPanelSwitch("文件夹树置顶", layoutPanels.FoldersOnTop, enabled => layoutPanels with { FoldersOnTop = enabled });
        menu.Items.Add(panes);
        MenuFlyoutItem AddCommand(string text, Action action)
        {
            var item = new MenuFlyoutItem { Text = text };
            item.Click += (_, _) => action();
            menu.Items.Add(item);
            return item;
        }
        AddCommand("另存为新布局…", () => _ = SaveLayoutAsAsync());
        if (activeLayoutName is { } current)
        {
            AddCommand($"更新「{current}」", () => _ = SaveNamedLayoutAsync(current));
            AddCommand($"删除「{current}」…", () => _ = DeleteLayoutAsync(current));
        }
        menu.Items.Add(new MenuFlyoutSeparator());
        AddCommand("恢复默认布局", () => ApplyWorkspaceLayout(null, new WorkspaceLayout(
            DefaultSidebarWidth, DefaultInspectorWidth, null, DefaultDirectoryRatio, null, DefaultThumbnailSize,
            false, CardFields.ToDictionary(field => field.Key, field => field.Default), new())));

        void AddPanelSwitch(string label, bool enabled, Func<bool, LayoutPanels> change)
        {
            var item = new ToggleMenuFlyoutItem { Text = label, IsChecked = enabled };
            item.Click += (_, _) =>
            {
                layoutAnchor = CaptureLayoutAnchor();
                layoutPanels = change(item.IsChecked);
                ApplyWorkspacePanels();
                RestoreLayoutAnchor();
                QueueLayoutSave();
            };
            panes.Items.Add(item);
        }
    }

    private async Task SaveLayoutAsAsync()
    {
        if (showingLayoutDialog || stopped) return;
        showingLayoutDialog = true;
        try
        {
            var name = new TextBox { Header = "布局名称", PlaceholderText = "例如：浏览、审片或专注", MaxLength = 60 };
            var dialog = new ContentDialog
            {
                XamlRoot = RootGrid.XamlRoot, RequestedTheme = RootGrid.ActualTheme, Title = "另存为新布局", Content = name,
                PrimaryButtonText = "保存", CloseButtonText = "取消", DefaultButton = ContentDialogButton.Primary,
                IsPrimaryButtonEnabled = false
            };
            name.TextChanged += (_, _) =>
            {
                var value = name.Text.Trim();
                dialog.IsPrimaryButtonEnabled = value.Length > 0 && !savedLayouts.ContainsKey(value);
            };
            var submittedFromKeyboard = false;
            name.PreviewKeyDown += (_, key) =>
            {
                if (key.Key != Windows.System.VirtualKey.Enter || !dialog.IsPrimaryButtonEnabled) return;
                key.Handled = true;
                submittedFromKeyboard = true;
                dialog.Hide();
            };
            dialog.Opened += (_, _) => name.Focus(FocusState.Programmatic);
            var result = await dialog.ShowAsync();
            if (!stopped && (submittedFromKeyboard || result == ContentDialogResult.Primary))
                await SaveNamedLayoutAsync(name.Text.Trim());
        }
        finally { showingLayoutDialog = false; }
    }

    private async Task SaveNamedLayoutAsync(string name)
    {
        savedLayouts[name] = CaptureWorkspaceLayout();
        activeLayoutName = name;
        try
        {
            await PersistAsync(reportFailure: true);
            StatusText.Text = $"已保存布局「{name}」";
        }
        catch (Exception error) { ShowNotice($"布局保存失败：{error.Message}", InfoBarSeverity.Error); }
    }

    private async Task DeleteLayoutAsync(string name)
    {
        if (showingLayoutDialog || stopped) return;
        showingLayoutDialog = true;
        try
        {
            var dialog = new ContentDialog
            {
                XamlRoot = RootGrid.XamlRoot, RequestedTheme = RootGrid.ActualTheme,
                Title = $"删除布局「{name}」？", Content = "当前窗口会继续使用现在的布局。",
                PrimaryButtonText = "删除", CloseButtonText = "取消", DefaultButton = ContentDialogButton.Close
            };
            if (await dialog.ShowAsync() != ContentDialogResult.Primary || stopped) return;
            savedLayouts.Remove(name);
            if (activeLayoutName == name) activeLayoutName = null;
            await PersistAsync();
        }
        finally { showingLayoutDialog = false; }
    }
}

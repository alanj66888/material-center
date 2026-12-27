using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private ContentDialog? settingsDialog;
    private bool restoreWorkspace = true;
    private bool backgroundThumbnails = true;

    private async void ShowSettings(object sender, RoutedEventArgs args)
    {
        if (!initialized || stopped || service is not { } current || settingsDialog != null ||
            sharedDialog != null || folderPathDialog != null || advancedFiltersDialog != null ||
            organizerDialog != null || pickingFolder) return;
        var tabs = new TabView
        {
            IsAddTabButtonVisible = false, CanReorderTabs = false,
            TabWidthMode = TabViewWidthMode.SizeToContent
        };
        var pageHeight = Math.Clamp(RootGrid.ActualHeight - 238, 128, 330);
        TabViewItem AddPage(string label, params UIElement[] controls)
        {
            var column = new StackPanel { Spacing = 10, Padding = new Thickness(2, 10, 12, 8) };
            foreach (var control in controls) column.Children.Add(control);
            var tab = new TabViewItem
            {
                Header = label, IsClosable = false, Content = new ScrollViewer
                {
                    Height = pageHeight, VerticalScrollBarVisibility = ScrollBarVisibility.Auto, Content = column
                }
            };
            tabs.TabItems.Add(tab);
            return tab;
        }

        var themes = new[] { ("跟随系统", ElementTheme.Default), ("浅色", ElementTheme.Light), ("深色", ElementTheme.Dark) };
        var icons = new[] { ("原始图标", "original"), ("浅色图标", "light"), ("深色图标", "dark") };
        var theme = SettingsChoice("外观", themes.Select(x => x.Item1), Array.FindIndex(themes, x => x.Item2 == RootGrid.RequestedTheme));
        var icon = SettingsChoice("应用图标", icons.Select(x => x.Item1), Array.FindIndex(icons, x => x.Item2 == appIcon));
        var restore = SettingsCheck("启动时恢复素材库标签页和浏览位置", restoreWorkspace);
        AddPage("常用", theme, icon, restore, SettingsText("关闭后，启动时打开上一次使用的素材库根目录。"),
            SettingsText($"素材中心 {catalog?["version"]} · PolyForm Noncommercial 1.0.0 · 仅限非商业用途"));

        var sortKeys = FolderSorts.Keys.ToArray();
        var view = SettingsChoice("素材视图", ["缩略图", "列表"], ListModeButton.IsChecked == true ? 1 : 0);
        var order = SettingsChoice("文件夹排序", FolderSorts.Values, Array.IndexOf(sortKeys, folderSort));
        var size = new Slider { Header = "缩略图大小", Minimum = 120, Maximum = 300, StepFrequency = 10, Value = ThumbnailSlider.Value };
        var fields = CardFields.ToDictionary(x => x.Item1, x => SettingsCheck(x.Item2, cardFields[x.Item1]));
        AddPage("浏览", [view, order, size, SettingsText("素材卡片显示"), .. fields.Values]);

        var thumbnails = SettingsCheck("在后台准备整库缩略图", backgroundThumbnails);
        var preview = SettingsCheck("预览高度随面板自动调整", preferredPreviewHeight == null);
        AddPage("媒体与缓存", thumbnails, SettingsText("关闭后台任务后，仍可读取已有缓存并按需加载屏幕上的缩略图。"),
            preview, SettingsText("也可以直接拖动预览下方的分隔线。"));

        var libraries = new StackPanel { Spacing = 10 };
        var roots = Roots.ToArray();
        foreach (var root in roots)
        {
            var path = root["path"]?.ToString() ?? "";
            libraries.Children.Add(SettingsText($"{RootName(path)} · {SharedRootStatus(root)}\n{path}"));
        }
        if (roots.Length == 0) libraries.Children.Add(SettingsText("当前没有连接素材库。"));
        var syncStatus = SettingsText("");
        var sync = new Button { Content = "同步共享标签", IsEnabled = roots.Any(root => root["shared_tags"]?.GetValue<long>() == 1) };
        sync.Click += async (_, _) =>
        {
            sync.IsEnabled = false;
            syncStatus.Text = "正在同步…";
            try
            {
                var result = await current.ActionAsync("sync-tags", new { force = true, tags_only = true });
                var status = result["errors"] is JsonArray { Count: > 0 } ? "部分目录同步失败" : "同步请求已完成";
                syncStatus.Text = $"{status} · 待同步标签 {result["pending_tags"]?.ToString() ?? "0"}";
                await ReloadAsync();
            }
            catch (Exception error) { syncStatus.Text = error.Message; }
            finally { sync.IsEnabled = true; }
        };
        AddPage("素材库", libraries, sync, syncStatus);

        var endpoint = new TextBox { Header = "接口地址", PlaceholderText = "https://…/v1", Text = organizerEndpoint };
        var model = new TextBox { Header = "视觉模型", Text = organizerModel };
        var limit = new NumberBox { Header = "每批最多调用次数", Minimum = 0, Maximum = 100, Value = organizerCallLimit, SmallChange = 1,
            ValidationMode = NumberBoxValidationMode.Disabled, SpinButtonPlacementMode = NumberBoxSpinButtonPlacementMode.Inline };
        var share = SettingsCheck("默认复用团队共享的 AI 建议", organizerShare);
        var modelConnections = new Button { Content = "管理模型连接" };
        modelConnections.Click += async (_, _) =>
        {
            if (service != null) await ModelConnectionsWindow.OpenAsync(service, RootGrid.RequestedTheme);
        };
        var aiPage = AddPage("AI 整理", modelConnections, endpoint, model, limit, share,
            SettingsText("上限设为 0 时只使用已有建议。运行时输入 API 密钥，确认后才会调用模型。"));
        AddPage("快捷键", SettingsText("Ctrl+F    搜索素材\nCtrl+Shift+F    查找文件夹\nAlt+← / →    后退 / 前进\nAlt+↑    返回上一级\n" +
            "Ctrl+Tab    切换素材库标签页\nCtrl+W    关闭当前标签页\nCtrl+Shift+L    切换缩略图和列表\nF2    重命名"));
        tabs.SelectedIndex = 0;

        var failure = new InfoBar { Severity = InfoBarSeverity.Error, IsClosable = false };
        var body = new StackPanel { Spacing = 6 };
        body.Children.Add(tabs);
        body.Children.Add(failure);
        var dialog = new ContentDialog
        {
            XamlRoot = RootGrid.XamlRoot, RequestedTheme = RootGrid.RequestedTheme, Title = "设置", Content = body,
            PrimaryButtonText = "保存设置", CloseButtonText = "取消"
        };
        dialog.PrimaryButtonClick += async (_, e) =>
        {
            var deferral = e.GetDeferral();
            e.Cancel = true;
            failure.IsOpen = false;
            var validatingAi = true;
            try
            {
                var rawLimit = limit.Value;
                if (!double.IsFinite(rawLimit) || rawLimit < 0 || rawLimit > 100 || Math.Truncate(rawLimit) != rawLimit)
                    throw new InvalidOperationException("调用上限须为 0 至 100 的整数");
                var ai = await current.CallAsync("ai-defaults", new
                {
                    endpoint = endpoint.Text, model = model.Text, limit = (int)rawLimit, share = share.IsChecked == true
                });
                validatingAi = false;
                var warm = thumbnails.IsChecked == true;
                if (backgroundThumbnails != warm)
                    await current.CallAsync("grid-cache-config", new { enabled = warm });
                backgroundThumbnails = warm;
                restoreWorkspace = restore.IsChecked == true;
                organizerEndpoint = ai["endpoint"]!.GetValue<string>();
                organizerModel = ai["model"]!.GetValue<string>();
                organizerCallLimit = ai["limit"]!.GetValue<int>();
                organizerShare = ai["share"]!.GetValue<bool>();
                RootGrid.RequestedTheme = themes[theme.SelectedIndex].Item2;
                ApplyAppIcon(icons[icon.SelectedIndex].Item2);
                preferredPreviewHeight = preview.IsChecked == true ? null
                    : preferredPreviewHeight ?? Math.Max(96, PreviewWell.ActualHeight);
                ApplyPreviewHeight();
                if ((view.SelectedIndex == 1) != (ListModeButton.IsChecked == true))
                {
                    ListModeButton.IsChecked = view.SelectedIndex == 1;
                    ToggleView(this, new RoutedEventArgs());
                }
                ThumbnailSlider.Value = size.Value;
                if (folderSort != sortKeys[order.SelectedIndex]) SetFolderSort(sortKeys[order.SelectedIndex]);
                foreach (var (key, check) in fields)
                    if (cardFields[key] != (check.IsChecked == true)) SetCardField(key, check.IsChecked == true);
                await PersistAsync(reportFailure: true);
                e.Cancel = false;
            }
            catch (Exception error)
            {
                if (validatingAi) tabs.SelectedItem = aiPage;
                failure.Message = error.Message;
                failure.IsOpen = true;
            }
            finally { deferral.Complete(); }
        };
        settingsDialog = dialog;
        try { await dialog.ShowAsync(); }
        finally { settingsDialog = null; }
    }

    private static ComboBox SettingsChoice(string label, IEnumerable<string> items, int selection) => new()
    {
        Header = label, ItemsSource = items.ToArray(), SelectedIndex = Math.Max(0, selection),
        HorizontalAlignment = HorizontalAlignment.Stretch
    };

    private static CheckBox SettingsCheck(string label, bool enabled) => new() { Content = label, IsChecked = enabled };
    private static TextBlock SettingsText(string value) => new() { Text = value, TextWrapping = TextWrapping.Wrap };
}

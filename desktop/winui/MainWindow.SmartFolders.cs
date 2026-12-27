using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private readonly List<SmartFolder> smartFolders = [];
    private ContentDialog? smartFolderDialog;
    private SmartFolder? ActiveSmartFolder => smartFolders.FirstOrDefault(folder => folder.Id == route.SmartFolderId);

    private BrowseRoute CurrentFilterRule()
    {
        var search = SearchBox.Text.Trim();
        var chosenSort = (SortBox.SelectedItem as ComboBoxItem)?.Tag?.ToString() ?? "modified";
        var editingSearch = route.Mode != "trash" && (route.Search.Length > 0 || route.SearchSort != null);
        var keepSearchSort = search.Length > 0 ||
            route.AssistantQuery is { } saved && JsonNode.Parse(saved)?["sort"]?.ToString() == "relevance";
        var searchSort = editingSearch && keepSearchSort ? chosenSort :
            !editingSearch && route.Mode != "trash" && search.Length > 0 ? "relevance" : null;
        return new BrowseRoute(route.Mode, route.Source, route.Folder, search,
            (KindBox.SelectedItem as ComboBoxItem)?.Tag?.ToString() ?? "all", editingSearch ? route.Sort : chosenSort,
            RecursiveButton.IsChecked == true)
        {
            Filters = route.Filters, AssistantQuery = route.AssistantQuery, SearchScope = route.SearchScope,
            SearchSort = searchSort
        };
    }

    private static bool HasSmartFilter(BrowseRoute rule) => rule.Mode is not ("trash" or "assistant") &&
        (!string.IsNullOrWhiteSpace(rule.Search) || rule.Kind != "all" || rule.Filters.IsActive ||
         rule.Mode is "tag" or "favorite" or "video" or "audio" or "image");

    private bool SmartScopeExists(BrowseRoute rule)
    {
        if (rule.Mode != "folder") return true;
        var root = Roots.FirstOrDefault(item => item["path"]?.ToString() == rule.Source);
        if (root == null) return false;
        if (rule.Folder.Length == 0) return true;
        var id = root["id"]!.ToString();
        return catalog?["directories"] is JsonArray directories &&
            directories.Any(item => item?["root"]?.ToString() == id && item?["folder"]?.ToString() == rule.Folder);
    }

    private void RestoreSmartFolders(JsonNode workspace)
    {
        if (workspace["smart_folders"] is not JsonArray entries) return;
        foreach (var entry in entries)
        {
            try
            {
                if (entry?.Deserialize<SmartFolder>() is { Id: var id, Name.Length: > 0, Rule: { } rule } folder &&
                    HasSmartFilter(rule) && !smartFolders.Any(item => item.Id == id)) smartFolders.Add(folder);
            }
            catch (JsonException) { /* 忽略损坏的单条保存记录。 */ }
        }
    }

    private void UpdateSaveSmartFolderButton() => SaveSmartFolderButton.Visibility =
        Roots.Any() && HasSmartFilter(CurrentFilterRule()) ? Visibility.Visible : Visibility.Collapsed;

    private void RefreshSmartFolders()
    {
        UpdateWatchNavigationFolders();
        if (SmartFolderList.ItemsSource is not SmartFolder[] current || !current.SequenceEqual(smartFolders))
            SmartFolderList.ItemsSource = smartFolders.ToArray();
        SmartFoldersPanel.Visibility = smartFolders.Count > 0 ? Visibility.Visible : Visibility.Collapsed;
        SmartFolderList.SelectedItem = ActiveSmartFolder;
        UpdateSaveSmartFolderButton();
    }

    private async void OnSaveSmartFolder(object sender, RoutedEventArgs args)
    {
        if (!initialized || stopped || smartFolderDialog != null) return;
        var rule = CurrentFilterRule();
        if (!HasSmartFilter(rule)) return;
        if (!SmartScopeExists(rule))
        {
            ShowNotice("恢复当前目录后可以保存筛选。", InfoBarSeverity.Warning);
            return;
        }
        searchDelay.Stop();
        var name = await AskSmartFolderNameAsync("保存为智能文件夹", "保存", "", null);
        if (name != null && !stopped) await AddSmartFolderAsync(name, rule);
    }

    private async Task<SmartFolder> AddSmartFolderAsync(string name, BrowseRoute rule)
    {
        var folder = new SmartFolder(Guid.NewGuid(), name, rule);
        smartFolders.Add(folder);
        await OpenSmartFolderAsync(folder);
        return folder;
    }

    private Task OpenSmartFolderAsync(SmartFolder folder)
    {
        var target = folder.Rule with { SmartFolderId = folder.Id };
        return stopped || route.SameView(target) ? Task.CompletedTask : NavigateAsync(target);
    }

    private async void OnSmartFolderClick(object sender, ItemClickEventArgs args)
    {
        if (args.ClickedItem is SmartFolder folder) await OpenSmartFolderAsync(folder);
    }

    private async Task<string?> AskSmartFolderNameAsync(string title, string action, string value, Guid? id)
    {
        var name = new TextBox { Header = "名称", Text = value, MaxLength = 60 };
        var dialog = new ContentDialog
        {
            XamlRoot = RootGrid.XamlRoot, Title = title, Content = name,
            PrimaryButtonText = action, CloseButtonText = "取消", DefaultButton = ContentDialogButton.Primary
        };
        void Validate()
        {
            var text = name.Text.Trim();
            dialog.IsPrimaryButtonEnabled = text.Length > 0 &&
                !smartFolders.Any(folder => folder.Id != id && folder.Name.Equals(text, StringComparison.OrdinalIgnoreCase));
        }
        name.TextChanged += (_, _) => Validate();
        dialog.Opened += (_, _) => { name.Focus(FocusState.Programmatic); name.SelectAll(); };
        Validate();
        smartFolderDialog = dialog;
        try { return await dialog.ShowAsync() == ContentDialogResult.Primary ? name.Text.Trim() : null; }
        finally { smartFolderDialog = null; }
    }

    private void OnSmartFolderContext(UIElement sender, ContextRequestedEventArgs args)
    {
        var folder = FindParent<ListViewItem>(args.OriginalSource, SmartFolderList)?.Content as SmartFolder;
        if (folder == null && !args.TryGetPosition(sender, out _)) folder = SmartFolderList.SelectedItem as SmartFolder;
        if (folder == null) return;
        var menu = new MenuFlyout();
        var open = new MenuFlyoutItem { Text = "打开智能文件夹", Icon = new SymbolIcon(Symbol.Filter) };
        open.Click += async (_, _) => await OpenSmartFolderAsync(folder);
        var rename = new MenuFlyoutItem { Text = "重命名…", Icon = new SymbolIcon(Symbol.Rename) };
        rename.Click += async (_, _) =>
        {
            if (smartFolderDialog != null) return;
            var value = await AskSmartFolderNameAsync("重命名智能文件夹", "重命名", folder.Name, folder.Id);
            var index = smartFolders.FindIndex(item => item.Id == folder.Id);
            if (value == null || index < 0 || stopped) return;
            smartFolders[index] = smartFolders[index] with { Name = value };
            RefreshNavigation();
            await PersistAsync();
        };
        menu.Items.Add(open);
        menu.Items.Add(rename);
        var currentRule = CurrentFilterRule();
        if (folder.Id == route.SmartFolderId && HasSmartFilter(currentRule) && !folder.Rule.SameQuery(currentRule))
        {
            var update = new MenuFlyoutItem { Text = "用当前筛选更新", Icon = new SymbolIcon(Symbol.Save) };
            update.Click += async (_, _) =>
            {
                var index = smartFolders.FindIndex(item => item.Id == folder.Id);
                if (index < 0 || route.SmartFolderId != folder.Id || stopped) return;
                smartFolders[index] = smartFolders[index] with { Rule = currentRule };
                await OpenSmartFolderAsync(smartFolders[index]);
                RefreshNavigation();
                await PersistAsync();
            };
            menu.Items.Add(update);
        }
        var remove = new MenuFlyoutItem { Text = "移除智能文件夹", Icon = new SymbolIcon(Symbol.Remove) };
        remove.Click += async (_, _) =>
        {
            if (smartFolders.RemoveAll(item => item.Id == folder.Id) == 0 || stopped) return;
            if (route.SmartFolderId == folder.Id)
                await NavigateAsync(SmartScopeExists(route) ? CaptureRoute() with { SmartFolderId = null } : new());
            else RefreshSmartFolders();
            await PersistAsync();
        };
        menu.Items.Add(new MenuFlyoutSeparator());
        menu.Items.Add(remove);
        ShowContextMenu(menu, sender, args);
    }
}

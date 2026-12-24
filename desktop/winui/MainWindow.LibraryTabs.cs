using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private readonly List<BrowseRoute> libraryTabRoutes = [];
    private BrowseRoute aggregateTabRoute = new();
    private bool updatingLibraryTabs;
    private bool libraryTabWorkspaceRestored;

    private void RestoreLibraryTabs(JsonNode workspace)
    {
        if (workspace["library_tabs"] is not JsonArray saved) return;
        libraryTabWorkspaceRestored = true;
        foreach (var entry in saved)
        {
            try
            {
                if (entry?.Deserialize<BrowseRoute>() is { Source.Length: > 0 } candidate &&
                    !libraryTabRoutes.Any(tab => tab.Source == candidate.Source))
                    libraryTabRoutes.Add(candidate);
            }
            catch (JsonException) { }
        }
    }

    private void StoreLibraryTab(BrowseRoute state)
    {
        if (state.Mode == "assistant") return;
        if (string.IsNullOrEmpty(state.Source))
        {
            aggregateTabRoute = state;
            return;
        }
        if (!Roots.Any(root => root["path"]?.ToString() == state.Source)) return;
        var slot = libraryTabRoutes.FindIndex(tab => tab.Source == state.Source);
        if (slot < 0) libraryTabRoutes.Add(state);
        else libraryTabRoutes[slot] = state;
    }

    private BrowseRoute TabRoute(string source)
    {
        var saved = source.Length == 0 ? aggregateTabRoute :
            libraryTabRoutes.FirstOrDefault(tab => tab.Source == source) ?? new("folder", source, Recursive: true);
        return saved.SmartFolderId is { } id && !smartFolders.Any(folder => folder.Id == id)
            ? saved with { SmartFolderId = null } : saved;
    }

    private void RefreshLibraryTabs()
    {
        var roots = Roots.ToDictionary(item => item["path"]!.ToString(), StringComparer.Ordinal);
        libraryTabRoutes.RemoveAll(tab => !roots.ContainsKey(tab.Source));
        var selectedSource = roots.ContainsKey(route.Source) ? route.Source : "";
        var sources = libraryTabRoutes.Select(tab => tab.Source).ToList();
        if (roots.Count > 1 || selectedSource.Length == 0) sources.Insert(0, "");
        var current = LibraryTabs.TabItems.OfType<TabViewItem>().ToDictionary(tab => (string)tab.Tag, StringComparer.Ordinal);
        updatingLibraryTabs = true;
        try
        {
            LibraryTabStrip.Visibility = roots.Count == 0 ? Visibility.Collapsed : Visibility.Visible;
            if (!current.Keys.SequenceEqual(sources))
            {
                LibraryTabs.TabItems.Clear();
                foreach (var source in sources)
                {
                    if (!current.TryGetValue(source, out var item))
                    {
                        item = new TabViewItem
                        {
                            Tag = source, IsClosable = source.Length > 0,
                            Header = new TextBlock { MaxWidth = 150, TextTrimming = TextTrimming.CharacterEllipsis }
                        };
                        if (source.Length > 0) ToolTipService.SetToolTip(item, source);
                    }
                    LibraryTabs.TabItems.Add(item);
                }
            }
            foreach (var item in LibraryTabs.TabItems.OfType<TabViewItem>())
            {
                var source = (string)item.Tag;
                var offline = source.Length > 0 && roots[source]["available"]?.GetValue<bool>() == false;
                ((TextBlock)item.Header).Text = source.Length == 0 ? "全部库" : RootName(source) + (offline ? " · 离线" : "");
                if (source == selectedSource) LibraryTabs.SelectedItem = item;
            }
        }
        finally { updatingLibraryTabs = false; }
    }

    private Task SelectLibraryTabAsync(string source)
    {
        if (!initialized || stopped || (route.Source == source && route.Mode != "assistant") ||
            source.Length > 0 && !Roots.Any(root => root["path"]?.ToString() == source)) return Task.CompletedTask;
        return NavigateAsync(TabRoute(source));
    }

    private async void OnLibraryTabChanged(object sender, SelectionChangedEventArgs args)
    {
        if (!updatingLibraryTabs && !loading && LibraryTabs.SelectedItem is TabViewItem { Tag: string source })
            await SelectLibraryTabAsync(source);
    }

    private async void OnLibraryTabClosed(TabView sender, TabViewTabCloseRequestedEventArgs args)
    {
        if (args.Tab.Tag is string source) await CloseLibraryTabAsync(source);
    }

    private async Task CloseLibraryTabAsync(string source)
    {
        var index = libraryTabRoutes.FindIndex(tab => tab.Source == source);
        if (index < 0 || stopped) return;
        libraryTabRoutes.RemoveAt(index);
        if (route.Source == source)
        {
            var next = libraryTabRoutes.Count > 0 ? libraryTabRoutes[Math.Min(index, libraryTabRoutes.Count - 1)].Source : "";
            await NavigateAsync(TabRoute(next), rememberTab: false);
        }
        else
        {
            RefreshLibraryTabs();
            await PersistAsync();
        }
    }

    private void OpenLibraryTabsMenu(object sender, object args)
    {
        if (sender is not MenuFlyout menu) return;
        menu.Items.Clear();
        foreach (var root in SortFolders(Roots))
        {
            var path = root["path"]!.ToString();
            if (libraryTabRoutes.Any(tab => tab.Source == path)) continue;
            var offline = root["available"]?.GetValue<bool>() == false;
            var item = new MenuFlyoutItem { Text = RootName(path) + (offline ? " · 离线" : "") };
            ToolTipService.SetToolTip(item, path);
            item.Click += async (_, _) => await SelectLibraryTabAsync(path);
            menu.Items.Add(item);
        }
        if (menu.Items.Count > 0) menu.Items.Add(new MenuFlyoutSeparator());
        var pick = new MenuFlyoutItem { Text = "连接文件夹…", IsEnabled = !scanning };
        var address = new MenuFlyoutItem { Text = "通过路径连接…", IsEnabled = !scanning };
        pick.Click += async (_, _) => await PickFolderAsync();
        address.Click += EnterFolderPath;
        menu.Items.Add(pick);
        menu.Items.Add(address);
    }

    private Task CycleLibraryTabAsync(int delta)
    {
        var count = LibraryTabs.TabItems.Count;
        if (count < 2) return Task.CompletedTask;
        var next = (Math.Max(0, LibraryTabs.SelectedIndex) + delta + count) % count;
        return LibraryTabs.TabItems[next] is TabViewItem { Tag: string source }
            ? SelectLibraryTabAsync(source) : Task.CompletedTask;
    }

    private void RemapLibraryTabs(Func<BrowseRoute, BrowseRoute> map)
    {
        for (var index = 0; index < libraryTabRoutes.Count; index++) libraryTabRoutes[index] = map(libraryTabRoutes[index]);
        aggregateTabRoute = map(aggregateTabRoute);
    }
}

using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Windows.System;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private TextBox? searchInput;
    private bool searchComposing;
    private Task? searchNavigation;
    private bool movingToSearchResults;

    private static TextBox? FindSearchInput(DependencyObject element)
    {
        if (element is TextBox box) return box;
        for (var i = 0; i < VisualTreeHelper.GetChildrenCount(element); i++)
            if (FindSearchInput(VisualTreeHelper.GetChild(element, i)) is { } child) return child;
        return null;
    }

    private void OnSearchLoaded(object sender, RoutedEventArgs args)
    {
        if (FindSearchInput(SearchBox) is not { } input || input == searchInput) return;
        searchInput = input;
        input.TextCompositionStarted += (_, _) => { searchComposing = true; searchDelay.Stop(); };
        input.TextCompositionEnded += (_, _) =>
        {
            searchComposing = false;
            if (initialized && !stopped) { searchDelay.Stop(); searchDelay.Start(); }
        };
    }

    private async void OnSearchPreviewKeyDown(object sender, KeyRoutedEventArgs key)
    {
        if (searchComposing) return;
        if (key.Key == VirtualKey.Escape && SearchBox.Text.Length > 0)
        {
            key.Handled = true;
            await ClearSearchAsync();
        }
        else if (key.Key == VirtualKey.Down && !IsDown(VirtualKey.Control) && !IsDown(VirtualKey.Shift) && !IsDown(VirtualKey.Menu))
        {
            key.Handled = true;
            // 让 TextBox 先提交可能还在队列中的文本变更。
            DispatcherQueue.TryEnqueue(Microsoft.UI.Dispatching.DispatcherQueuePriority.Low, async () =>
                await FocusFirstSearchResultAsync());
        }
    }

    private void FocusSearch()
    {
        if (SearchBox.Focus(FocusState.Keyboard)) searchInput?.SelectAll();
    }

    private async Task FocusFirstSearchResultAsync()
    {
        bool SearchHasFocus() => FindParent<AutoSuggestBox>(FocusManager.GetFocusedElement(RootGrid.XamlRoot), RootGrid) == SearchBox;
        var query = SearchBox.Text.Trim();
        if (stopped || searchComposing || movingToSearchResults || query.Length == 0 || !SearchHasFocus()) return;
        movingToSearchResults = true;
        try
        {
            var opening = ChangeSearchAsync();
            var target = route;
            bool StillSearching() => !stopped && !loading && !searchComposing && ReferenceEquals(route, target) &&
                SearchBox.Text.Trim() == query && SearchHasFocus();
            await opening;
            if (!StillSearching() || collection is not { Count: > 0 } data) return;

            // 先落到匹配项，之后复用素材区原有的预览和打开快捷键。
            var first = await SelectPositionsAsync([0], 0, additive: false);
            if (first == null || !StillSearching() || collection != data) return;
            var view = ActiveView;
            view.ScrollIntoView(first);
            view.UpdateLayout();
            if (view.ContainerFromItem(first) is Control container) container.Focus(FocusState.Keyboard);
            else view.Focus(FocusState.Keyboard);
        }
        finally { movingToSearchResults = false; }
    }

    private void OnSearchTextChanged(AutoSuggestBox sender, AutoSuggestBoxTextChangedEventArgs args)
    {
        if (updating || !initialized || args.Reason != AutoSuggestionBoxTextChangeReason.UserInput) return;
        UpdateSaveSmartFolderButton();
        searchDelay.Stop();
        if (!searchComposing) searchDelay.Start();
    }

    private async void OnSearchSubmitted(AutoSuggestBox sender, AutoSuggestBoxQuerySubmittedEventArgs args)
    {
        if (!searchComposing) await ChangeSearchAsync();
    }

    private string SearchScopeLabel(string scope) => scope switch
    {
        "subfolders" => "含子文件夹",
        "library" => "当前素材库",
        "all" => "全部素材库",
        _ => route.Mode switch
        {
            "folder" => route.Recursive ? "含子文件夹" : "当前文件夹",
            "assistant" => "AI 搜索结果",
            "all" => "全部素材库",
            _ => "当前视图"
        }
    };

    private void OnSearchScopeOpening(object sender, object args)
    {
        if (sender is not MenuFlyout menu) return;
        menu.Items.Clear();
        var choices = new List<string> { "view" };
        if (route.Mode == "folder" && (!route.Recursive || route.SearchScope == "subfolders")) choices.Add("subfolders");
        if (CurrentRoot != null) choices.Add("library");
        choices.Add("all");
        foreach (var choice in choices)
        {
            var item = new RadioMenuFlyoutItem { Text = SearchScopeLabel(choice), GroupName = "SearchScope",
                Tag = choice, IsChecked = choice == route.SearchScope };
            item.Click += async (_, _) => await ChangeSearchAsync(choice);
            menu.Items.Add(item);
        }
    }

    private async Task ChangeSearchAsync(string? scope = null)
    {
        if (!initialized || updating || stopped) return;
        searchDelay.Stop();
        var target = CurrentFilterRule() with { SmartFolderId = route.SmartFolderId, SearchScope = scope ?? route.SearchScope };
        if (route.SameQuery(target))
        {
            if (searchNavigation is { } pending) await pending;
            return;
        }
        if (scope != null && route.Search.Length == 0 && target.Search.Length == 0 && !loading)
        {
            route = route with { SearchScope = scope };
            history.Remember(CaptureRoute());
            StoreLibraryTab(route);
            RefreshSearchControls(collection?.Count ?? 0);
            await PersistAsync();
            return;
        }
        // 同一搜索中输入的新词替换上一条，返回键可直接回到开始查找前的位置。
        var replaceSearch = route.Search.Length > 0 && target.Search.Length > 0 && target.SearchScope == route.SearchScope;
        var summary = !scanning && !scanTracksPaths && target.Mode != "trash" ? catalog : null;
        var navigation = NavigateAsync(target, fetchedSummary: summary, replaceHistory: replaceSearch);
        searchNavigation = navigation;
        try { await navigation; }
        finally { if (ReferenceEquals(searchNavigation, navigation)) searchNavigation = null; }
    }

    private async Task ClearSearchAsync()
    {
        SearchBox.Text = "";
        await ChangeSearchAsync();
        SearchBox.Focus(FocusState.Keyboard);
    }

    private async void OnClearSearch(object sender, RoutedEventArgs args) => await ClearSearchAsync();
    private async void OnExpandSearch(object sender, RoutedEventArgs args) => await ChangeSearchAsync("all");

    private void RefreshSearchControls(int count)
    {
        var hasSearch = route.Search.Length > 0;
        var canBroaden = route.Mode is not ("trash" or "assistant") && CurrentRoot != null;
        var label = SearchScopeLabel(route.SearchScope);
        SearchScopeButton.Content = label;
        AutomationProperties.SetName(SearchScopeButton, $"搜索范围 · {label}");
        SearchScopeButton.Visibility = canBroaden ? Visibility.Visible : Visibility.Collapsed;
        EmptySearchActions.Visibility = hasSearch ? Visibility.Visible : Visibility.Collapsed;
        ExpandSearchButton.Visibility = canBroaden && route.SearchScope != "all" ? Visibility.Visible : Visibility.Collapsed;
        SearchAssistantButton.Visibility = hasSearch && count > 0 && route.Mode != "trash" ? Visibility.Visible : Visibility.Collapsed;
    }
}

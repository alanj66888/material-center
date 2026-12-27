using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private AssistantWindow? assistantWindow;

    private async void OnAIAssistant(object sender, RoutedEventArgs args) => await OpenAssistantAsync();

    private async void OnSearchAssistant(object sender, RoutedEventArgs args) => await ReferenceCurrentSearchAsync();

    private async Task ReferenceCurrentSearchAsync()
    {
        if (!searchComposing && route.Search != SearchBox.Text.Trim()) await ChangeSearchAsync();
        if (loading || route.Search.Length == 0 || collection is not { Count: > 0 } || route.Mode == "trash") return;
        // 保存查询条件，主窗口后续浏览其他目录时不会改变已经交给助手的范围。
        var context = CaptureAssistantContext("view", includeSelection: false);
        var description = $"「{route.Search}」 · {SearchScopeLabel(route.SearchScope)}";
        await OpenAssistantAsync((context, description));
    }

    private object CaptureAssistantContext(string scope, bool includeSelection = true)
    {
        var query = catalog == null ? new Dictionary<string, string> { ["recursive"] = "1" } : Query(catalog);
        // 主视图可以跨库搜索。助手的“当前素材库”仍以左侧打开的素材库为准。
        if (scope == "library" && CurrentRoot?["id"] is { } root) query["root"] = root.ToString();
        return new
        {
            query,
            selection = includeSelection ? chosen.Values.Where(row => !row.IsTrash).Select(row => new { id = row.Id, path = row.Path }).ToArray() : [],
            scope_mode = scope,
            recognition = new { endpoint = organizerEndpoint, model = organizerModel, share = organizerShare }
        };
    }

    private async Task OpenAssistantAsync((object Context, string Description)? search = null)
    {
        if (!initialized || stopped || service == null) return;
        if (assistantWindow != null)
        {
            assistantWindow.Activate();
            if (search is { } result) assistantWindow.ReferenceSearch(result.Context, result.Description);
            return;
        }
        var window = new AssistantWindow(service, RootGrid.RequestedTheme, organizerEndpoint, organizerModel,
            scope => CaptureAssistantContext(scope),
            scope => scope switch
            {
                "selection" => chosen.Values.Count(row => !row.IsTrash) is var count && count > 0
                    ? ($"{count:N0} 项素材", true) : ("先在素材库中选中素材", false),
                "library" => CurrentRoot?["path"]?.ToString() is { } source
                    ? (RootName(source), true) : ("先打开一个素材库", false),
                "all" => ($"{Roots.Count(root => root["available"]?.GetValue<bool>() == true):N0} 个已连接素材库", true),
                _ => (ScopeTitle.Text, route.Mode != "trash")
            },
            async asset =>
            {
                var row = new MediaAsset(-1);
                var start = asset["start_ms"]?.GetValue<long>();
                if (start.HasValue)
                    await service.CallAsync("assistant-clip-asset", new
                    {
                        id = asset["id"]!.GetValue<long>(), path = asset["path"]!.ToString(),
                        preview_identity = asset["preview_identity"]?.ToString()
                    });
                row.Fill((JsonObject)asset.DeepClone());
                Activate();
                await LocateSourceFolderAsync(row);
                if (start is { } startMs && selected is { } current && current.Id == row.Id && current.Path == row.Path)
                    await OpenQuickPreviewAsync(TimeSpan.FromMilliseconds(startMs));
            },
            BrowseAssistantResultsAsync,
            async job => { Activate(); await OpenOrganizerQueueAsync(job); },
            () => CheckCatalogAsync());
        assistantWindow = window;
        window.Closed += (_, _) => { if (ReferenceEquals(assistantWindow, window)) assistantWindow = null; };
        window.Activate();
        if (search is { } resultToReference) window.ReferenceSearch(resultToReference.Context, resultToReference.Description);
        await window.LoadAsync();
    }

    private async Task BrowseAssistantResultsAsync(long turn, string scope)
    {
        if (service == null || stopped) return;
        var reply = await service.CallAsync("assistant-result-query", new { turn, scope });
        if (stopped) return;
        var query = reply["query"]!.AsObject();
        var source = Roots.FirstOrDefault(root => root["id"]?.ToString() == query["root"]?.ToString())?["path"]?.ToString() ?? "";
        var sort = query["sort"]?.ToString() ?? "modified";
        await NavigateAsync(new BrowseRoute("assistant", source, Sort: sort == "relevance" ? route.Sort : sort,
            Recursive: query["recursive"]?.ToString() == "1")
        { AssistantQuery = query.ToJsonString(), SearchSort = sort == "relevance" ? sort : null });
        if (!stopped) Activate();
    }
}

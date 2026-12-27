using System.Diagnostics;
using System.Runtime.InteropServices.WindowsRuntime;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Media.Imaging;
using Windows.Graphics.Imaging;
using Windows.Storage.Streams;

namespace MaterialCenter.WinUI;

public sealed class FolderEntry(string name, string countText, string source, string folder) : Observable
{
    public string Name { get; } = name;
    public string CountText { get; } = countText;
    public string Source { get; } = source;
    public string Folder { get; } = folder;
    public string FullPath => Path.Combine(Source, Folder.Replace('/', Path.DirectorySeparatorChar));
    public Visibility SelectionVisibility { get; private set; } = Visibility.Collapsed;
    public void SetSelected(bool selected)
    {
        SelectionVisibility = selected ? Visibility.Visible : Visibility.Collapsed;
        Notify(nameof(SelectionVisibility));
    }
    private BitmapImage? cover;
    public BitmapImage? Cover { get => cover; set { cover = value; Notify(); } }
}
public sealed record FolderTreeLabel(string Name, string Count, string Status)
{
    public Visibility StatusVisibility => Status.Length == 0 ? Visibility.Collapsed : Visibility.Visible;
    public string Description => Status.Length == 0 ? Name : $"{Name} · {Status}";
}
public sealed record SidebarTag(string Name, string Count);

public sealed partial class MainWindow
{
    private LibraryService? service;
    private JsonNode? catalog;
    private CatalogCollection? collection;
    private BrowseRoute route = new();
    private readonly BrowseHistory history = new();
    private readonly Dictionary<TreeViewNode, BrowseRoute> folders = [];
    private readonly Dictionary<(string Source, string Folder), TreeViewNode> folderNodes = [];
    private ILookup<(string Source, string Parent), JsonObject>? folderTreeChildren;
    private string? unfilteredFolderTreeRevision;
    private SidebarTag[] sidebarTags = [];
    private readonly HashSet<string> expanded = [];
    private readonly Dictionary<string, MediaAsset> chosen = [];
    private const int RecentPosterCapacity = 192;
    private const int DenseViewportPosterReserve = 48;
    private const long RecentPosterByteBudget = 32 * 1024 * 1024;
    private readonly GalleryPosterCache bitmaps = new();
    private readonly HashSet<string> posterJobs = new(StringComparer.Ordinal);
    private readonly SemaphoreSlim posterSlots = new(2);
    private readonly SemaphoreSlim inspectorPosterSlot = new(1);
    private (string Key, bool Offline, BitmapImage Image)? inspectorPoster;
    private int scheduledPosterWidth;
    private readonly Dictionary<string, DateTime> posterMisses = [];
    private readonly Dictionary<string, DateTime> cachedPosterMisses = [];
    private bool refillPostersQueued;
    private sealed record PosterCacheRead(CatalogCollection Source, int First, int Last, HashSet<string> Keys);
    private readonly List<PosterCacheRead> posterCacheReads = [];
    private int? smokePosterDecodeLimit;
    private const int CachedPosterReadLimit = 128;
    private const int BufferedPosterLimit = 1024 * 1024;
    private static readonly string[] PosterCacheDirectories = ["grid-preview-cache", "preview-cache"];
    private HashSet<string> decodingCachedPosters = new(StringComparer.Ordinal);
    private readonly Queue<CachedPosterWork> cachedPosterQueue = new();
    private int cachedPosterLimit, cachedPosterDecodesInFlight;
    private const int CachedPosterCancellationGraceMs = 32;
    private bool cachedPosterReserveEnabled;
    private int CachedPosterDecodeBudget => cachedPosterLimit +
        (cachedPosterReserveEnabled ? Math.Min(4, cachedPosterLimit) : 0);
    private sealed record CachedPosterWork(CatalogCollection Source, MediaAsset Row, string Key, int Width,
        string? DiskKey, string? Path, (int First, int Last)? PrefetchViewport = null, bool FirstPaint = false);
    private bool checkingPosterCache => posterCacheReads.Count != 0;
    private CatalogCollection? prefetchCollection;
    private bool prefetchingPoster;
    private long[] thumbnailInterest = [];
    private int prefetchOrigin, prefetchDirection = 1;
    private readonly CancellationTokenSource closing = new();
    private int catalogCycle;
    private bool updating, initialized, stopped, loading;
    private int topIndex;
    private string treeSignature = "";
    private string lastLibrary = "";
    private readonly HashSet<FolderEntry> checkedFolderCovers = [];
    private bool folderCoversQueued, overviewCoverChecked;
    private (long? Root, string Folder) gridCacheFocus = (null, "");
    private BitmapImage? currentFolderCover;
    private FolderEntry? selectedFolder;
    private string folderSort = "name-asc";
    private static readonly Dictionary<string, string> FolderSorts = new()
    {
        ["name-asc"] = "名称：从 A 到 Z", ["name-desc"] = "名称：从 Z 到 A",
        ["count-desc"] = "素材数量：从多到少", ["count-asc"] = "素材数量：从少到多"
    };
    private ListViewBase ActiveView => ListModeButton.IsChecked == true ? DetailsList : Gallery;
    private JsonObject? CurrentRoot => catalog?["roots"]?.AsArray().OfType<JsonObject>().FirstOrDefault(root => root["path"]!.ToString() == route.Source);
    private IEnumerable<JsonObject> Roots => catalog?["roots"]?.AsArray().OfType<JsonObject>() ?? [];
    private bool AssetIsOffline(MediaAsset row) => !row.IsTrash && Roots.Any(root => root["id"]?.GetValue<long>() == row.Root && root["available"]?.GetValue<bool>() == false);
    private string RootName(string path) => System.IO.Path.GetFileName(path.TrimEnd('\\', '/')) is { Length: > 0 } name ? name : path;
    private int VisibleIndex => ActiveView.ItemsPanelRoot switch
    {
        ItemsWrapGrid grid when grid.FirstVisibleIndex >= 0 => grid.FirstVisibleIndex,
        ItemsStackPanel list when list.FirstVisibleIndex >= 0 => list.FirstVisibleIndex,
        _ => topIndex
    };
    private BrowseRoute CaptureRoute()
    {
        var folderOffset = CaptureFolderOffset(ActiveView);
        var top = folderOffset.HasValue ? 0 : VisibleIndex;
        var anchor = folderOffset == null && collection?.LoadedAt(top) is { IsTrash: false, Id: > 0 } row
            ? new BrowseAnchor(row.Id, row.Path) : null;
        return route with
        {
            Top = top, TopAnchor = anchor, SelectedPaths = chosen.Keys.Take(5000).ToArray(),
            ActivePath = selected?.Path ?? "", SelectedFolderPath = selectedFolder?.FullPath ?? "", FolderOffset = folderOffset
        };
    }

    private static string BrowseRevision(JsonNode? summary, AssetFilters? filters = null, string? assistantQuery = null)
    {
        var colors = !string.IsNullOrEmpty(filters?.Colors);
        var dimensions = !string.IsNullOrEmpty(filters?.Shape) ||
            filters?.MinWidth != null || filters?.MaxWidth != null || filters?.MinHeight != null || filters?.MaxHeight != null;
        if (assistantQuery != null)
        {
            var saved = JsonSerializer.Deserialize<Dictionary<string, string>>(assistantQuery)!;
            List<Dictionary<string, string>> layers = saved.TryGetValue("refine", out var raw)
                ? JsonSerializer.Deserialize<List<Dictionary<string, string>>>(raw)! : [];
            layers.Add(saved);
            colors |= layers.Any(layer => !string.IsNullOrEmpty(layer.GetValueOrDefault("colors")));
            dimensions |= layers.Any(layer => new[] { "shape", "min_width", "max_width", "min_height", "max_height" }
                .Any(key => !string.IsNullOrEmpty(layer.GetValueOrDefault(key))));
        }
        var scope = colors && dimensions ? "visual" : colors ? "colors" : dimensions ? "dimensions" : "items";
        return summary?["browse_revisions"]?[scope]?.ToString() ?? summary?["revision"]?.ToString() ?? "";
    }

    private Dictionary<string, string> Query(JsonNode summary)
    {
        var root = CurrentRoot;
        var result = new Dictionary<string, string>
        {
            ["root"] = root?["id"]?.ToString() ?? "", ["folder"] = route.Mode == "folder" ? route.Folder : "",
            ["recursive"] = route.Recursive || route.Mode is not ("all" or "folder") ? "1" : "0",
            ["view"] = route.Mode is "favorite" or "video" or "image" or "audio" ? route.Mode : "all",
            ["tag"] = route.Mode == "tag" ? route.Folder : "",
            ["search"] = route.Search, ["kind"] = route.Kind, ["sort"] = route.ListingSort,
            ["revision"] = BrowseRevision(summary, route.Filters), ["snapshot"] = "browse",
            ["limit"] = CatalogCollection.Chunk.ToString()
        };
        if (route.Search.Length > 0 && route.SearchScope is ("subfolders" or "library" or "all"))
        {
            result["recursive"] = "1";
            if (route.SearchScope is "library" or "all") result["folder"] = "";
            if (route.SearchScope == "all") result["root"] = "";
        }
        if (result["root"].Length == 0)
            result["available_roots"] = string.Join(",", Roots.Where(item => item["available"]?.GetValue<bool>() == true).Select(item => item["id"]!.ToString()));
        AddAdvancedQuery(result, route.Filters);
        if (route.AssistantQuery?.Length > 0)
        {
            var original = JsonSerializer.Deserialize<Dictionary<string, string>>(route.AssistantQuery)!;
            var extra = result.Where(item => item.Key is not ("root" or "folder" or "recursive" or "view" or "tag" or
                "available_roots" or "revision" or "snapshot" or "limit" or "sort") && item.Value.Length > 0 &&
                !(item.Key == "kind" && item.Value == "all")).ToDictionary();
            if (string.IsNullOrEmpty(original.GetValueOrDefault("root")))
            {
                var available = result["available_roots"].Split(',', StringSplitOptions.RemoveEmptyEntries);
                if (original.TryGetValue("available_roots", out var allowed))
                    available = available.Intersect(allowed.Split(',')).ToArray();
                original["available_roots"] = string.Join(',', available);
            }
            if (extra.Count > 0)
            {
                var refinements = original.TryGetValue("refine", out var refinementsJson)
                    ? JsonSerializer.Deserialize<List<Dictionary<string, string>>>(refinementsJson)! : [];
                refinements.Add(extra);
                original["refine"] = JsonSerializer.Serialize(refinements);
            }
            original["sort"] = route.ListingSort;
            original["snapshot"] = "browse";
            original["revision"] = BrowseRevision(summary, route.Filters, route.AssistantQuery);
            original["limit"] = result["limit"];
            return original;
        }
        return result;
    }

    private JsonNode? FolderNavigationSnapshot(BrowseRoute target)
    {
        if (loading || scanning || scanInFlight || scanTracksPaths || target.Source != route.Source ||
            target.SmartFolderId != null || CurrentRoot?["available"]?.GetValue<bool>() != true) return null;
        var known = target.Folder.Length == 0 || folderTreeChildren?[(target.Source, ParentFolder(target.Folder))]
            .Any(item => item["folder"]?.ToString() == target.Folder) == true ||
            DirectFolders.ItemsSource is FolderEntry[] entries && entries.Any(entry =>
                entry.Source == target.Source && entry.Folder == target.Folder);
        return known ? catalog : null;
    }

    private async Task NavigateAsync(BrowseRoute target, bool travel = false, JsonNode? fetchedSummary = null,
        bool rememberTab = true, bool replaceHistory = false)
    {
        if (!initialized || stopped) return;
        if (target.SmartFolderId is { } id && !smartFolders.Any(folder => folder.Id == id)) target = new();
        var openingFolder = target.Mode == "folder" &&
            (route.Mode != "folder" || route.Source != target.Source || route.Folder != target.Folder);
        if (openingFolder && fetchedSummary == null && !SmokeDisableFolderSnapshot)
        {
            // 素材页会核对索引版本。版本变化时重新读取目录树，再打开目标文件夹。
            fetchedSummary = FolderNavigationSnapshot(target);
            if (MeasureFolderFirstScreen && fetchedSummary != null)
                smokeTimings["folder_snapshot_reuses"] = smokeTimings.GetValueOrDefault("folder_snapshot_reuses") + 1;
        }
        if (rememberTab && collection != null && route.Source != target.Source)
        {
            var state = loading ? route : CaptureRoute();
            var pendingSearch = SearchBox.Text.Trim();
            if (searchDelay.IsEnabled && state.Search != pendingSearch)
                state = route with { Search = pendingSearch, Top = 0, TopAnchor = null, FolderOffset = null,
                    SelectedPaths = [], ActivePath = "", SelectedFolderPath = "" };
            StoreLibraryTab(state);
        }
        searchDelay.Stop();
        if (!travel && !loading && !replaceHistory) history.Remember(CaptureRoute());
        _ = SetThumbnailInterestAsync(null);
        route = target;
        if (!travel)
        {
            if (replaceHistory) history.Remember(target);
            else history.Visit(target);
        }
        if (catalog != null)
        {
            StoreLibraryTab(target);
            RefreshLibraryTabs();
        }
        updating = true;
        SearchBox.Text = target.Search;
        SearchBox.PlaceholderText = target.Mode == "assistant" ? "在 AI 搜索结果中查找" : "搜索名称、路径或标签";
        KindBox.SelectedItem = KindBox.Items.OfType<ComboBoxItem>().FirstOrDefault(item => item.Tag?.ToString() == target.Kind) ?? KindBox.Items[0];
        RelevanceSortItem.Visibility = target.Mode != "trash" && (target.Search.Length > 0 || target.SearchSort != null)
            ? Visibility.Visible : Visibility.Collapsed;
        SortBox.SelectedItem = SortBox.Items.OfType<ComboBoxItem>().FirstOrDefault(item => item.Tag?.ToString() == target.ListingSort) ?? SortBox.Items[0];
        RecursiveButton.IsChecked = target.Recursive;
        updating = false;
        await ReloadAsync(target, fetchedSummary, openingFolder: openingFolder);
    }

    private async Task LocateSourceFolderAsync(MediaAsset row)
    {
        if (service == null || loading || stopped) return;
        var origin = route;
        try
        {
            for (var attempt = 0; attempt < 2; attempt++)
            {
                var location = await service.CallAsync("asset-location", new { id = row.Id, path = row.Path, sort = origin.Sort });
                if (stopped || loading || !ReferenceEquals(route, origin)) return;
                if (location["source"] is not { } source) break;

                var position = location["position"]!.GetValue<int>();
                var target = new BrowseRoute("folder", source.GetValue<string>(), location["folder"]!.GetValue<string>(), Sort: origin.Sort)
                {
                    Top = position, TopAnchor = new(row.Id, row.Path), SelectedPaths = [row.Path], ActivePath = row.Path
                };
                var summary = catalog?["revision"]?.GetValue<string>() == location["revision"]!.GetValue<string>()
                    ? catalog : null;
                await NavigateAsync(target, fetchedSummary: summary);
                if (stopped || !ReferenceEquals(route, target)) return;
                if (selected is { Index: >= 0 } active && active.Path == row.Path)
                {
                    if (active.Index != position) RestoreBrowserPosition(ActiveView, active.Index, null);
                    return;
                }
                origin = target;
            }
            if (!stopped) ShowNotice("无法在当前索引中定位此素材，请刷新后再试。", InfoBarSeverity.Warning);
        }
        catch (Exception error)
        {
            if (!stopped) ShowNotice(error.Message, InfoBarSeverity.Error);
        }
    }

    private async Task<(JsonNode Page, int Top)> ReadBrowsePageAsync(Dictionary<string, string> query, BrowseRoute state)
    {
        static int PageStart(int index) => index / CatalogCollection.Chunk * CatalogCollection.Chunk;

        var current = service!;
        var top = Math.Max(0, state.Top);
        var offset = PageStart(top);
        query["offset"] = offset.ToString();
        var page = await CatalogCollection.ReadPageWithPosterKeysAsync(current, query);
        var total = page["total"]!.GetValue<int>();
        if (total > 0 && state.FolderOffset == null && state.TopAnchor is { Id: > 0, Path.Length: > 0 } anchor)
        {
            // 先核对这一页，排序变化把素材挪到其他页时才查询索引中的新位置。
            var rows = page["files"]!.AsArray();
            var position = 0;
            while (position < rows.Count && !(rows[position]?["id"]?.GetValue<long>() == anchor.Id &&
                rows[position]?["path"]?.ToString() == anchor.Path))
                position++;
            if (position < rows.Count) top = offset + position;
            else
            {
                var location = await current.CallAsync("asset-location", new { id = anchor.Id, path = anchor.Path, sort = query["sort"], query });
                if (location["position"] is { } found) top = found.GetValue<int>();
            }
        }
        top = Math.Clamp(top, 0, Math.Max(0, total - 1));
        if (total > 0 && PageStart(top) != offset)
        {
            query["offset"] = PageStart(top).ToString();
            page = await CatalogCollection.ReadPageWithPosterKeysAsync(current, query);
        }
        return (page, top);
    }

    private async Task ReloadAsync(BrowseRoute? restore = null, JsonNode? fetchedSummary = null, bool background = false,
        bool openingFolder = false)
    {
        if (service == null || stopped) return;
        CancelSelectionRead();
        EndRectangle();
        if (restore != null) rangeAnchor = null;
        var cycle = ++catalogCycle;
        var state = restore ?? CaptureRoute();
        var completed = false;
        deferredCatalogTimer.Stop();
        loading = true; LoadingRing.IsActive = !background;
        try
        {
            var stage = StartFolderStage();
            var summary = fetchedSummary ?? await service.CallAsync("catalog");
            RecordFolderStage("catalog_read", stage);
            if (cycle != catalogCycle || stopped) return;
            // 扫描发布后先应用已核实的旧路径映射，避免一次普通刷新提前清掉选择。
            if (scanTracksPaths && summary["scan_phase"]?.ToString() is ("publishing" or "done")) return;
            catalog = summary;
            UpdateThumbnailCacheStatus(summary);
            if (auditionAsset is { } audition && !Roots.Any(root => root["id"]?.GetValue<long>() == audition.Root &&
                root["available"]?.GetValue<bool>() == true)) ClearAudition();
            stage = StartFolderStage();
            var unavailableSmartScope = ActiveSmartFolder != null && !SmartScopeExists(route);
            var currentRoot = CurrentRoot;
            if (route.SmartFolderId == null && route.Mode == "folder" && currentRoot == null) route = new();
            if (route.SmartFolderId == null && route.Mode == "folder" && route.Folder.Length > 0)
            {
                var directories = summary["directories"]!.AsArray();
                var rootId = currentRoot?["id"]?.GetValue<long>();
                var folder = route.Folder;
                while (folder.Length > 0 && !directories.Any(item => item?["root"]?.GetValue<long>() == rootId &&
                    item?["folder"]?.GetValue<string>() == folder)) folder = ParentFolder(folder);
                if (folder != route.Folder) route = route with { Folder = folder };
            }
            RecordFolderStage("folder_validation", stage);
            _ = SetGridCacheFocusAsync(route.Mode == "folder" ? CurrentRoot?["id"]?.GetValue<long>() : null,
                route.Mode == "folder" ? route.Folder : "");
            var parameters = Query(summary);
            JsonNode page;
            var position = state.Top;
            var trash = route.Mode == "trash";
            string? trashStatus = null;
            stage = StartFolderStage();
            if (unavailableSmartScope)
                page = new JsonObject { ["total"] = 0, ["size"] = 0L, ["offset"] = 0, ["files"] = new JsonArray() };
            else if (trash)
            {
                var result = await service.CallAsync("trash");
                if (cycle != catalogCycle || stopped) return;
                summary["trash_count"] = result["items"]!.AsArray().Count;
                summary["trash_revision"] = result["trash_revision"]?.DeepClone();
                var advancedFilter = TrashAdvancedFilter(route.Filters);
                var rows = result["items"]!.AsArray().Where(item =>
                    advancedFilter(item) &&
                    (route.Kind == "all" || item?["kind"]?.ToString() == route.Kind) &&
                    (string.IsNullOrEmpty(route.Search) || new[] { "name", "relative", "tags", "root_name" }.Any(key => item?[key]?.ToString().Contains(route.Search, StringComparison.OrdinalIgnoreCase) == true)));
                rows = route.Sort switch
                {
                    "name" => rows.OrderBy(item => item?["name"]?.ToString(), StringComparer.CurrentCultureIgnoreCase),
                    "size" => rows.OrderByDescending(item => item?["size"]?.GetValue<long>() ?? 0),
                    _ => rows
                };
                var filtered = rows.ToArray();
                page = new JsonObject { ["total"] = filtered.Length, ["size"] = filtered.Sum(item => item?["size"]?.GetValue<long>() ?? 0), ["offset"] = 0, ["files"] = new JsonArray(filtered.Select(item => item!.DeepClone()).ToArray()) };
                if (result["errors"]!.AsArray().Count > 0)
                    trashStatus = "部分共享回收站暂不可访问";
                else if (result["pending_roots"]?.AsArray().Count > 0)
                    trashStatus = "部分共享回收站正在后台读取";
            }
            else
            {
                try { (page, position) = await ReadBrowsePageAsync(parameters, state); }
                finally { RecordFolderStage("items_read", stage); }
            }
            RecordStartupGalleryStage("startup_gallery_page_ms");
            JsonNode? checkedRows = null;
            if (!trash && !unavailableSmartScope && state.SelectedPaths.Length > 0)
                checkedRows = await service.CallAsync("selection_paths", new { query = parameters, paths = state.SelectedPaths });
            if (cycle != catalogCycle || stopped) return;
            stage = StartFolderStage();
            if (collection != null) collection.Cancelled = true;
            ClearHover();
            var next = new CatalogCollection(service, parameters, DispatcherQueue, () => VisibleIndex);
            if (Option("--smoke-mode") is "dense-grid" or "large")
                next.PageApplied = (start, allocated) =>
                {
                    MeasureDensePosterStage("catalog_page_apply", start);
                    smokeTimings["catalog_page_allocated_bytes"] = smokeTimings.GetValueOrDefault("catalog_page_allocated_bytes") + allocated;
                };
            next.Initialize(page);
            foreach (var row in next.LoadedRows) row.ConfigureCard(cardFields);
            if (trash) foreach (var row in next.LoadedRows) row.IsTrash = true;
            next.PageLoaded += (start, count) => OnPageLoaded(next, start, count);
            next.Failed += error =>
            {
                if (!ReferenceEquals(next, collection)) return;
                if (error is ServiceException { Status: 409 }) DeferCatalogRefresh();
                else ShowNotice(error.Message, InfoBarSeverity.Error);
            };
            // 新目录的布局位置由浏览记录恢复，不能沿用上一份目录的缩放锚点。
            layoutAnchor = null;
            var prepareGallery = !trash && ActiveView == Gallery && !SmokeWaitForGalleryViewport &&
                (collection == null || openingFolder && route.Mode == "folder" && !SmokeWaitForFolderViewport);
            collection = next;
            if (prepareGallery && next.Count > 0)
            {
                ResetCachedPosterReads();
                scheduledPosterRange = (-1, -1);
                _ = DecodeFirstGalleryPostersAsync(next, position);
            }
            updating = true;
            chosen.Clear();
            if (trash && state.SelectedPaths.Length > 0)
            {
                var retained = state.SelectedPaths.ToHashSet(StringComparer.Ordinal);
                foreach (var row in next.LoadedRows) if (retained.Contains(row.Path)) chosen[row.Path] = row;
            }
            if (checkedRows is JsonObject checkedMap)
                foreach (var pair in checkedMap)
                {
                    var row = new MediaAsset(-1); row.Fill((JsonObject)pair.Value!.DeepClone()); chosen[row.Path] = row;
                }
            var view = ActiveView;
            var inactive = view == Gallery ? (ListViewBase)DetailsList : Gallery;
            if (SmokeClearAssetViewBeforeBinding) view.ItemsSource = null;
            if (inactive.ItemsSource != null) inactive.ItemsSource = null;
            // 直接换数据源，旧选择按路径恢复，避免将上一目录的卡片位置当成选中项。
            if (view.SelectedItems.Count > 0) view.SelectedItems.Clear();
            view.ItemsSource = collection;
            RecordStartupGalleryStage("startup_gallery_bound_ms");
            foreach (var row in next.LoadedRows)
                if (chosen.ContainsKey(row.Path)) { chosen[row.Path] = row; view.SelectedItems.Add(row); }
            updating = false;
            RecordFolderStage("gallery_bind", stage);
            topIndex = Math.Clamp(position, 0, Math.Max(0, next.Count - 1));
            if (CurrentRoot != null) lastLibrary = route.Source;
            StoreLibraryTab(route);
            stage = StartFolderStage();
            BuildTree();
            RecordFolderStage("sidebar_tree", stage);
            stage = StartFolderStage();
            RefreshDirectFolders(state.SelectedFolderPath);
            RecordFolderStage("direct_folders", stage);
            stage = StartFolderStage();
            RefreshNavigation(); RefreshSelectionText();
            RestoreBrowserPosition(ActiveView, topIndex, state.FolderOffset ??
                (topIndex == 0 && state.ActivePath.Length == 0 && state.TopAnchor == null ? 0 : null));
            RenderSharedRows();
            var hasFolders = DirectFolderPanel.Visibility == Visibility.Visible;
            EmptyFolderAssets.Visibility = hasFolders && next.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
            EmptyState.Visibility = !hasFolders && next.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
            AssetSectionTitle.Text = $"素材 · {next.Count:N0}";
            EmptyTitle.Text = unavailableSmartScope ? "保存的目录不可用" : Roots.Any() ? "没有找到素材" : "连接第一个素材库";
            EmptyDescription.Text = unavailableSmartScope ? "连接原素材库或恢复这个目录后，可以重新打开该智能文件夹。"
                : route.Mode == "trash" ? "移入回收站的素材可在这里还原。"
                : route.Search.Length > 0 ? $"在{SearchScopeLabel(route.SearchScope)}中没有找到「{route.Search}」。可以扩大范围或调整关键词与筛选。"
                : Roots.Any() ? "可调整筛选条件，或切换到其他文件夹。"
                : "选择已有文件夹，或通过路径连接 NAS。素材保留在原来的位置。";
            var resultCount = $"{next.Count:N0} 项 · {MediaAsset.FormatSize(next.TotalSize)}";
            ScopeSubtitle.Text = route.Search.Length > 0 ? $"{SearchScopeLabel(route.SearchScope)} · {resultCount}" : resultCount;
            RefreshSearchControls(next.Count);
            StatusText.Text = trashStatus ??
                (CurrentRoot?["available"]?.GetValue<bool>() == false ? "目录离线 · 正在查看本地索引" : "就绪");
            var active = chosen.GetValueOrDefault(state.ActivePath) ?? chosen.Values.FirstOrDefault();
            RenderSelection(active);
            RecordFolderStage("controls", stage);
            completed = true;
        }
        catch (ServiceException error) when (error.Status == 409 && cycle == catalogCycle && !stopped)
        {
            if (MeasureFolderFirstScreen && openingFolder)
                smokeTimings["folder_revision_retries"] = smokeTimings.GetValueOrDefault("folder_revision_retries") + 1;
            if (background) DeferCatalogRefresh();
            else await ReloadAsync(state, openingFolder: openingFolder);
        }
        catch (Exception error) { if (cycle == catalogCycle && !stopped) ShowNotice(error.Message, InfoBarSeverity.Error); }
        finally
        {
            if (cycle == catalogCycle && !stopped)
            {
                loading = false;
                LoadingRing.IsActive = false;
                QueueVisiblePosters();
                if (completed)
                {
                    RefreshRatingEditor();
                    OrganizeButton.IsEnabled = CanOrganize();
                    _ = PersistAsync();
                }
            }
        }
    }

    private void OnPageLoaded(CatalogCollection source, int start, int count)
    {
        if (source != collection || source.Cancelled) return;
        updating = true;
        for (var index = start; index < start + count; index++)
        {
            var row = source.Row(index);
            row.ConfigureCard(cardFields);
            if (chosen.ContainsKey(row.Path)) { chosen[row.Path] = row; if (!ActiveView.SelectedItems.Contains(row)) ActiveView.SelectedItems.Add(row); }
            if (ActiveView.ContainerFromIndex(index) != null)
                _ = LoadCardMetadataAsync(row);
        }
        updating = false;
        QueueVisiblePosters();
    }

    private void OnContainerChanging(ListViewBase sender, ContainerContentChangingEventArgs args)
    {
        if (args.Item is not MediaAsset row || collection == null) return;
        if (args.InRecycleQueue)
        {
            if (row == hoverRow) ClearHover();
            return;
        }
        // 素材模板使用编译绑定和卡片标识，无需为整棵视觉树传播数据上下文。
        args.Handled = true;
        row.ConfigureCard(cardFields);
        if (!row.Loaded) _ = collection.EnsureAsync(args.ItemIndex);
        else
        {
            RecordStartupGalleryStage("startup_gallery_container_ms");
            QueueVisiblePosters();
            _ = LoadCardMetadataAsync(row);
        }
        if (args.ItemIndex < topIndex || args.ItemIndex > topIndex + 40) topIndex = Math.Max(0, args.ItemIndex - 8);
    }

    private int GalleryPosterWidth()
    {
        var width = ActiveView == Gallery
            ? Gallery.ItemsPanelRoot is ItemsWrapGrid { ItemWidth: > 12 } panel ? panel.ItemWidth - 12 : thumbnailSize
            : 40;
        var pixels = width * (RootGrid.XamlRoot?.RasterizationScale ?? 1);
        // 以小档位跟随缩放和屏幕比例，避免滑块的每个像素变化都重新解码。
        return Math.Clamp((int)Math.Ceiling(pixels / 64) * 64, 64, 768);
    }

    private static bool PosterMatches(GalleryPoster? poster, int width) =>
        poster is { Image.PixelWidth: > 0 } && poster.Width >= width;

    private async Task<string?> ReadPosterPathAsync(MediaAsset row, bool offline, bool interactive, bool prefetch = false,
        int? meshView = null, int? documentPage = null, int? documentFrame = null)
    {
        var result = await service!.CallAsync("poster", new
        {
            id = row.IsTrash ? (object)row.Identifier : row.Id, root = row.Root, path = row.Path,
            trash = row.IsTrash, cached_only = offline, preview_identity = row.Data?["preview_identity"],
            project_preview_revision = row.ProjectPreviewRevision,
            interactive, prefetch, grid = !interactive, mesh_view = meshView, document_page = documentPage, document_frame = documentFrame
        });
        if (interactive && selected?.Id == row.Id && (result["preview_resource_paths"] ?? result["fbx_texture_paths"]) is JsonArray paths)
        {
            learnedPreviewPaths = (row.Id, paths.OfType<JsonValue>().Select(path => path.ToString()).ToArray());
            UpdateWatchedPreviewFiles();
        }
        return result["path"]?.ToString();
    }

    private async Task<BitmapImage?> ReadInspectorPosterAsync(MediaAsset row)
    {
        if (!row.Loaded || service == null || stopped || row.Kind == "other") return null;
        var key = row.CacheKey;
        var offline = AssetIsOffline(row);
        await inspectorPosterSlot.WaitAsync(closing.Token);
        try
        {
            if (stopped || selected?.CacheKey != key) return null;
            if (inspectorPoster is { } cached && cached.Key == key && cached.Offline == offline) return cached.Image;
            var path = await ReadPosterPathAsync(row, offline, interactive: true);
            if (path == null || stopped || selected?.CacheKey != key) return null;
            var image = await DecodePosterFileAsync(path, 0);
            if (!stopped && selected?.CacheKey == key) inspectorPoster = (key, offline, image);
            return image;
        }
        finally { inspectorPosterSlot.Release(); }
    }

    private async Task LoadGalleryPosterAsync(MediaAsset row, int width, bool prefetch = false)
    {
        if (!row.Loaded || service == null || stopped || row.Kind == "other") return;
        var key = row.CacheKey;
        if (bitmaps.TryUse(row, width)) return;
        if (posterJobs.Contains(key) || posterMisses.GetValueOrDefault(key) > DateTime.UtcNow || !posterSlots.Wait(0)) return;
        posterJobs.Add(key);
        var origin = collection;
        BitmapSource? bitmap = null;
        var retrySoon = false;
        try
        {
            var path = await ReadPosterPathAsync(row, AssetIsOffline(row), interactive: false, prefetch: prefetch);
            if (path != null && !stopped && (!prefetch || origin == collection))
            {
                if (smokeLegacyGalleryDecoder)
                    bitmap = await DecodePosterFileAsync(path, width);
                else
                {
                    // 新生成的磁盘缩略图也按卡片尺寸解码后再放进位图缓存。
                    var pixels = await Task.Run(async () =>
                    {
                        using var file = OpenPosterFile(path);
                        using var stream = await OpenGalleryPosterStreamAsync(file, true, false, closing.Token).ConfigureAwait(false);
                        return await ReadGalleryPixelsAsync(stream, width, closing.Token).ConfigureAwait(false);
                    });
                    if (!stopped && row.CacheKey == key && (!prefetch || origin == collection))
                        bitmap = CreateGalleryBitmap(pixels);
                }
                if (bitmap != null && !stopped && row.CacheKey == key && (!prefetch || origin == collection))
                    RememberPoster(row, key, new(bitmap, width));
            }
        }
        catch (ServiceException error) when (error.Status == 429) { retrySoon = true; }
        catch (Exception error)
        {
            // 当前视口之外的缩略图失败不打断浏览，重新进入时可重试。
            if (Option("--smoke-result") != null)
                lastPosterDecodeFailure = $"{row.Name} · {error.GetType().Name}: {error.Message}";
        }
        finally
        {
            if (bitmap == null && !stopped && (!prefetch || origin == collection))
            {
                posterMisses[key] = DateTime.UtcNow.AddMilliseconds(retrySoon ? 120 : 4000);
                if (retrySoon) _ = RetryVisiblePostersAsync();
                if (posterMisses.Count > 384) posterMisses.Remove(posterMisses.Keys.First());
            }
            posterSlots.Release();
            posterJobs.Remove(key);
            QueueVisiblePosters();
        }
    }

    private async Task RetryVisiblePostersAsync()
    {
        await Task.Delay(125);
        QueueVisiblePosters();
    }

    internal static async Task<BitmapImage> DecodePosterFileAsync(string path, int width)
    {
        using var file = await Task.Run(() => OpenPosterFile(path));
        return await DecodePosterStreamAsync(file, width);
    }

    internal static async Task<BitmapImage?> DecodeIndexedPosterAsync(string directory, string key, CancellationToken cancellation)
    {
        using var file = await Task.Run(() => OpenGalleryPosterCache(directory, key), cancellation);
        return file == null || cancellation.IsCancellationRequested ? null : await DecodePosterStreamAsync(file, 0);
    }

    internal static async Task<BitmapImage?> ReadCachedVideoCoverAsync(LibraryService service, MediaAsset row,
        CancellationToken cancellation)
    {
        try
        {
            // 只读取本机已有的封面，避免与播放争抢 NAS 读取和视频解码。
            if (row.PosterCacheKey is { } key)
                return await DecodeIndexedPosterAsync(service.DataDirectory, key, cancellation);
            if (!row.TryGetCachedPosterHint(out var path))
            {
                var result = await service.CallAsync("poster-cache", new
                {
                    assets = new[] { new { id = row.Id, path = row.Path, size = row.Size,
                        modified = row.Data?["modified"], preview_identity = row.Data?["preview_identity"],
                        project_preview_revision = row.ProjectPreviewRevision } }
                }, cancellation);
                path = result[row.Identifier]?.ToString();
            }
            if (string.IsNullOrEmpty(path) || cancellation.IsCancellationRequested) return null;
            return await DecodePosterFileAsync(path, 0);
        }
        catch (Exception error) when (error is IOException or ServiceException or TimeoutException or OperationCanceledException or
            ObjectDisposedException or UnauthorizedAccessException or System.Runtime.InteropServices.COMException) { return null; }
    }

    private static FileStream OpenPosterFile(string path) => new(path, FileMode.Open, FileAccess.Read,
        FileShare.Read | FileShare.Delete, 4096, FileOptions.Asynchronous | FileOptions.SequentialScan);

    private static async Task<BitmapImage> DecodePosterStreamAsync(FileStream file, int width)
    {
        using var stream = file.AsRandomAccessStream();
        return await DecodePosterStreamAsync(stream, width);
    }

    private static async Task<BitmapImage> DecodePosterStreamAsync(IRandomAccessStream stream, int width)
    {
        var bitmap = new BitmapImage { DecodePixelWidth = width };
        await bitmap.SetSourceAsync(stream);
        return bitmap;
    }

    private static async Task<(byte[] Bytes, int Width, int Height)> ReadGalleryPixelsAsync(
        IRandomAccessStream stream, int width, CancellationToken cancellation)
    {
        var decoder = await BitmapDecoder.CreateAsync(stream).AsTask(cancellation).ConfigureAwait(false);
        var scale = Math.Min(1.0, width / (double)decoder.OrientedPixelWidth);
        var scaledWidth = (uint)Math.Max(1, Math.Round(decoder.PixelWidth * scale));
        var scaledHeight = (uint)Math.Max(1, Math.Round(decoder.PixelHeight * scale));
        var transform = new BitmapTransform
        {
            ScaledWidth = scaledWidth, ScaledHeight = scaledHeight, InterpolationMode = BitmapInterpolationMode.Fant
        };
        var pixels = await decoder.GetPixelDataAsync(BitmapPixelFormat.Bgra8, BitmapAlphaMode.Premultiplied,
            transform, ExifOrientationMode.RespectExifOrientation, ColorManagementMode.ColorManageToSRgb)
            .AsTask(cancellation).ConfigureAwait(false);
        var rotated = decoder.OrientedPixelWidth != decoder.PixelWidth;
        return (pixels.DetachPixelData(), (int)(rotated ? scaledHeight : scaledWidth),
            (int)(rotated ? scaledWidth : scaledHeight));
    }

    private static WriteableBitmap CreateGalleryBitmap((byte[] Bytes, int Width, int Height) pixels)
    {
        var image = new WriteableBitmap(pixels.Width, pixels.Height);
        pixels.Bytes.CopyTo(image.PixelBuffer);
        return image;
    }

    private static Task<IRandomAccessStream> OpenGalleryPosterStreamAsync(FileStream file, bool buffer,
        bool useWindowsBuffer, CancellationToken cancellation) => buffer && file is { Length: > 0 and <= BufferedPosterLimit }
        ? BufferPosterAsync(file, cancellation, useWindowsBuffer) : Task.FromResult(file.AsRandomAccessStream());

    private static async Task<IRandomAccessStream> BufferPosterAsync(FileStream file, CancellationToken cancellation,
        bool useWindowsBuffer)
    {
        var bytes = new byte[checked((int)file.Length)];
        await file.ReadExactlyAsync(bytes, cancellation).ConfigureAwait(false);
        var stream = new InMemoryRandomAccessStream();
        try
        {
            if (useWindowsBuffer)
            {
                using var writer = new DataWriter(stream);
                writer.WriteBytes(bytes);
                await writer.StoreAsync().AsTask(cancellation).ConfigureAwait(false);
                writer.DetachStream();
            }
            else if (await stream.WriteAsync(bytes.AsBuffer()).AsTask(cancellation).ConfigureAwait(false) != bytes.Length)
                throw new IOException("未能读取完整的缩略图缓存");
            stream.Seek(0);
            return stream;
        }
        catch
        {
            stream.Dispose();
            throw;
        }
    }

    private static FileStream? OpenGalleryPosterCache(string dataDirectory, string cacheKey)
    {
        foreach (var cache in PosterCacheDirectories)
        {
            var folder = Path.Combine(dataDirectory, cache, cacheKey);
            FileStream stream;
            try { stream = OpenPosterFile(Path.Combine(folder, "poster.jpg")); }
            catch (FileNotFoundException) { continue; }
            catch (DirectoryNotFoundException) { continue; }

            // 与服务的缓存清理使用相同的最近访问时间。
            try
            {
                var now = DateTime.UtcNow;
                if (now - Directory.GetLastWriteTimeUtc(folder) >= TimeSpan.FromMinutes(1))
                    Directory.SetLastWriteTimeUtc(folder, now);
            }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException) { }
            return stream;
        }
        return null;
    }

    private CancellationTokenSource? cachedPosterReadScope;
    private CachedPosterDispatch? cachedPosterDispatch;
    private Task? holdCachedPosterWorkerForSmoke;

    private static async Task CancelPosterReadScopeAsync(CancellationTokenSource scope)
    {
        using (scope)
        {
            try { await scope.CancelAsync().ConfigureAwait(false); }
            catch (AggregateException) { }
        }
    }

    private async Task DecodeCachedPosterAsync(CachedPosterWork work)
    {
        var (source, row, key, width, diskKey, path, prefetchViewport, firstPaint) = work;
        var active = decodingCachedPosters;
        if (active.Count >= cachedPosterLimit || cachedPosterDecodesInFlight >= CachedPosterDecodeBudget || !active.Add(key))
            return;
        cachedPosterDecodesInFlight++;
        RecordStartupGalleryStage("startup_gallery_disk_job_ms");
        var cancellation = (cachedPosterReadScope ??= CancellationTokenSource.CreateLinkedTokenSource(closing.Token)).Token;
        bool IsRelevant()
        {
            if (stopped || active != decodingCachedPosters || cancellation.IsCancellationRequested ||
                source != collection || row.CacheKey != key) return false;
            var (first, last) = PosterRange();
            return (firstPaint && ActiveView == Gallery && width == scheduledPosterWidth && scheduledPosterRange.First < 0) ||
                row.Index >= first && row.Index <= last ||
                prefetchViewport == (first, last) && width == scheduledPosterWidth;
        }
        var refill = false;
        try
        {
            var dataDirectory = service!.DataDirectory;
            var buffer = !denseDirectPosterStream;
            var stage = measureDensePosterStages ? "dense" : measureGridPosterStages ? "grid" : null;
            var start = stage == null ? 0 : Stopwatch.GetTimestamp();
            FileStream? OpenFile() => diskKey == null ? OpenPosterFile(path!) : OpenGalleryPosterCache(dataDirectory, diskKey);
            BitmapSource? bitmap = null;
            if (smokeLegacyGalleryDecoder)
            {
                var opened = await Task.Run(async () =>
                {
                    var input = OpenFile();
                    try { return (File: input, Stream: input == null ? null : await OpenGalleryPosterStreamAsync(input, buffer, true, cancellation).ConfigureAwait(false)); }
                    catch { input?.Dispose(); throw; }
                });
                using var file = opened.File;
                using var stream = opened.Stream;
                if (start != 0) MeasureDensePosterStage(stage + "_read", start);
                if (!IsRelevant()) return;
                var decode = start == 0 ? 0 : Stopwatch.GetTimestamp();
                if (stream != null) bitmap = await DecodePosterStreamAsync(stream, width);
                if (decode != 0) MeasureDensePosterStage(stage + "_decode", decode);
            }
            else
            {
                // 读盘、缩放和解码在同一后台任务完成，界面线程只接收已解码的像素。
                var hold = holdCachedPosterWorkerForSmoke;
                var decoded = Task.Run(async () =>
                {
                    if (hold != null) await hold.ConfigureAwait(false);
                    cancellation.ThrowIfCancellationRequested();
                    using var file = OpenFile();
                    using var stream = file == null ? null : await OpenGalleryPosterStreamAsync(file, buffer, false, cancellation).ConfigureAwait(false);
                    var readFinished = start == 0 ? 0 : Stopwatch.GetTimestamp();
                    (byte[] Bytes, int Width, int Height)? pixels = stream == null ? null :
                        await ReadGalleryPixelsAsync(stream, width, cancellation).ConfigureAwait(false);
                    return (Pixels: pixels, ReadFinished: readFinished, DecodeFinished: start == 0 ? 0 : Stopwatch.GetTimestamp());
                });
                var result = cachedPosterLimit >= 8
                    ? await (cachedPosterDispatch ??= new(DispatcherQueue)).Batch(decoded)
                    : await decoded;
                var resumed = start == 0 ? 0 : Stopwatch.GetTimestamp();
                if (start != 0) MeasureDensePosterStage(stage + "_read", start, result.ReadFinished);
                if (!IsRelevant()) return;
                if (result.Pixels is { } pixels) bitmap = CreateGalleryBitmap(pixels);
                if (result.ReadFinished != 0)
                {
                    MeasureDensePosterStage(stage + "_decode", result.ReadFinished, result.DecodeFinished);
                    MeasureDensePosterStage(stage + "_dispatcher", result.DecodeFinished, resumed);
                    MeasureDensePosterStage(stage + "_bitmap", resumed);
                    MeasureDensePosterStage(stage + "_apply", result.DecodeFinished);
                }
            }

            if (IsRelevant() && !PosterMatches(row.GalleryThumbnail, width))
            {
                if (bitmap == null)
                {
                    RememberMissingPoster(key);
                    refill = true;
                }
                else
                {
                    RememberPoster(row, key, new(bitmap, width));
                    RecordStartupGalleryStage("startup_gallery_disk_poster_ms");
                }
            }
        }
        catch (OperationCanceledException) when (cancellation.IsCancellationRequested) { }
        catch (Exception error)
        {
            if (Option("--smoke-result") != null)
                lastPosterDecodeFailure = $"{error.GetType().Name}: {error.Message}";
            if (IsRelevant())
            {
                RememberMissingPoster(key);
                refill = true;
            }
        }
        finally
        {
            active.Remove(key);
            cachedPosterDecodesInFlight--;
            if (!refillPostersQueued) PumpCachedPosters();
            // 同一视口的预读按批推进，避免每张位图都触发可见区查询。
            if (refill || source != collection || width != scheduledPosterWidth ||
                decodingCachedPosters.Count == 0 && prefetchViewport != PosterRange())
                QueueVisiblePosters();
        }
    }

    private int CachedPosterSlotsFor(int count)
    {
        var available = Math.Clamp(Environment.ProcessorCount / 2, 1, 16);
        return smokePosterDecodeLimit ?? Math.Min(available, Math.Clamp((count + 15) / 16, 6, 16));
    }

    private async Task DecodeFirstGalleryPostersAsync(CatalogCollection source, int first)
    {
        const int FirstPaintCandidates = 16;
        if (first < 0 || first >= source.Count) return;
        // 载入首页后只预读本机成品。视口有效后，由正常的可见区队列继续调度。
        var width = scheduledPosterWidth = GalleryPosterWidth();
        scheduledPosterCollection = source;
        cachedPosterLimit = CachedPosterSlotsFor(FirstPaintCandidates);
        var end = first + Math.Min(FirstPaintCandidates, source.Count - first);
        while (first < end && !stopped && source == collection && ActiveView == Gallery &&
               scheduledPosterRange.First < 0 && scheduledPosterWidth == width)
        {
            var capacity = Math.Min(cachedPosterLimit, CachedPosterDecodeBudget - cachedPosterDecodesInFlight);
            if (capacity <= 0) return;
            var batch = new List<Task>(capacity);
            for (; first < end && batch.Count < capacity; first++)
            {
                if (source.LoadedAt(first) is not { PosterCacheKey: { } diskKey } row ||
                    bitmaps.TryUse(row, width)) continue;
                batch.Add(DecodeCachedPosterAsync(new(source, row, row.CacheKey, width, diskKey, null, FirstPaint: true)));
            }
            await Task.WhenAll(batch);
        }
    }

    private async Task PumpAfterPosterCancellationAsync(HashSet<string> scope)
    {
        await Task.Delay(CachedPosterCancellationGraceMs);
        if (scope != decodingCachedPosters || stopped) return;
        cachedPosterReserveEnabled = true;
        PumpCachedPosters();
    }

    private void ResetCachedPosterReads()
    {
        if (smokeKeepStalePosterReads || cachedPosterReadScope is not { } previousReads) return;
        // 给正在取消的任务留出短暂时间，之后才为新视口开放少量额外槽位。
        cachedPosterReadScope = null;
        decodingCachedPosters = new(StringComparer.Ordinal);
        cachedPosterReserveEnabled = false;
        _ = CancelPosterReadScopeAsync(previousReads);
        if (cachedPosterDecodesInFlight > 0)
            _ = PumpAfterPosterCancellationAsync(decodingCachedPosters);
    }

    private void PumpCachedPosters()
    {
        if (stopped || loading || cachedPosterQueue.Count == 0) return;
        var (first, last) = PosterRange();
        while (decodingCachedPosters.Count < cachedPosterLimit && cachedPosterDecodesInFlight < CachedPosterDecodeBudget &&
            cachedPosterQueue.TryDequeue(out var work))
        {
            var row = work.Row;
            if (work.Source != collection || row.Index < first || row.Index > last ||
                row.CacheKey != work.Key || PosterMatches(row.GalleryThumbnail, work.Width) ||
                posterJobs.Contains(work.Key) || decodingCachedPosters.Contains(work.Key)) continue;
            if (work.Path != null) row.ForgetCachedPosterHint();
            _ = DecodeCachedPosterAsync(work);
        }
    }

    private void RememberPoster(MediaAsset row, string key, GalleryPoster poster)
    {
        bitmaps.Remember(key, row, poster);
        TrimDecodedPosters();
    }

    private void TrimDecodedPosters()
    {
        var byteBudget = smokeIgnorePosterByteBudget ? long.MaxValue : RecentPosterByteBudget;
        if (stopped || bitmaps.Count <= RecentPosterCapacity && bitmaps.PixelBytes <= byteBudget) return;
        var source = collection;
        var (first, last) = PosterRange();
        var visible = source == null || first < 0 ? 0 : Math.Max(0, Math.Min(last + 1, source.Count) - first);
        var limit = Math.Max(RecentPosterCapacity, visible + DenseViewportPosterReserve);
        if (bitmaps.Count <= limit && bitmaps.PixelBytes <= byteBudget) return;

        // 可见区和选中的缩略图优先保留。高分辨率卡片按解码后的像素大小回收。
        bitmaps.Trim(limit, byteBudget, selected is { Loaded: true } active ? active.CacheKey : null,
            row => row.Index >= first && row.Index < first + visible && source?.LoadedAt(row.Index) == row);
    }

    private void QueueVisiblePosters()
    {
        if (refillPostersQueued || stopped) return;
        refillPostersQueued = DispatcherQueue.TryEnqueue(async () =>
        {
            refillPostersQueued = false;
            await FillVisiblePostersAsync();
        });
    }

    private void OnAssetViewLoaded(object sender, RoutedEventArgs args)
    {
        if (sender is not ListViewBase view) return;
        // 列表挂载时滚动模板可能还没创建，视口布局必须独立监听。
        view.LayoutUpdated -= OnAssetViewLayoutUpdated;
        view.LayoutUpdated += OnAssetViewLayoutUpdated;
        if (FindGalleryScroller(view) is { } scroll)
        {
            scroll.ViewChanged -= OnAssetViewChanged;
            scroll.ViewChanged += OnAssetViewChanged;
        }
        QueueVisiblePosters();
    }

    private (int First, int Last) scheduledPosterRange = (-1, -1);
    private CatalogCollection? scheduledPosterCollection;

    // 首次挂载和尺寸变化可以产生有效视口，而不触发滚动事件。
    private void OnAssetViewLayoutUpdated(object? sender, object args)
    {
        if (stopped || loading || collection == null) return;
        if (scheduledPosterCollection != collection || scheduledPosterRange != PosterRange() ||
            scheduledPosterWidth != GalleryPosterWidth())
            QueueVisiblePosters();
    }

    private void OnAssetViewChanged(object? sender, ScrollViewerViewChangedEventArgs args)
    {
        if (!loading && !updating)
        {
            lastAssetScroll = Environment.TickCount64;
            if (deferredCatalogTimer.IsEnabled) DeferCatalogRefresh();
        }
        QueueVisiblePosters();
    }

    private (int First, int Last) PosterRange() => ActiveView.ItemsPanelRoot switch
    {
        ItemsWrapGrid grid => (grid.FirstVisibleIndex, grid.LastVisibleIndex + 4),
        ItemsStackPanel list => (list.FirstVisibleIndex, list.LastVisibleIndex + 4),
        _ => (-1, -1)
    };

    private async Task SetThumbnailInterestAsync(CatalogCollection? source, int first = 0, int last = -1)
    {
        if (service is not { } current || stopped) return;
        var ids = new List<long>();
        if (source != null && route.Mode != "trash")
        {
            // 覆盖当前视口和前后预读区域。远距离跳转会尽快取消旧任务。
            for (var index = Math.Max(0, first - 40); index <= Math.Min(last + 40, source.Count - 1); index++)
                if (source.LoadedAt(index) is { Loaded: true } row) ids.Add(row.Id);
        }
        if (thumbnailInterest.SequenceEqual(ids)) return;
        var submitted = thumbnailInterest = ids.ToArray();
        try { await current.CallAsync("thumbnail-focus", new { ids = submitted }, closing.Token); }
        catch { if (ReferenceEquals(thumbnailInterest, submitted)) thumbnailInterest = []; }
    }

    private async Task FillVisiblePostersAsync()
    {
        cachedPosterQueue.Clear();
        if (stopped || loading || service == null || collection is not { } source) return;
        TrimDecodedPosters();
        var range = PosterRange();
        var width = GalleryPosterWidth();
        if (scheduledPosterCollection != source || width != scheduledPosterWidth ||
            scheduledPosterRange.First >= 0 && range.First >= 0 &&
            (range.First > scheduledPosterRange.Last || range.Last < scheduledPosterRange.First))
            ResetCachedPosterReads();
        var moved = scheduledPosterCollection != source || scheduledPosterRange != range;
        scheduledPosterCollection = source;
        scheduledPosterWidth = width;
        var (first, last) = scheduledPosterRange = range;
        if (first < 0 || first >= source.Count) return;
        RecordStartupGalleryStage("startup_gallery_viewport_ms");
        var visibleCount = Math.Min(last + 1, source.Count) - first;
        // 密集视口提高本机缓存解码并发，原素材的读取槽位仍独立调度。
        cachedPosterLimit = CachedPosterSlotsFor(visibleCount);
        if (route.Mode != "trash")
        {
            // 索引页与图片解码并行，前后各预读一段近邻，反向滚动也能复用。
            var ahead = Math.Clamp((last - first) * 2, 24, 64);
            _ = source.EnsureAsync(first);
            _ = source.EnsureAsync(Math.Min(last, source.Count - 1));
            _ = source.EnsureAsync(Math.Max(0, first - ahead));
            _ = source.EnsureAsync(Math.Min(last + ahead, source.Count - 1));
        }
        _ = SetThumbnailInterestAsync(source, first, last);
        if (prefetchCollection != source)
        {
            prefetchCollection = source;
            prefetchOrigin = first;
            prefetchDirection = 1;
        }
        if (first != prefetchOrigin)
        {
            prefetchDirection = Math.Sign(first - prefetchOrigin);
            prefetchOrigin = first;
        }
        var visible = new List<MediaAsset>();
        var now = DateTime.UtcNow;
        for (var index = first; index <= Math.Min(last, source.Count - 1); index++)
        {
            if (source.LoadedAt(index) is not { } row || row.Kind == "other") continue;
            if (PosterMatches(row.GalleryThumbnail, width))
            {
                // 普通刷新无需重排缓存。拖回旧视口时让刚看到的位图重新成为近期使用项。
                if (moved) bitmaps.TryUse(row, width);
                continue;
            }
            var key = row.CacheKey;
            if (bitmaps.TryUse(row) && PosterMatches(row.GalleryThumbnail, width)) continue;
            if (!row.IsTrash && row.PosterCacheKey is { } diskKey &&
                cachedPosterMisses.GetValueOrDefault(key) <= now)
            {
                // 已有索引页上的任意位置都能直接查本机缓存，不占用批量查询的槽位。
                if (!decodingCachedPosters.Contains(key) && !posterJobs.Contains(key))
                    cachedPosterQueue.Enqueue(new(source, row, key, width, diskKey, null));
                continue;
            }
            if (row.TryGetCachedPosterHint(out var path))
            {
                if (path != null)
                {
                    if (!decodingCachedPosters.Contains(key))
                        cachedPosterQueue.Enqueue(new(source, row, key, width, null, path));
                    continue;
                }
                row.ForgetCachedPosterHint();
                RememberMissingPoster(key);
            }
            if (!posterJobs.Contains(key) && !decodingCachedPosters.Contains(key) && !posterCacheReads.Any(read =>
                read.Source == source && read.Keys.Contains(key))) visible.Add(row);
        }
        // 缓存解码完成后直接取下一张，避免每张图都重新扫描整个视口。
        PumpCachedPosters();
        var canLookUp = posterCacheReads.Count < 2 && !posterCacheReads.Any(read =>
            read.Source == source && read.First == first && read.Last == last);
        var batch = visible.Where(row => canLookUp && !row.IsTrash && cachedPosterMisses.GetValueOrDefault(row.CacheKey) <= now)
            .Take(CachedPosterReadLimit).Select(row => (Row: row, Key: row.CacheKey)).ToArray();
        if (batch.Length == 0)
        {
            // 缺缓存的素材继续按视口顺序解码，保留原有并行上限。
            foreach (var row in visible)
            {
                if (posterSlots.CurrentCount == 0) break;
                if (row.IsTrash || cachedPosterMisses.GetValueOrDefault(row.CacheKey) > now)
                    _ = LoadGalleryPosterAsync(row, width);
            }
            if (canLookUp && posterSlots.CurrentCount == 2 && decodingCachedPosters.Count == 0)
                await PrefetchPosterAsync(source, first, last);
            return;
        }

        var read = new PosterCacheRead(source, first, last, batch.Select(item => item.Key).ToHashSet(StringComparer.Ordinal));
        posterCacheReads.Add(read);
        try
        {
            using var timeout = CancellationTokenSource.CreateLinkedTokenSource(closing.Token);
            timeout.CancelAfter(TimeSpan.FromSeconds(2));
            var delayed = holdPosterCacheForSmoke?.Invoke();
            var found = await service.CallAsync("poster-cache", new
            {
                assets = batch.Select(item => new
                {
                    id = item.Row.Id, path = item.Row.Path, size = item.Row.Size,
                    modified = item.Row.Data?["modified"], preview_identity = item.Row.Data?["preview_identity"],
                    project_preview_revision = item.Row.ProjectPreviewRevision
                })
            }, timeout.Token);
            if (delayed != null) await delayed.WaitAsync(timeout.Token);
            if (stopped || source != collection) return;
            foreach (var (row, key) in batch)
            {
                if (row.CacheKey != key || PosterMatches(row.GalleryThumbnail, width)) continue;
                if (found[row.Id.ToString()] is not { } path) RememberMissingPoster(key);
                else row.RememberCachedPosterHint(path.ToString());
            }
        }
        catch (ServiceException error) when (error.Status == 429)
        {
            // 两批缓存仍在读取时等下一轮，避免把忙碌当成缓存不存在。
            await Task.Delay(100);
        }
        catch
        {
            // 本机查询失败时恢复逐项读取，避免阻塞当前视口。
            if (source == collection)
            {
                (first, last) = PosterRange();
                foreach (var (row, key) in batch)
                    if (row.Index >= first && row.Index <= last) RememberMissingPoster(key);
            }
        }
        finally
        {
            posterCacheReads.Remove(read);
            QueueVisiblePosters();
        }
    }

    private async Task PrefetchPosterAsync(CatalogCollection source, int first, int last)
    {
        if (prefetchingPoster || route.Mode == "trash") return;
        var visible = Math.Min(last + 1, source.Count) - first;
        var reserve = Math.Max(RecentPosterCapacity - visible, DenseViewportPosterReserve);
        var range = Math.Min(Math.Max(12, visible - 4), reserve - 1);
        var direction = prefetchDirection;
        var start = direction > 0 ? last + 1 : first - 1;
        if (start < 0 || start >= source.Count) return;
        var end = Math.Clamp(start + direction * (range - 1), 0, source.Count - 1);
        var viewport = (first, last);
        var width = scheduledPosterWidth;
        bool SameViewport() => source == collection && PosterRange() == viewport && width == scheduledPosterWidth;
        bool CanPrefetch() => !stopped && !loading && SameViewport() && cachedPosterQueue.Count == 0;
        prefetchingPoster = true;
        try
        {
            // 连续拖动时先补齐当前可见区，滚动稍停后再预读近邻。
            var quiet = 40 - (Environment.TickCount64 - lastAssetScroll);
            if (quiet > 0) await Task.Delay((int)quiet);
            if (!CanPrefetch()) return;
            // 只读取紧邻的索引页。已有的分段缓存上限同时约束预读。
            if (start / CatalogCollection.Chunk != first / CatalogCollection.Chunk)
                await source.EnsureAsync(start);
            if (end / CatalogCollection.Chunk != start / CatalogCollection.Chunk)
                await source.EnsureAsync(end);
            if (!CanPrefetch()) return;
            _ = SetThumbnailInterestAsync(source, first, last);
            var now = DateTime.UtcNow;
            MediaAsset? cold = null;
            var batch = new List<Task>(3);
            for (var index = start; ; index += direction)
            {
                if (source.LoadedAt(index) is { Kind: "image" or "video" or "document" or "font" } row &&
                    !PosterMatches(row.GalleryThumbnail, width))
                {
                    var key = row.CacheKey;
                    if (!bitmaps.TryUse(row, width) && !posterJobs.Contains(key) && !decodingCachedPosters.Contains(key))
                    {
                        if (row.PosterCacheKey is { } diskKey && cachedPosterMisses.GetValueOrDefault(key) <= now)
                            batch.Add(DecodeCachedPosterAsync(new(source, row, key, width, diskKey, null, viewport)));
                        else if (cold == null && posterMisses.GetValueOrDefault(key) <= now)
                            cold = row;
                    }
                }
                if (batch.Count == 3 || index == end && batch.Count > 0)
                {
                    await Task.WhenAll(batch);
                    batch.Clear();
                    if (!CanPrefetch()) return;
                }
                if (index == end) break;
            }
            if (cold != null && posterSlots.CurrentCount == 2 && decodingCachedPosters.Count == 0)
                await LoadGalleryPosterAsync(cold, width, prefetch: true);
            else if (cold == null && CanPrefetch())
            {
                // 本机缓存尚未生成时沿用原素材的低并发预读。
                for (var index = start; ; index += direction)
                {
                    if (posterSlots.CurrentCount == 2 && decodingCachedPosters.Count == 0 &&
                        source.LoadedAt(index) is { Kind: "image" or "video" or "document" or "font" } row &&
                        !PosterMatches(row.GalleryThumbnail, width) && cachedPosterMisses.GetValueOrDefault(row.CacheKey) > now &&
                        posterMisses.GetValueOrDefault(row.CacheKey) <= now)
                    {
                        await LoadGalleryPosterAsync(row, width, prefetch: true);
                        break;
                    }
                    if (index == end) break;
                }
            }
        }
        finally
        {
            prefetchingPoster = false;
            if (!SameViewport()) QueueVisiblePosters();
        }
    }

    private void RememberMissingPoster(string key)
    {
        cachedPosterMisses[key] = DateTime.UtcNow.AddSeconds(6);
        if (cachedPosterMisses.Count > 384) cachedPosterMisses.Remove(cachedPosterMisses.Keys.First());
    }

    private string FolderKey(BrowseRoute value) => value.Source + "\0" + value.Folder;
    private static string ParentFolder(string folder) => folder.Contains('/') ? folder[..folder.LastIndexOf('/')] : "";

    private IEnumerable<JsonObject> DirectFolderRows(JsonObject root)
    {
        // 左侧搜索过的树只保留匹配节点。子文件夹卡片依然按完整目录索引查找。
        if (!SmokeScanDirectFolders && folderTreeChildren != null && unfilteredFolderTreeRevision == BrowseRevision(catalog))
            return folderTreeChildren[(route.Source, route.Folder)];
        var rootId = root["id"]!.GetValue<long>();
        return catalog!["directories"]!.AsArray().OfType<JsonObject>().Where(item =>
        {
            if (item["root"]!.GetValue<long>() != rootId) return false;
            var folder = item["folder"]!.GetValue<string>();
            return folder != "." && ParentFolder(folder) == route.Folder;
        });
    }

    private void RefreshDirectFolders(string? selectedPath)
    {
        var entries = Enumerable.Empty<FolderEntry>();
        if (route.SmartFolderId == null && CurrentRoot is { } root && route.Mode == "folder")
        {
            entries = SortFolders(DirectFolderRows(root))
                .Select(item =>
                {
                    var path = item["folder"]!.GetValue<string>();
                    return new FolderEntry(path[(path.LastIndexOf('/') + 1)..], item["count"]!.ToString(), route.Source, path);
                });
        }
        else if (route.SmartFolderId == null && route.Mode is ("all" or "video" or "image" or "audio") &&
            !route.Recursive && !route.Filters.IsActive)
        {
            entries = SortFolders(Roots.Where(item => item["available"]?.GetValue<bool>() == true))
                .Select(item => new FolderEntry(RootName(item["path"]!.ToString()), item["count"]!.ToString(), item["path"]!.ToString(), ""));
        }
        var visible = route.Search.Length > 0 && route.SearchScope != "view" ? [] :
            entries.Where(entry => entry.Name.Contains(route.Search, StringComparison.OrdinalIgnoreCase)).ToArray();
        checkedFolderCovers.Clear();
        pendingFolderCovers.Clear();
        DirectFolders.ItemsSource = visible;
        MarkFolderSelection(string.IsNullOrEmpty(selectedPath) ? null : visible.FirstOrDefault(entry => entry.FullPath == selectedPath));
        overviewCoverChecked = false;
        currentFolderCover = null;
        UpdateFolderOverview();
        DirectFolderTitle.Text = $"{(route.Mode == "folder" ? "子文件夹" : "素材库")} · {visible.Length:N0}";
        DirectFolderPanel.Visibility = visible.Length == 0 ? Visibility.Collapsed : Visibility.Visible;
        QueueFolderCovers();
    }

    private async Task SetGridCacheFocusAsync(long? root, string folder)
    {
        if (service == null || gridCacheFocus == (root, folder)) return;
        gridCacheFocus = (root, folder);
        try { await service.CallAsync("grid-cache-focus", new { root, folder }, closing.Token); }
        catch { if (gridCacheFocus == (root, folder)) gridCacheFocus = (null, ""); }
    }

    private readonly Queue<FolderEntry> pendingFolderCovers = new();

    private void RetryMissingFolderCovers()
    {
        if (folderCoversQueued || DirectFolders.ItemsSource is not FolderEntry[] entries) return;
        if (CurrentRoot != null && currentFolderCover == null) overviewCoverChecked = false;
        for (var index = 0; index < entries.Length && pendingFolderCovers.Count < 20; index++)
        {
            var entry = entries[index];
            if (entry.Cover == null && checkedFolderCovers.Contains(entry) && DirectFolders.TryGetElement(index) != null)
                pendingFolderCovers.Enqueue(entry);
        }
        if (pendingFolderCovers.Count > 0 || !overviewCoverChecked) QueueFolderCovers();
    }

    private void OnFolderCardPrepared(ItemsRepeater sender, ItemsRepeaterElementPreparedEventArgs args)
    {
        if (sender.ItemsSource is not FolderEntry[] entries || args.Index < 0 || args.Index >= entries.Length ||
            !checkedFolderCovers.Add(entries[args.Index])) return;
        pendingFolderCovers.Enqueue(entries[args.Index]);
        QueueFolderCovers();
    }

    private void QueueFolderCovers()
    {
        if (folderCoversQueued || stopped || service == null || DirectFolders.ItemsSource is not FolderEntry[]) return;
        folderCoversQueued = DispatcherQueue.TryEnqueue(async () =>
        {
            try { await ReadFolderCoversAsync(); }
            finally
            {
                folderCoversQueued = false;
                if (pendingFolderCovers.Count > 0 || !overviewCoverChecked) QueueFolderCovers();
            }
        });
    }

    private async Task ReadFolderCoversAsync()
    {
        if (service == null || stopped || DirectFolders.ItemsSource is not FolderEntry[] entries) return;
        var wanted = new List<FolderEntry>(20);
        var overview = !overviewCoverChecked && CurrentRoot != null ? new FolderEntry("", "", route.Source, route.Folder) : null;
        overviewCoverChecked = true;
        if (overview != null) wanted.Add(overview);
        while (wanted.Count < 20 && pendingFolderCovers.TryDequeue(out var entry)) wanted.Add(entry);
        if (wanted.Count == 0) return;
        try
        {
            var covers = await service.CallAsync("folder-covers",
                new { folders = wanted.Select(entry => new { source = entry.Source, folder = entry.Folder }) }, closing.Token);
            if (stopped || !ReferenceEquals(entries, DirectFolders.ItemsSource)) return;
            var paths = covers.AsArray();
            for (var index = 0; index < wanted.Count; index++)
            {
                if (paths[index] is not { } path) continue;
                var image = new BitmapImage { UriSource = new Uri(path.ToString()), DecodePixelWidth = 280 };
                if (wanted[index] == overview)
                    currentFolderCover = image;
                else wanted[index].Cover = image;
            }
            UpdateFolderOverview();
        }
        catch (Exception) { /* 缓存封面查询失败时继续显示文件夹图标。 */ }
    }

    private void UpdateFolderOverview()
    {
        FolderOverviewImage.Source = selectedFolder == null ? currentFolderCover : selectedFolder.Cover;
        FolderOverviewImage.Visibility = selected == null && FolderOverviewImage.Source != null ? Visibility.Visible : Visibility.Collapsed;
    }

    private void MarkFolderSelection(FolderEntry? folder)
    {
        if (ReferenceEquals(selectedFolder, folder)) return;
        selectedFolder?.SetSelected(false);
        selectedFolder = folder;
        selectedFolder?.SetSelected(true);
    }

    private void SelectFolderCard(FolderEntry? folder)
    {
        if (stopped || loading || ReferenceEquals(selectedFolder, folder)) return;
        CancelSelectionRead();
        EndRectangle();
        rangeAnchor = null;
        chosen.Clear();
        SyncSelectionToView();
        MarkFolderSelection(folder);
        RenderSelection(null);
        RefreshSelectionText();
    }

    private void OnDirectFolderSelected(object sender, RoutedEventArgs args)
    {
        if (sender is not Button { Tag: FolderEntry folder } card || loading || stopped) return;
        if (!ReferenceEquals(FocusManager.GetFocusedElement(card.XamlRoot), card)) card.Focus(FocusState.Programmatic);
        SelectFolderCard(folder);
    }

    private async void OnDirectFolderDoubleTapped(object sender, DoubleTappedRoutedEventArgs args)
    {
        if (sender is not Button { Tag: FolderEntry folder } || loading || stopped) return;
        args.Handled = true;
        SelectFolderCard(folder);
        await OpenBrowseFolderAsync(new("folder", folder.Source, folder.Folder));
    }

    private async void OnOpenSelectedFolder(object sender, RoutedEventArgs args)
    {
        if (!loading && selectedFolder is { } folder)
            await OpenBrowseFolderAsync(new("folder", folder.Source, folder.Folder));
    }

    private IOrderedEnumerable<JsonObject> SortFolders(IEnumerable<JsonObject> rows)
    {
        static int Count(JsonObject row) => row["count"]?.GetValue<int>() ?? 0;
        static int NameOrder(JsonObject row) => row["name_order"]?.GetValue<int>() ?? 0;
        return folderSort switch
        {
            "name-desc" => rows.OrderByDescending(NameOrder),
            "count-asc" => rows.OrderBy(Count).ThenBy(NameOrder),
            "count-desc" => rows.OrderByDescending(Count).ThenBy(NameOrder),
            _ => rows.OrderBy(NameOrder)
        };
    }

    private void ShowFolderSort(object sender, RoutedEventArgs args)
    {
        var menu = new MenuFlyout();
        foreach (var (mode, label) in FolderSorts)
        {
            var item = new RadioMenuFlyoutItem { Text = label, GroupName = "FolderSort", IsChecked = mode == folderSort };
            item.Click += (_, _) => SetFolderSort(mode);
            menu.Items.Add(item);
        }
        menu.ShowAt(FolderSortButton);
    }

    private void SetFolderSort(string mode)
    {
        if (!FolderSorts.TryGetValue(mode, out var label)) return;
        folderSort = mode;
        ToolTipService.SetToolTip(FolderSortButton, "文件夹排序 · " + label);
        BuildTree();
        RefreshDirectFolders(selectedFolder?.FullPath);
        if (selected == null) RenderSelection(null);
        RefreshNavigation();
        _ = PersistAsync();
    }
    private void BuildTree()
    {
        if (catalog == null) return;
        var query = FolderSearch.Text.Trim().Replace('\\', '/');
        // 普通浏览只更改选中节点，搜索时才按当前路径保留命中项之外的上下文。
        var searchContext = query.Length == 0 ? "" : route.Source + "|" + route.Folder;
        var signature = BrowseRevision(catalog) + "|" + query + "|" + folderSort + "|" + searchContext + "|" +
            string.Join("|", Roots.Select(root => root["available"]?.ToString()));
        if (signature == treeSignature) return;
        treeSignature = signature;
        var measure = startupSmokeClock != null;
        var treeStart = measure ? Stopwatch.GetTimestamp() : 0;
        updating = true;
        FolderTree.RootNodes.Clear(); folders.Clear(); folderNodes.Clear();
        var directories = catalog["directories"]!.AsArray().OfType<JsonObject>().ToArray();
        var hits = query.Length == 0 ? [] : SortFolders(directories).Where(item =>
        {
            var folder = item["folder"]!.ToString();
            return folder != "." && (query.Contains('/') ? folder : folder.Split('/')[^1]).Contains(query, StringComparison.OrdinalIgnoreCase);
        }).ToArray();
        var rootHits = query.Length == 0 ? [] : SortFolders(Roots).Where(root => RootName(root["path"]!.ToString()).Contains(query, StringComparison.OrdinalIgnoreCase)).ToArray();
        var allowed = new HashSet<string>();
        foreach (var root in rootHits.Take(300)) allowed.Add(root["id"] + "\0");
        if (query.Length > 0)
            foreach (var item in hits.Take(Math.Max(0, 300 - rootHits.Length)))
            {
                var folder = item["folder"]!.ToString(); var root = item["root"]!.ToString();
                while (folder.Length > 0 && folder != ".") { allowed.Add(root + "\0" + folder); folder = ParentFolder(folder); }
                allowed.Add(root + "\0");
            }
        var roots = SortFolders(Roots).ToArray();
        var sources = roots.ToDictionary(root => root["id"]!.ToString(), root => root["path"]!.ToString());
        folderTreeChildren = directories.Where(item =>
        {
            var folder = item["folder"]!.ToString();
            var id = item["root"]!.ToString();
            if (folder == "." || !sources.TryGetValue(id, out var path)) return false;
            return query.Length == 0 || allowed.Contains(id + "\0" + folder) ||
                path == route.Source && (route.Folder == folder || route.Folder.StartsWith(folder + "/", StringComparison.Ordinal));
        }).ToLookup(item => (sources[item["root"]!.ToString()], ParentFolder(item["folder"]!.ToString())));
        unfilteredFolderTreeRevision = query.Length == 0 ? BrowseRevision(catalog) : null;
        foreach (var root in roots)
        {
            var path = root["path"]!.ToString(); var identifier = root["id"]!.ToString();
            if (query.Length > 0 && !allowed.Contains(identifier + "\0") && path != route.Source) continue;
            var state = new BrowseRoute("folder", path);
            var status = root["available"]?.GetValue<bool>() == false ? "离线" : root["shared_tags"]?.GetValue<int>() == 1 ? "共享" : "";
            var node = CreateFolderTreeNode(state, RootName(path), root["count"]!.ToString(), status);
            FolderTree.RootNodes.Add(node);
            if (query.Length > 0 || expanded.Contains(FolderKey(state)))
                RestoreExpandedFolderTree(node, query.Length > 0);
        }
        sidebarTags = catalog["tags"]!.AsArray()
            .Select(item => new SidebarTag(item!["tag"]!.ToString(), item["count"]!.ToString())).ToArray();
        ApplyTagFilter();
        var matches = hits.Length + rootHits.Length;
        FolderSearchNote.Text = query.Length > 0 ? matches > 300 ? $"{matches} 个匹配，显示前 300 个" : $"{matches} 个匹配" : "";
        FolderSearchNote.Visibility = query.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
        ConnectedText.Text = $"已保存 {Roots.Count()} · 在线 {Roots.Count(root => root["available"]?.GetValue<bool>() == true)}";
        updating = false;
        if (measure)
        {
            smokeTimings.TryAdd("folder_sidebar_build_ms", Stopwatch.GetElapsedTime(treeStart).TotalMilliseconds);
        }
    }

    private TreeViewNode CreateFolderTreeNode(BrowseRoute target, string label, string count, string status = "")
    {
        var key = (target.Source, target.Folder);
        var node = new TreeViewNode
        {
            Content = new FolderTreeLabel(label, count, status),
            HasUnrealizedChildren = folderTreeChildren?.Contains(key) == true
        };
        folders[node] = target;
        folderNodes[key] = node;
        return node;
    }

    private void PopulateFolderTreeNode(TreeViewNode node)
    {
        if (!node.HasUnrealizedChildren || folderTreeChildren == null) return;
        var target = folders[node];
        foreach (var directory in SortFolders(folderTreeChildren[(target.Source, target.Folder)]))
        {
            var folder = directory["folder"]!.ToString();
            node.Children.Add(CreateFolderTreeNode(target with { Folder = folder },
                folder[(folder.LastIndexOf('/') + 1)..], directory["count"]!.ToString()));
        }
        node.HasUnrealizedChildren = false;
    }

    private void RestoreExpandedFolderTree(TreeViewNode node, bool search = false)
    {
        // 只为可见的展开分支建立原生节点，折叠目录仍保留完整索引。
        var pending = new Stack<TreeViewNode>();
        pending.Push(node);
        while (pending.TryPop(out var parent))
        {
            PopulateFolderTreeNode(parent);
            parent.IsExpanded = true;
            foreach (var child in parent.Children)
                if (search || expanded.Contains(FolderKey(folders[child]))) pending.Push(child);
        }
    }

    private TreeViewNode? RevealFolderTreeNode(string source, string folder)
    {
        if (!folderNodes.TryGetValue((source, ""), out var node)) return null;
        var path = new Stack<string>();
        for (var current = folder; current.Length > 0; current = ParentFolder(current))
            path.Push(current);
        while (path.TryPop(out var child))
        {
            if (!node.IsExpanded || node.HasUnrealizedChildren) RestoreExpandedFolderTree(node);
            if (!folderNodes.TryGetValue((source, child), out node)) return null;
        }
        return node;
    }

    private void RefreshNavigation()
    {
        var connected = Roots.Any();
        var availableUi = connected ? Visibility.Visible : Visibility.Collapsed;
        if ((SidebarPane.Visibility == Visibility.Visible) != (connected && ShowsSidebar) ||
            (InspectorPane.Visibility == Visibility.Visible) != (connected && layoutPanels.Inspector))
            ApplyWorkspacePanels();
        BrowserActions.Visibility = BrowserHeading.Visibility = BrowserNavigation.Visibility = availableUi;
        LibraryManageButton.IsEnabled = connected;
        ConnectButton.Visibility = connected ? Visibility.Collapsed : Visibility.Visible;
        SearchBox.IsEnabled = connected;
        SearchScopeButton.IsEnabled = connected;
        RefreshLibraryTabs();
        LibraryOfflineNotice.IsOpen = CurrentRoot?["available"]?.GetValue<bool>() == false;
        if (LibraryOfflineNotice.IsOpen)
        {
            LibraryOfflineNotice.Title = $"「{RootName(route.Source)}」暂时离线";
            LibraryOfflineNotice.Message = "仍可浏览本机索引和已缓存的缩略图。";
        }
        BackButton.IsEnabled = history.CanBack; ForwardButton.IsEnabled = history.CanForward; UpButton.IsEnabled = route.Mode == "folder";
        RecursiveButton.IsEnabled = route.Mode is "all" or "folder" or "video" or "image" or "audio";
        RestoreButton.Visibility = route.Mode == "trash" ? Visibility.Visible : Visibility.Collapsed;
        TrashActionsButton.Visibility = RestoreButton.Visibility;
        var onlineLibraries = Roots.Where(root => root["available"]?.GetValue<bool>() == true).ToArray();
        string KindCount(string kind) => onlineLibraries.Sum(root => root["kind_counts"]?[kind]?.GetValue<long>() ?? 0).ToString("N0");
        AllNavCount.Text = onlineLibraries.Sum(root => root["count"]?.GetValue<long>() ?? 0).ToString("N0");
        VideoNavCount.Text = KindCount("video");
        ImageNavCount.Text = KindCount("image");
        AudioNavCount.Text = KindCount("audio");
        FavoriteNavCount.Text = catalog?["favorites"]?.GetValue<int>().ToString("N0") ?? "";
        TrashNavCount.Text = catalog?["trash_count"]?.GetValue<int>().ToString("N0") ?? "";
        var smart = ActiveSmartFolder;
        ScopeTitle.Text = smart != null ? smart.Name + (smart.Rule.SameQuery(route) ? "" : "（已调整）") : route.Mode switch
        {
            "favorite" => "我的收藏", "trash" => "回收站", "tag" => route.Folder,
            "video" => "视频素材", "image" => "图片素材", "audio" => "音频素材",
            "assistant" => route.AssistantQuery is { } saved && JsonNode.Parse(saved)?["duplicate_scan"] != null ? "重复素材" : "AI 搜索结果",
            "folder" => route.Folder.Length == 0 ? RootName(route.Source) : route.Folder.Split('/')[^1],
            _ => "全部素材"
        };
        LocationBar.ItemsSource = route.Mode == "folder" ? new[] { RootName(route.Source) }.Concat(route.Folder.Split('/', StringSplitOptions.RemoveEmptyEntries)).ToArray() : new[] { ScopeTitle.Text };
        updating = true;
        LibraryNavigation.SelectedItem = smart == null ? LibraryNavigation.Items.OfType<ListViewItem>()
            .FirstOrDefault(item => item.Tag?.ToString() == route.Mode) : null;
        MarkSelectedTag();
        var activeNode = smart == null && route.Mode == "folder" ? RevealFolderTreeNode(route.Source, route.Folder) : null;
        FolderTree.SelectedNode = activeNode;
        if (startupSmokeClock != null) smokeTimings.TryAdd("folder_sidebar_initial_nodes", folders.Count);
        updating = false;
        RefreshFolderPins();
        RefreshSmartFolders();
        RefreshAdvancedFilterIndicator();
    }

    private void MarkSelectedTag()
    {
        TagsList.SelectedItem = route.SmartFolderId == null && route.Mode == "tag"
            ? (TagsList.ItemsSource as IEnumerable<SidebarTag>)?.FirstOrDefault(tag => tag.Name == route.Folder)
            : null;
    }

    private void ApplyTagFilter()
    {
        if (TagSearch == null || TagsList == null) return;
        var query = TagSearch.Text.Trim();
        var wasUpdating = updating;
        updating = true;
        TagsList.ItemsSource = query.Length == 0 ? sidebarTags :
            sidebarTags.Where(tag => tag.Name.Contains(query, StringComparison.OrdinalIgnoreCase)).ToArray();
        MarkSelectedTag();
        updating = wasUpdating;
    }

    private void ToggleTagSearch(object sender, RoutedEventArgs args)
    {
        if (TagSearch.Visibility == Visibility.Visible)
        {
            TagSearch.Text = "";
            TagSearch.Visibility = Visibility.Collapsed;
        }
        else
        {
            TagSearch.Visibility = Visibility.Visible;
            TagSearch.Focus(FocusState.Programmatic);
        }
    }

    private void OnTagSearch(AutoSuggestBox sender, AutoSuggestBoxTextChangedEventArgs args) => ApplyTagFilter();

    private void RefreshSelectionText()
    {
        OrganizeButton.Visibility = route.Mode != "trash" && chosen.Values.Any(row => row.Kind is "image" or "video")
            ? Visibility.Visible : Visibility.Collapsed;
        OrganizeButton.IsEnabled = CanOrganize();
        SelectionText.Text = $"{collection?.Count ?? 0:N0} 项" + (selectedFolder != null ? " · 已选 1 个文件夹" :
            chosen.Count > 0 ? $" · 已选 {chosen.Count:N0} 项 · {MediaAsset.FormatSize(chosen.Values.Sum(row => row.Size))}" : "");
        BatchTagsButton.Visibility = chosen.Count > 1 && route.Mode != "trash" ? Visibility.Visible : Visibility.Collapsed;
        RestoreButton.IsEnabled = chosen.Count > 0;
        PurgeSelectedItem.IsEnabled = chosen.Count > 0;
        RecycleButton.Visibility = route.Mode != "trash" && chosen.Count > 0 ? Visibility.Visible : Visibility.Collapsed;
    }

    private readonly SemaphoreSlim workspaceSaveGate = new(1);

    private async Task PersistAsync(bool reportFailure = false)
    {
        if (service == null || !initialized || stopped) return;
        await workspaceSaveGate.WaitAsync();
        try
        {
            var savedRoute = loading ? route : CaptureRoute();
            StoreLibraryTab(savedRoute);
            await service.CallAsync("workspace", new { state = new
            {
                route = savedRoute, library_tabs = libraryTabRoutes.ToArray(),
                expanded = expanded.ToArray(), list = ListModeButton.IsChecked == true,
                theme = RootGrid.RequestedTheme.ToString(),
                layout_panels = layoutPanels, layout_presets = savedLayouts, active_layout = activeLayoutName,
                panel_widths = new { sidebar = sidebarWidth, inspector = inspectorWidth, priority = paneWidthPriority },
                thumbnail_size = thumbnailSize, card_information = new Dictionary<string, bool>(cardFields), folder_sort = folderSort,
                directory_ratio = directoryRatio, preview_height = preferredPreviewHeight, app_icon = appIcon,
                last_library = lastLibrary, pinned_folders = folderPins.ToArray(), smart_folders = smartFolders.ToArray(),
                organizer_endpoint = organizerEndpoint, organizer_model = organizerModel, organizer_limit = organizerCallLimit,
                organizer_share = organizerShare, restore_workspace = restoreWorkspace, background_thumbnails = backgroundThumbnails,
                pending_source_recovery = recoveryRetryAt.Keys.ToArray(),
                tag_drafts = drafts.Where(pair => pair.Value.Text != pair.Value.Baseline).Select(pair => new
                {
                    target = pair.Key, fingerprint = pair.Value.Fingerprint,
                    baseline = pair.Value.Baseline, text = pair.Value.Text
                }).ToArray()
            } });
        }
        catch (Exception error)
        {
            if (reportFailure) throw;
            if (!stopped) StatusText.Text = "工作区保存失败：" + error.Message;
        }
        finally { workspaceSaveGate.Release(); }
    }
}

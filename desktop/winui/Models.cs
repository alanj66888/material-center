using System.Collections;
using System.Collections.Specialized;
using System.ComponentModel;
using System.Diagnostics;
using System.Runtime.CompilerServices;
using System.Text.Json.Nodes;
using Microsoft.UI.Dispatching;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Media.Imaging;

namespace MaterialCenter.WinUI;

public abstract class Observable : INotifyPropertyChanged
{
    public event PropertyChangedEventHandler? PropertyChanged;
    protected void Notify([CallerMemberName] string? property = null) => PropertyChanged?.Invoke(this, new(property));
}

internal sealed record GalleryPoster(BitmapSource Image, int Width)
{
    public long PixelBytes { get; } = 4L * Image.PixelWidth * Image.PixelHeight;
}

public sealed class MediaAsset(int index) : Observable
{
    private static readonly IReadOnlyDictionary<string, bool> EmptyCardFields = new Dictionary<string, bool>();
    private IReadOnlyDictionary<string, bool> cardFields = EmptyCardFields;
    public JsonNode? Metadata { get; private set; }
    private BitmapImage? hoverPoster;
    private string hoverTime = "";
    public int Index { get; } = index;
    public JsonObject? Data { get; private set; }
    private (string? Path, long Until) cachedPosterHint;
    private string? cacheKey;
    private bool trash;

    public bool TryGetCachedPosterHint(out string? path)
    {
        path = cachedPosterHint.Path;
        return cachedPosterHint.Until > Environment.TickCount64;
    }
    public void RememberCachedPosterHint(string? path) => cachedPosterHint = (path, Environment.TickCount64 + 2500);
    public void ForgetCachedPosterHint() => cachedPosterHint = default;
    public bool Loaded => Data != null;
    public string? PosterCacheKey => Data?["poster_cache_key"]?.ToString() is { Length: 64 } value &&
        value.All(char.IsAsciiHexDigit) ? value : null;
    public long Id => long.TryParse(Identifier, out var value) ? value : 0;
    public string Identifier => Data?["id"]?.ToString() ?? "";
    public string Path => Data?[IsTrash ? "payload" : "path"]?.ToString() ?? "";
    public string OriginalPath => IsTrash && Data?["root_path"] is { } root && Data["relative"] is { } relative
        ? System.IO.Path.Combine(root.ToString(), relative.ToString().Replace('/', System.IO.Path.DirectorySeparatorChar))
        : Path;
    public string Name => Data?["name"]?.ToString() ?? "正在读取…";
    public string Kind => Data?["kind"]?.ToString() ?? "";
    public string Tags => Data?["tags"]?.ToString() ?? "";
    public bool Favorite => Data?["favorite"]?.GetValue<int>() == 1;
    public int Rating => Data?["rating"]?.GetValue<int>() ?? 0;
    public long Size => Data?["size"]?.GetValue<long>() ?? 0;
    public long Root => Data?["root"]?.GetValue<long>() ?? 0;
    public string TypeLabel => (Data?["ext"]?.ToString()?.TrimStart('.') ?? Kind).ToUpperInvariant();
    public string DuplicateGroup => Data?["duplicate_group"] is { } group ? $"重复组 {group}" : "";
    public string Information => Loaded ? Join(TypeLabel, FormatSize(Size), DuplicateGroup) : "";
    public string Glyph => Kind switch { "video" => "\uE714", "audio" => "\uE8D6", "image" => "\uEB9F", "font" => "\uE8D2", _ => "\uE8A5" };
    public string? ProjectPreviewRevision => Data?["project_preview_revision"]?.ToString();
    public string CacheKey => cacheKey ??= $"{Data?["preview_identity"]?.ToString() ?? Path}\0{Data?["modified"]}\0{Size}\0{ProjectPreviewRevision}";
    public bool IsTrash
    {
        get => trash;
        set { trash = value; cacheKey = null; }
    }
    private GalleryPoster? poster;
    internal GalleryPoster? GalleryThumbnail
    {
        get => poster;
        set
        {
            if (ReferenceEquals(poster, value)) return;
            poster = value;
            Notify(nameof(Poster));
            if (hoverPoster == null) Notify(nameof(CardPoster));
        }
    }
    public BitmapSource? Poster => poster?.Image;
    public BitmapSource? CardPoster => hoverPoster ?? Poster;
    public string HoverTime => hoverTime;
    public bool ShowsHoverTime => hoverTime.Length > 0;
    public string CardName => Name;
    public string FavoriteGlyph => Favorite ? "\uE735" : "\uE734";
    public Visibility CardFavoriteVisibility => Loaded && !IsTrash ? Visibility.Visible : Visibility.Collapsed;
    public string CardContext => cardFields.GetValueOrDefault("tags") ? Tags : "";
    public string CardExtra => Join(
        DuplicateGroup,
        cardFields.GetValueOrDefault("size") && Loaded ? FormatSize(Size) : "",
        cardFields.GetValueOrDefault("dimensions") ? Dimensions(Metadata) : "",
        cardFields.GetValueOrDefault("duration") ? Duration(Metadata?["duration"]) : "");
    public Visibility CardNameVisibility => cardFields.GetValueOrDefault("name") ? Visibility.Visible : Visibility.Collapsed;
    public Visibility CardFormatVisibility => Loaded && TypeLabel.Length > 0 && cardFields.GetValueOrDefault("type")
        ? Visibility.Visible : Visibility.Collapsed;
    public bool ShowsCardContext => cardFields.GetValueOrDefault("tags");
    public bool ShowsCardExtra => Data?["duplicate_group"] != null || cardFields.GetValueOrDefault("size") ||
        cardFields.GetValueOrDefault("dimensions") || cardFields.GetValueOrDefault("duration");
    public bool SupportsMetadata => Kind is "image" or "video" or "audio" or "font" || TypeLabel is "PDF" or "AI" or "AIT" or "EPS" or "EPSF" or "PS" or "SVG" or "SVGZ" or "XPS" or "OXPS"
        or "AEP" or "AEPX" or "AET" or "PRPROJ" or "FLA" or "XFL" or "KRA" or "ORA" or "SKETCH" or "INDD" or "INDT" or "IDML" or "XD" or "FIG" or "XCF" or "CLIP"
        or "AF" or "AFDESIGN" or "AFPHOTO" or "AFPUB" or "PROCREATE" or "DXF" or "DWG" or "CDR" or "CDT" or "3MF"
        or "USD" or "USDA" or "USDC" or "USDZ";
    internal bool SupportsDocumentPages => !IsTrash && TypeLabel is "PDF" or "AI" or "AIT" or "INDD" or "INDT" or "IDML" or "SKETCH" or "XD" or "FIG" or "DXF" or "DWG" or "CDR" or "CDT" or "FLA" or "XFL";
    internal bool SupportsMeshPreview => !IsTrash && TypeLabel is "OBJ" or "STL" or "PLY" or "3MF" or "GLB" or "GLTF" or "FBX" or "USD" or "USDA" or "USDC" or "USDZ";
    internal bool SupportsDesignLayers => !IsTrash && TypeLabel is "PSD" or "PSB" or "PDD" or "PSDT" or "XCF" or "CLIP"
        or "AF" or "AFDESIGN" or "AFPHOTO" or "AFPUB" or "PROCREATE" or "KRA" or "ORA";
    internal bool SupportsAfterEffectsTimeline => !IsTrash && TypeLabel is "AEP" or "AET" or "AEPX";
    internal bool SupportsImageAnimation => !IsTrash && Kind == "image" && TypeLabel is "GIF" or "WEBP" or "PNG" or "APNG" or "AVIF" or "JXL";

    public void ConfigureCard(IReadOnlyDictionary<string, bool> fields, bool refresh = false)
    {
        if (!refresh && ReferenceEquals(cardFields, fields)) return;
        cardFields = fields;
        RefreshCardFields();
    }

    public void SetMetadata(JsonNode metadata)
    {
        Metadata = metadata;
        Notify(nameof(CardExtra));
    }

    public void SetHover(BitmapImage? frame, string time = "")
    {
        hoverPoster = frame;
        hoverTime = time;
        Notify(nameof(CardPoster));
        Notify(nameof(HoverTime));
        Notify(nameof(ShowsHoverTime));
    }

    private void RefreshCardFields()
    {
        Notify(nameof(CardName)); Notify(nameof(CardContext)); Notify(nameof(CardExtra));
        Notify(nameof(CardNameVisibility)); Notify(nameof(CardFormatVisibility)); Notify(nameof(ShowsCardContext)); Notify(nameof(ShowsCardExtra));
    }

    public static string Dimensions(JsonNode? metadata)
    {
        if (metadata?["page_width"] is { } width && metadata["page_height"] is { } height) return $"{width} × {height} pt";
        return metadata?["width"] is { } pixelsX && metadata["height"] is { } pixelsY ? $"{pixelsX} × {pixelsY}" : "";
    }

    public static string Duration(JsonNode? value, double fraction = 1) =>
        value is JsonValue number && number.TryGetValue<double>(out var seconds) && double.IsFinite(seconds) && seconds >= 0 && seconds < TimeSpan.MaxValue.TotalSeconds
            ? TimeSpan.FromSeconds(seconds * fraction).ToString(seconds * fraction >= 3600 ? @"h\:mm\:ss" : @"m\:ss") : "";

    internal static string DescribeMetadata(MediaAsset row, JsonNode? metadata)
    {
        var lines = new List<string>();
        var dimensions = Dimensions(metadata);
        if (dimensions.Length > 0)
        {
            var caption = metadata?["page_width"] == null ? "尺寸" : metadata["page_count"]?.GetValue<int>() is > 1 ? "首页尺寸" : "页面尺寸";
            lines.Add(caption + "   " + dimensions);
        }
        var duration = Duration(metadata?["duration"]);
        if (duration.Length > 0) lines.Add("时长   " + duration);
        if (metadata?["bit_depth"] is { } depth) lines.Add($"位深   {depth} 位／通道");
        if (metadata?["resolution_dpi"]?.GetValue<double>() is double dpi) lines.Add($"分辨率   {dpi:0.##} dpi");
        if (metadata?["color_mode"] is { } color) lines.Add("颜色模式   " + color);
        if (metadata?["animate_frame_rate"]?.GetValue<double>() is double frameRate)
            lines.Add($"帧率   {frameRate:0.##} fps");
        if (metadata?["animate_scene_count"] is { } scenes)
        {
            lines.Add($"场景   {scenes} 项");
            if (metadata["animate_scenes"] is JsonArray details)
                lines.AddRange(details.Select(scene => "  " + scene));
        }
        if (metadata?["blender_version"] is { } version) lines.Add("Blender 文件版本   " + version);
        if (metadata?["xcf_version"] is { } xcfVersion) lines.Add("XCF 文件版本   " + xcfVersion);
        if (metadata?["affinity_container_version"] is { } affinityVersion) lines.Add("Affinity 工程格式版本   " + affinityVersion);
        if (metadata?["mesh_vertices"]?.GetValue<int>() is int vertices) lines.Add($"网格顶点   {vertices:N0}");
        if (metadata?["mesh_triangles"]?.GetValue<int>() is int triangles) lines.Add($"三角面   {triangles:N0}");
        if (metadata?["project_compression"] is { } compression) lines.Add("工程压缩   " + compression);
        if (metadata?["preview_width"] is { } previewWidth && metadata["preview_height"] is { } previewHeight)
            lines.Add($"内嵌预览   {previewWidth} × {previewHeight}");
        if (metadata?["preview_page_count"]?.GetValue<int>() is 0)
            lines.Add("文件未保存页面预览");
        if (metadata?["illustrator_preview_kind"]?.ToString() is "embedded" &&
            metadata?["document_render_available"]?.GetValue<bool>() != true)
            lines.Add("逐画板查看需要 PDF 兼容数据。");
        else if (metadata?["illustrator_preview_kind"]?.ToString() is "missing")
            lines.Add("文件暂无可读取的作品缩略图");
        if (metadata?["composition_count"] is { } compositionCount)
        {
            var title = row.TypeLabel switch { "PRPROJ" or "FCPXML" => "序列", "DRP" => "时间线", _ => "合成" };
            lines.Add($"{title}   {compositionCount} 项");
            if (metadata["composition_names"] is JsonArray names)
                lines.AddRange(names.Select(name => "  " + name));
        }
        if (metadata?["source_count"] is { } sourceCount)
        {
            lines.Add($"引用素材   {sourceCount} 项");
            if (metadata["project_sources"] is JsonArray sources)
                lines.AddRange(sources.Select(source => "  " + source));
        }
        foreach (var (key, label) in new[] { ("codec", "编码"), ("font_family", "字体家族"), ("font_style", "字体样式"), ("font_glyphs", "字形数量"), ("page_count", "页数") })
            if (metadata?[key] is { } value) lines.Add(label + "   " + value);
        if (row.Data?["modified"] is { } modified && double.TryParse(modified.ToString(), out var timestamp) &&
            double.IsFinite(timestamp) && timestamp is >= -62135596800 and <= 253402300799)
            lines.Add("修改时间   " + DateTimeOffset.FromUnixTimeSeconds((long)timestamp).ToLocalTime().ToString("yyyy-MM-dd HH:mm"));
        return string.Join("\n", lines);
    }

    private static string Join(params string[] fields) => string.Join(" · ", fields.Where(text => text.Length > 0));
    public void Fill(JsonObject row)
    {
        Data = row;
        cacheKey = null;
        ForgetCachedPosterHint();
        if (row.TryGetPropertyValue("cached_poster", out var hint))
        {
            RememberCachedPosterHint(hint?.ToString());
            row.Remove("cached_poster");
        }
        if (MainWindow.SmokeLegacyCatalogApply)
        {
            foreach (var name in new[] { nameof(Loaded), nameof(Name), nameof(Kind), nameof(Tags), nameof(Favorite), nameof(Information), nameof(Glyph), nameof(TypeLabel), nameof(FavoriteGlyph), nameof(CardFavoriteVisibility) }) Notify(name);
            RefreshCardFields();
        }
        else
        {
            // 整行替换时一次性刷新绑定，收藏和标签等单独操作仍按属性通知。
            Notify(string.Empty);
        }
    }
    public object Identity => new { id = IsTrash ? (object)Identifier : Id, path = Path, root = Root, trash = IsTrash,
        project_preview_revision = ProjectPreviewRevision };
    public static string FormatSize(long size) => size >= 1L << 30 ? $"{size / (double)(1L << 30):0.0} GB" : size >= 1 << 20 ? $"{size / (double)(1 << 20):0.0} MB" : size >= 1024 ? $"{size / 1024.0:0.#} KB" : $"{size} B";
}

public sealed record FolderPin(string Source, string Folder)
{
    [System.Text.Json.Serialization.JsonIgnore]
    public string FullPath => Path.Combine(Source, Folder.Replace('/', Path.DirectorySeparatorChar));
}

public sealed record PinnedFolderRow(FolderPin Pin, string Name, string Status, bool CanOpen)
{
    public string FullPath => Pin.FullPath;
    public Visibility StatusVisibility => Status.Length == 0 ? Visibility.Collapsed : Visibility.Visible;
}

public sealed record SmartFolder(Guid Id, string Name, BrowseRoute Rule);

public sealed record AssetFilters(string Extensions = "", long? MinSize = null, long? MaxSize = null,
    DateOnly? ModifiedFrom = null, DateOnly? ModifiedThrough = null, string Colors = "",
    string Shape = "", int? MinWidth = null, int? MaxWidth = null, int? MinHeight = null, int? MaxHeight = null,
    string Rating = "")
{
    [System.Text.Json.Serialization.JsonIgnore]
    public bool IsActive => Extensions.Length > 0 || MinSize.HasValue || MaxSize.HasValue ||
        ModifiedFrom.HasValue || ModifiedThrough.HasValue || !string.IsNullOrEmpty(Colors) ||
        !string.IsNullOrEmpty(Shape) || MinWidth.HasValue || MaxWidth.HasValue || MinHeight.HasValue || MaxHeight.HasValue ||
        !string.IsNullOrEmpty(Rating);
}

public sealed record BrowseAnchor(long Id, string Path);

public sealed record BrowseRoute(string Mode = "all", string Source = "", string Folder = "", string Search = "", string Kind = "all", string Sort = "modified", bool Recursive = false)
{
    public int Top { get; init; }
    public BrowseAnchor? TopAnchor { get; init; }
    public string[] SelectedPaths { get; init; } = [];
    public string ActivePath { get; init; } = "";
    public string SelectedFolderPath { get; init; } = "";
    public double? FolderOffset { get; init; }
    public Guid? SmartFolderId { get; init; }
    public string? AssistantQuery { get; init; }
    public string SearchScope { get; init; } = "view";
    public string? SearchSort { get; init; }
    internal string ListingSort => SearchSort ?? Sort;
    public AssetFilters Filters { get; init; } = new();
    public bool SameQuery(BrowseRoute other) => Mode == other.Mode && Source == other.Source && Folder == other.Folder &&
        Search == other.Search && SearchScope == other.SearchScope && Kind == other.Kind && Sort == other.Sort &&
        SearchSort == other.SearchSort && Recursive == other.Recursive &&
        Filters == other.Filters && AssistantQuery == other.AssistantQuery;
    public bool SameView(BrowseRoute other) => SmartFolderId == other.SmartFolderId && SameQuery(other);
    public BrowseRoute RemapSelection(IReadOnlyDictionary<string, string> paths) => this with
    {
        ActivePath = paths.GetValueOrDefault(ActivePath, ActivePath),
        TopAnchor = TopAnchor is { } anchor && paths.TryGetValue(anchor.Path, out var target)
            ? anchor with { Path = target } : TopAnchor,
        SelectedPaths = SelectedPaths.Select(path => paths.GetValueOrDefault(path, path)).ToArray()
    };
}

public sealed class BrowseHistory
{
    private readonly List<BrowseRoute> routes = [];
    private int position = -1;
    public bool CanBack => position > 0;
    public bool CanForward => position + 1 < routes.Count;
    public void Remember(BrowseRoute route) { if (position >= 0) routes[position] = route; }
    public IEnumerable<string> AssetPaths() => routes.SelectMany(route =>
        route.TopAnchor is { } anchor ? route.SelectedPaths.Append(anchor.Path) : route.SelectedPaths);
    public void RemapSelection(IReadOnlyDictionary<string, string> paths) => RemapRoutes(route => route.RemapSelection(paths));
    public void RemapRoutes(Func<BrowseRoute, BrowseRoute> map)
    {
        for (var index = 0; index < routes.Count; index++) routes[index] = map(routes[index]);
    }
    public void Visit(BrowseRoute route)
    {
        if (position >= 0 && routes[position].SameView(route)) return;
        if (CanForward) routes.RemoveRange(position + 1, routes.Count - position - 1);
        routes.Add(route);
        if (routes.Count > 32) routes.RemoveAt(0);
        position = routes.Count - 1;
    }
    public BrowseRoute? Travel(int delta)
    {
        var next = position + delta;
        if (next < 0 || next >= routes.Count) return null;
        position = next; return routes[position];
    }
}

// WinUI 根据 IList.Count 虚拟化，只保留八段记录；不会为整个素材库创建视图模型。
public sealed class CatalogCollection(LibraryService service, Dictionary<string, string> query, DispatcherQueue dispatcher, Func<int> viewport) : IList, INotifyCollectionChanged
{
    public const int Chunk = 160;
    private readonly Dictionary<int, MediaAsset> rows = [];
    private readonly HashSet<int> loading = [];
    private readonly HashSet<int> queuedPages = [];
    private readonly LinkedList<int> pages = [];
    public event NotifyCollectionChangedEventHandler? CollectionChanged;
    public event Action<int, int>? PageLoaded;
    public event Action<Exception>? Failed;
    internal Action<long, long>? PageApplied { get; set; }
    public int Count { get; private set; }
    public long TotalSize { get; private set; }
    public bool Cancelled { get; set; }
    public Dictionary<string, string> Query { get; } = query;
    public int CachedCount => rows.Count;
    public MediaAsset Row(int index)
    {
        if (!rows.TryGetValue(index, out var row)) rows[index] = row = new(index);
        return row;
    }
    public IEnumerable<MediaAsset> LoadedRows => rows.Values.Where(row => row.Loaded);
    public MediaAsset? LoadedAt(int index) => rows.TryGetValue(index, out var row) && row.Loaded ? row : null;

    public async Task<IReadOnlyList<MediaAsset>> ReadPositionsAsync(IEnumerable<int> positions, CancellationToken cancellation)
    {
        var result = new List<MediaAsset>();
        foreach (var group in positions.Distinct().Order().GroupBy(index => index / Chunk))
        {
            cancellation.ThrowIfCancellationRequested();
            if (Cancelled) throw new OperationCanceledException();
            var indices = group.ToArray();
            if (indices[0] < 0 || indices[^1] >= Count) throw new ArgumentOutOfRangeException(nameof(positions));
            var cached = indices.Select(LoadedAt).ToArray();
            if (cached.All(row => row != null))
            {
                result.AddRange(cached.Select(row => row!));
                continue;
            }

            // 批量选择读取缺页，但不挤掉浏览视口的索引缓存。
            var first = indices[0];
            var limit = indices[^1] - first + 1;
            var parameters = new Dictionary<string, string>(Query) { ["offset"] = first.ToString(), ["limit"] = limit.ToString() };
            var page = await service.CallAsync("items", parameters, cancellation);
            var files = page["files"]!.AsArray();
            if (files.Count != limit) throw new ServiceException("素材范围已变化，请重新选择。", 409);
            foreach (var index in indices)
            {
                if (LoadedAt(index) is { } row) result.Add(row);
                else
                {
                    var asset = new MediaAsset(index);
                    asset.Fill((JsonObject)files[index - first]!.DeepClone());
                    result.Add(asset);
                }
            }
        }
        return result;
    }
    public void Initialize(JsonNode page)
    {
        Count = page["total"]!.GetValue<int>(); TotalSize = page["size"]?.GetValue<long>() ?? 0;
        Apply(page);
        CollectionChanged?.Invoke(this, new(NotifyCollectionChangedAction.Reset));
    }
    private void Apply(JsonNode page)
    {
        var report = PageApplied;
        var started = report == null ? 0 : Stopwatch.GetTimestamp();
        var allocated = report == null ? 0 : GC.GetAllocatedBytesForCurrentThread();
        var offset = page["offset"]!.GetValue<int>();
        var files = page["files"]!.AsArray();
        var count = files.Count;
        if (MainWindow.SmokeLegacyCatalogApply)
        {
            for (var i = 0; i < count; i++) Row(offset + i).Fill((JsonObject)files[i]!.DeepClone());
        }
        else
        {
            // 分页响应由这里消费。摘出素材记录后只保留模型所需的 JSON 对象。
            var incoming = files.Select(file => (JsonObject)file!).ToArray();
            files.Clear();
            for (var i = 0; i < count; i++) Row(offset + i).Fill(incoming[i]);
        }
        pages.Remove(offset); pages.AddLast(offset);
        while (pages.Count > 8)
        {
            // 快速跳转时旧页可能晚于当前页返回，优先回收离当前视口较远的段。
            var current = viewport() / Chunk * Chunk;
            var expired = pages.First(offset => Math.Abs(offset - current) > Chunk);
            pages.Remove(expired);
            foreach (var index in rows.Keys.Where(key => key >= expired && key < expired + Chunk).ToArray()) rows.Remove(index);
        }
        PageLoaded?.Invoke(offset, count);
        if (report != null) report(started, GC.GetAllocatedBytesForCurrentThread() - allocated);
    }
    internal static Task<JsonNode> ReadPageWithPosterKeysAsync(LibraryService service, Dictionary<string, string> query)
    {
        var parameters = query.ToDictionary(entry => entry.Key, entry => (object)entry.Value);
        parameters["poster_keys"] = true;
        return service.CallAsync("items", parameters);
    }

    public async Task EnsureAsync(int index)
    {
        if (Cancelled || index < 0 || index >= Count || rows.TryGetValue(index, out var known) && known.Loaded) return;
        var offset = index / Chunk * Chunk;
        if (pages.Contains(offset) || !loading.Add(offset)) return;
        try
        {
            var parameters = new Dictionary<string, string>(Query) { ["offset"] = offset.ToString(), ["limit"] = Chunk.ToString() };
            var page = await ReadPageWithPosterKeysAsync(service, parameters);
            if (!Cancelled) Apply(page);
        }
        catch (Exception error) { if (!Cancelled) Failed?.Invoke(error); }
        finally { loading.Remove(offset); }
    }
    public object? this[int index]
    {
        get
        {
            var row = Row(index);
            var offset = index / Chunk * Chunk;
            // 网格在一轮布局中会访问许多同页索引，只需提交一次分页读取。
            if (!row.Loaded && !Cancelled && !loading.Contains(offset) && queuedPages.Add(offset))
            {
                if (!dispatcher.TryEnqueue(() =>
                {
                    queuedPages.Remove(offset);
                    _ = EnsureAsync(offset);
                })) queuedPages.Remove(offset);
            }
            return row;
        }
        set => throw new NotSupportedException();
    }
    public bool IsFixedSize => true;
    public bool IsReadOnly => true;
    public bool IsSynchronized => false;
    public object SyncRoot => this;
    public int IndexOf(object? value) => value is MediaAsset row && row.Index >= 0 && row.Index < Count ? row.Index : -1;
    public bool Contains(object? value) => IndexOf(value) >= 0;
    public void CopyTo(Array array, int index) { for (var i = 0; i < Count; i++) array.SetValue(this[i], index + i); }
    public IEnumerator GetEnumerator() { for (var i = 0; i < Count; i++) yield return this[i]; }
    public int Add(object? value) => throw new NotSupportedException();
    public void Clear() => throw new NotSupportedException();
    public void Insert(int index, object? value) => throw new NotSupportedException();
    public void Remove(object? value) => throw new NotSupportedException();
    public void RemoveAt(int index) => throw new NotSupportedException();
}

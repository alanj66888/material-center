using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private sealed record SourceWatchScope(string Source, string Folder, bool Recursive);

    private sealed record RenameNotice(string Old, string New);
    private sealed record SourceChanges(KeyValuePair<string, bool>[] Entries, RenameNotice[] Renames, bool Missed);

    private sealed class SourceWatch : IDisposable
    {
        private readonly FileSystemWatcher watcher;
        private readonly object gate = new();
        private readonly Dictionary<string, bool> pending = new(StringComparer.Ordinal);
        private readonly List<RenameNotice> pendingRenames = [];
        private readonly bool recursive;
        private string activeFolder;
        private string[] navigationFolders;
        private HashSet<string> previewFiles = new(StringComparer.OrdinalIgnoreCase);
        private long firstChange, lastChange;
        private bool missedEvents;

        public SourceWatch(SourceWatchScope scope, string[] navigationFolders)
        {
            activeFolder = scope.Folder;
            recursive = scope.Recursive;
            this.navigationFolders = navigationFolders;
            // 从库根接收通知，避免打开正在浏览的子目录句柄而妨碍上级目录改名。
            watcher = new FileSystemWatcher(scope.Source)
            {
                IncludeSubdirectories = true,
                NotifyFilter = NotifyFilters.FileName | NotifyFilters.DirectoryName | NotifyFilters.LastWrite | NotifyFilters.Size,
                InternalBufferSize = 32 * 1024
            };
            watcher.Created += (_, args) => Record(args.Name, true);
            watcher.Deleted += (_, args) => Record(args.Name, true);
            watcher.Changed += (_, args) => Record(args.Name, false);
            watcher.Renamed += (_, args) => RecordRename(args.OldName, args.Name);
            watcher.Error += (_, _) => MarkMissed();
            try { watcher.EnableRaisingEvents = true; }
            catch { watcher.Dispose(); throw; }
        }

        private static string? VisibleName(string? name)
        {
            if (string.IsNullOrEmpty(name)) return null;
            var relative = name.Replace('\\', '/');
            return relative.StartsWith('.') || relative.Contains("/.", StringComparison.Ordinal) ? null : relative;
        }

        private bool IsRelevant(string path, bool includeAncestors)
        {
            if (previewFiles.Contains(path) || (includeAncestors && previewFiles.Any(file => IsInFolder(file, path))))
                return true;
            if (activeFolder.Length == 0) return recursive || !path.Contains('/');
            if (includeAncestors && IsInFolder(activeFolder, path)) return true;
            return path.Length > activeFolder.Length && path[activeFolder.Length] == '/' &&
                path.StartsWith(activeFolder, StringComparison.OrdinalIgnoreCase) &&
                (recursive || !path.AsSpan(activeFolder.Length + 1).Contains('/'));
        }

        private void Record(string? name, bool tree)
        {
            if (VisibleName(name) is { } path)
                lock (gate)
                    if (IsRelevant(path, tree)) Add(path, tree);
        }

        private void RecordRename(string? oldName, string? newName)
        {
            var oldPath = VisibleName(oldName);
            var newPath = VisibleName(newName);
            lock (gate)
            {
                var movesShortcut = oldPath != null && navigationFolders.Any(folder => IsInFolder(folder, oldPath));
                if ((oldPath == null || !IsRelevant(oldPath, true)) &&
                    (newPath == null || !IsRelevant(newPath, true)) && !movesShortcut) return;
                if (oldPath != null) Add(oldPath, true);
                if (newPath != null) Add(newPath, true);
                if (missedEvents || oldPath == null || newPath == null || oldPath == newPath) return;
                if (pendingRenames.Count == 256) missedEvents = true;
                else pendingRenames.Add(new(oldPath, newPath));
                if (IsInFolder(activeFolder, oldPath)) activeFolder = newPath + activeFolder[oldPath.Length..];
                if (movesShortcut)
                    for (var index = 0; index < navigationFolders.Length; index++)
                        if (IsInFolder(navigationFolders[index], oldPath))
                            navigationFolders[index] = newPath + navigationFolders[index][oldPath.Length..];
            }
        }

        private void Add(string path, bool tree)
        {
            if (missedEvents) return;
            if (pending.Count >= 256 && !pending.ContainsKey(path))
            {
                missedEvents = true;
                return;
            }
            lastChange = Environment.TickCount64;
            if (pending.Count == 0) firstChange = lastChange;
            pending[path] = tree || pending.GetValueOrDefault(path);
        }

        public SourceChanges Read()
        {
            lock (gate)
            {
                var now = Environment.TickCount64;
                if (!missedEvents && now - lastChange < 300 && now - firstChange < 1200) return new([], [], false);
                var result = new SourceChanges(pending.ToArray(), missedEvents ? [] : pendingRenames.ToArray(), missedEvents);
                pending.Clear();
                pendingRenames.Clear();
                return result;
            }
        }

        public void Retry(SourceChanges changes)
        {
            lock (gate)
            {
                foreach (var (path, tree) in changes.Entries) Add(path, tree);
                if (missedEvents || pendingRenames.Count + changes.Renames.Length > 256) missedEvents = true;
                else pendingRenames.InsertRange(0, changes.Renames);
            }
        }

        public bool FollowsFolder(string folder)
        {
            lock (gate) return activeFolder == folder;
        }

        public void WatchNavigationFolders(string[] folders)
        {
            lock (gate) navigationFolders = folders;
        }

        public void WatchPreviewFiles(IEnumerable<string> paths)
        {
            lock (gate) previewFiles = new(paths, StringComparer.OrdinalIgnoreCase);
        }

        public void MarkMissed()
        {
            lock (gate) missedEvents = true;
        }

        public void Dispose() => watcher.Dispose();
    }

    private readonly DispatcherTimer sourceWatchTimer = new() { Interval = TimeSpan.FromMilliseconds(250) };
    private SourceWatchScope? watchedScope;
    private SourceWatch? sourceWatch;
    private bool sourceWatchReading, sourceWatchNotice, publishingWatchedRenames;
    private long retrySourceWatchAt;
    private bool checkingActiveRoot;
    private long nextRootCheck;
    private string checkedRoot = "";
    private readonly Dictionary<SourceWatchScope, (long Due, int Failures)> recoveryRetryAt = [];
    private SourceWatchScope? recoveringSource;
    private (long Asset, string[] Paths) learnedPreviewPaths = (0, []);

    private static bool IsInFolder(string path, string folder) =>
        path.Equals(folder, StringComparison.OrdinalIgnoreCase) ||
        (path.Length > folder.Length && path[folder.Length] == '/' &&
            path.StartsWith(folder, StringComparison.OrdinalIgnoreCase));

    private SourceWatchScope? CurrentSourceWatchScope() =>
        route.Mode == "folder" && CurrentRoot?["available"]?.GetValue<bool>() == true
            ? new(route.Source, route.Folder, route.Recursive)
            : null;

    private bool IsCurrentRecovery(SourceWatchScope scope) =>
        CurrentSourceWatchScope() is { } current && current.Source == scope.Source && current.Folder == scope.Folder;

    private string[] NavigationFoldersToWatch(string source) => folderPins.Where(pin => pin.Source == source).Select(pin => pin.Folder)
        .Concat(smartFolders.Where(folder => folder.Rule.Mode == "folder" && folder.Rule.Source == source)
            .Select(folder => folder.Rule.Folder))
        .Where(folder => folder.Length > 0).Distinct(StringComparer.OrdinalIgnoreCase).ToArray();

    private void UpdateWatchNavigationFolders()
    {
        if (sourceWatch is { } watch && watchedScope is { } scope)
            watch.WatchNavigationFolders(NavigationFoldersToWatch(scope.Source));
    }

    private void UpdateWatchedPreviewFiles()
    {
        if (sourceWatch is not { } watch) return;
        if (selected is not { IsTrash: false, TypeLabel: "FBX" or "GLTF" or "IDML" } row ||
            CurrentRoot?["id"]?.GetValue<long>() != row.Root)
        {
            watch.WatchPreviewFiles([]);
            return;
        }
        var key = row.TypeLabel switch
        {
            "FBX" => "fbx_texture_watch",
            "IDML" => "idml_resource_watch",
            _ => "gltf_resource_watch"
        };
        if (row.Data?[key] is JsonObject resources)
            watch.WatchPreviewFiles(resources.Select(item => item.Key));
        else
            watch.WatchPreviewFiles(learnedPreviewPaths.Asset == row.Id ? learnedPreviewPaths.Paths : []);
    }

    private void RestoreSourceRecovery(JsonNode workspace)
    {
        if (workspace["pending_source_recovery"] is not JsonArray pending) return;
        foreach (var item in pending.OfType<JsonObject>())
        {
            if (item["Source"] is JsonValue source && source.TryGetValue<string>(out var path) &&
                !string.IsNullOrEmpty(path) && item["Folder"] is JsonValue relative && relative.TryGetValue<string>(out var folder) &&
                folder != null && item["Recursive"] is JsonValue mode && mode.TryGetValue<bool>(out var recursive))
                QueueSourceRecovery(new(path, folder, recursive), persist: false);
        }
    }

    private void QueueSourceRecovery(SourceWatchScope scope, bool persist = true)
    {
        // 浏览范围可以随时改，已记录的递归补查仍覆盖直属目录。
        if (!scope.Recursive && recoveryRetryAt.ContainsKey(scope with { Recursive = true })) return;
        var replacedShallow = scope.Recursive && recoveryRetryAt.Remove(scope with { Recursive = false });
        var added = recoveryRetryAt.TryAdd(scope, (0, 0));
        if (persist && (added || replacedShallow)) _ = PersistAsync();
    }

    private Task PollSourceAsync()
    {
        _ = CheckActiveRootAsync();
        return ReadSourceChangesAsync();
    }

    private async Task CheckActiveRootAsync()
    {
        if (checkingActiveRoot || stopped || service == null || catalog == null) return;
        var root = CurrentRoot;
        var id = root?["id"]?.GetValue<long>();
        var path = root?["path"]?.ToString() ?? "";
        var now = Environment.TickCount64;
        if (checkedRoot == path && (path.Length == 0 || now < nextRootCheck)) return;
        checkedRoot = path;
        nextRootCheck = now + 500;
        checkingActiveRoot = true;
        try
        {
            var result = await service.CallAsync("active-root-health", new { id, path }, closing.Token);
            if (id.HasValue && !stopped && route.Source == path &&
                CurrentRoot?["id"]?.GetValue<long>() == id &&
                result["available"]?.GetValue<bool>() != CurrentRoot?["available"]?.GetValue<bool>())
            {
                await CheckCatalogAsync();
                if (CurrentSourceWatchScope() != null) _ = ReadSourceChangesAsync();
            }
        }
        catch (Exception error) when (error is IOException or ServiceException or OperationCanceledException) { }
        finally { checkingActiveRoot = false; }
    }

    private async Task ReadSourceChangesAsync()
    {
        if (sourceWatchReading || service == null || stopped || loading) return;
        var scope = CurrentSourceWatchScope();
        if (scope == null && route.Mode == "folder" && CurrentRoot?["available"]?.GetValue<bool>() == false)
            QueueSourceRecovery(new(route.Source, route.Folder, route.Recursive));
        if (scope != watchedScope)
        {
            sourceWatch?.Dispose();
            sourceWatch = null;
            watchedScope = scope;
            retrySourceWatchAt = 0;
            sourceWatchNotice = false;
            if (scope != null)
            {
                var pending = PendingSourceCheck(scope);
                if (recoveryRetryAt.ContainsKey(pending)) recoveryRetryAt[pending] = (0, 0);
            }
        }
        if (scope == null) return;
        sourceWatchReading = true;
        try
        {
            if (sourceWatch == null && Environment.TickCount64 >= retrySourceWatchAt)
            {
                try
                {
                    var shortcuts = NavigationFoldersToWatch(scope.Source);
                    App.RecordStartupStage("source_watch_opening");
                    var opened = await Task.Run(() => new SourceWatch(scope, shortcuts));
                    App.RecordStartupStage("source_watch_opened");
                    if (stopped || scope != CurrentSourceWatchScope())
                    {
                        opened.Dispose();
                        return;
                    }
                    else
                    {
                        sourceWatch = opened;
                        UpdateWatchNavigationFolders();
                        UpdateWatchedPreviewFiles();
                    }
                }
                catch (Exception error) when (error is IOException or ArgumentException or UnauthorizedAccessException)
                {
                    retrySourceWatchAt = Environment.TickCount64 + 15000;
                    if (!stopped && scope == CurrentSourceWatchScope())
                        SourceWatchWarning("当前文件夹暂时无法接收文件变更通知，可按 F5 刷新。");
                }
            }
            var pendingCheck = PendingSourceCheck(scope);
            if (recoveryRetryAt.TryGetValue(pendingCheck, out var retry))
            {
                if (recoveringSource == null && !scanning && Environment.TickCount64 >= retry.Due)
                {
                    recoveringSource = pendingCheck;
                    _ = RecoverSourceIndexAsync(pendingCheck);
                }
                return;
            }
            if (sourceWatch == null || Environment.TickCount64 < retrySourceWatchAt) return;
            if (scanning || tagOperationRunning || drafts.Values.Any(draft => draft.Saving)) return;
            var active = sourceWatch;
            var changes = active.Read();
            if (changes.Missed)
            {
                active.Dispose();
                sourceWatch = null;
                QueueSourceRecovery(scope);
                StatusText.Text = "文件通知中断 · 准备后台补查";
                return;
            }
            if (changes.Entries.Length == 0) return;
            try
            {
                publishingWatchedRenames = changes.Renames.Length > 0;
                if (publishingWatchedRenames && catalogRefresh is { IsCompleted: false } reading)
                    await reading;
                if (stopped || scope != CurrentSourceWatchScope()) return;
                var tracked = publishingWatchedRenames ? TrackedAssetPaths() : [];
                var result = await service.CallAsync("source-changes", new
                {
                    source = scope.Source,
                    entries = changes.Entries.Select(entry => new { path = entry.Key, tree = entry.Value }).ToArray(),
                    renames = changes.Renames.Select(pair => new { old = pair.Old, @new = pair.New }).ToArray(),
                    tracked
                });
                if (stopped) return;
                var paths = result["renamed"] as JsonObject;
                var folderChanges = result["renamed_folders"] as JsonObject;
                if (paths is { Count: > 0 } || folderChanges is { Count: > 0 })
                {
                    var state = CaptureRoute();
                    if (paths is { Count: > 0 }) state = RemapAssetPaths(state, paths);
                    if (folderChanges is { Count: > 0 })
                    {
                        state = RemapWatchedFolders(scope.Source, state, folderChanges);
                        if (ReferenceEquals(active, sourceWatch) && CurrentSourceWatchScope() is { } next &&
                            next.Source == scope.Source && next.Recursive == scope.Recursive && active.FollowsFolder(next.Folder))
                            watchedScope = next;
                    }
                    await ReloadAsync(state);
                }
                else if (scope == CurrentSourceWatchScope())
                {
                    if (result["busy"]?.GetValue<bool>() == true) sourceWatch?.Retry(changes);
                    publishingWatchedRenames = false;
                    if (result["changed"]?.GetValue<bool>() == true) await CheckCatalogAsync();
                }
            }
            catch (Exception error) when (error is IOException or OperationCanceledException or ServiceException)
            {
                if (stopped || scope != CurrentSourceWatchScope()) return;
                sourceWatch?.Retry(changes);
                retrySourceWatchAt = Environment.TickCount64 + 3000;
                SourceWatchWarning("文件变化暂时无法读取，客户端会自动重试。");
            }
        }
        finally { sourceWatchReading = publishingWatchedRenames = false; }
    }

    private string[] TrackedAssetPaths() =>
        chosen.Keys.Concat(drafts.Keys.SelectMany(key => key.Split('\n')).Select(DraftPath))
            .Concat(collection?.LoadedAt(VisibleIndex) is { IsTrash: false } first ? [first.Path] : Array.Empty<string>())
            .Concat(libraryTabRoutes.SelectMany(tab => tab.TopAnchor is { } anchor
                ? tab.SelectedPaths.Prepend(anchor.Path) : tab.SelectedPaths))
            .Concat(history.AssetPaths()).Distinct(StringComparer.Ordinal).Take(10000).ToArray();

    private BrowseRoute RemapAssetPaths(BrowseRoute state, JsonObject paths)
    {
        var renamed = paths.ToDictionary(pair => pair.Key, pair => pair.Value!.GetValue<string>(), StringComparer.Ordinal);
        MoveTagDrafts(renamed);
        history.RemapSelection(renamed);
        RemapLibraryTabs(tab => tab.RemapSelection(renamed));
        return state.RemapSelection(renamed);
    }

    private SourceWatchScope PendingSourceCheck(SourceWatchScope scope)
    {
        var recursive = scope with { Recursive = true };
        return recoveryRetryAt.ContainsKey(recursive) ? recursive : scope with { Recursive = false };
    }

    private async Task RecoverSourceIndexAsync(SourceWatchScope scope)
    {
        try
        {
            App.RecordStartupStage("source_recovery_started");
            await ScanPathAsync(scope.Source, "正在后台补查目录", scope.Folder, recovery: scope);
            recoveryRetryAt.Remove(scope);
            if (scope.Recursive) recoveryRetryAt.Remove(scope with { Recursive = false });
            if (stopped) return;
            await CheckCatalogAsync();
            _ = PersistAsync();
            if (!stopped && IsCurrentRecovery(scope)) StatusText.Text = "目录变动已补查";
            App.RecordStartupStage("source_recovery_applied");
        }
        catch (OperationCanceledException) when (stopped) { }
        catch (Exception error) when (error is IOException or ServiceException or OperationCanceledException)
        {
            if (stopped || !recoveryRetryAt.TryGetValue(scope, out var retry)) return;
            var failures = Math.Min(retry.Failures + 1, 5);
            recoveryRetryAt[scope] = (Environment.TickCount64 + Math.Min(60000, 2500L << failures), failures);
            if (IsCurrentRecovery(scope)) StatusText.Text = "暂时无法补查 · 将自动重试";
        }
        finally { recoveringSource = null; }
    }

    private BrowseRoute RemapWatchedFolders(string source, BrowseRoute current, JsonObject changes)
    {
        var mapped = changes.OrderByDescending(pair => pair.Key.Length).ToArray();

        string RebaseFolder(string folder)
        {
            foreach (var (previous, value) in mapped)
                if (IsInFolder(folder, previous)) return value!.GetValue<string>() + folder[previous.Length..];
            return folder;
        }

        BrowseRoute RebaseRoute(BrowseRoute value)
        {
            if (value.Mode != "folder" || value.Source != source) return value;
            var selectedPath = value.SelectedFolderPath;
            if (selectedPath.Length > 0)
            {
                var relative = Path.GetRelativePath(source, selectedPath).Replace('\\', '/');
                var next = RebaseFolder(relative);
                if (next != relative) selectedPath = Path.Combine(source, next.Replace('/', Path.DirectorySeparatorChar));
            }
            return value with { Folder = RebaseFolder(value.Folder), SelectedFolderPath = selectedPath };
        }

        var pins = folderPins.Select(pin => pin.Source == source ? pin with { Folder = RebaseFolder(pin.Folder) } : pin)
            .Distinct().ToArray();
        folderPins.Clear();
        folderPins.AddRange(pins);
        for (var index = 0; index < smartFolders.Count; index++)
        {
            var folder = smartFolders[index];
            smartFolders[index] = folder with { Rule = RebaseRoute(folder.Rule) };
        }
        var prefix = source + "\0";
        foreach (var key in expanded.Where(key => key.StartsWith(prefix, StringComparison.Ordinal)).ToArray())
        {
            var next = prefix + RebaseFolder(key[prefix.Length..]);
            if (key == next) continue;
            expanded.Remove(key);
            expanded.Add(next);
        }
        history.RemapRoutes(RebaseRoute);
        RemapLibraryTabs(RebaseRoute);
        route = RebaseRoute(route);
        return RebaseRoute(current);
    }

    private void SourceWatchWarning(string text)
    {
        if (sourceWatchNotice) return;
        sourceWatchNotice = true;
        ShowNotice(text, InfoBarSeverity.Informational);
    }
}

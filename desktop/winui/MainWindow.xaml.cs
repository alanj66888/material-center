using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Controls.Primitives;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Windowing;
using Windows.ApplicationModel.DataTransfer;
using Windows.Storage;
using Microsoft.Windows.Storage.Pickers;
using Windows.System;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow : Window
{
    private readonly DispatcherTimer searchDelay = new() { Interval = TimeSpan.FromMilliseconds(180) };
    private readonly DispatcherTimer refreshTimer = new() { Interval = TimeSpan.FromSeconds(3) };
    private readonly DispatcherTimer deferredCatalogTimer = new() { Interval = TimeSpan.FromMilliseconds(400) };
    private long lastAssetScroll;
    private Task? catalogRefresh;
    private bool scanning, scanInFlight, scanTracksPaths;
    private bool pickingFolder;
    private bool retryingLibrary;
    private ContentDialog? folderPathDialog;
    private ShellFolderDrop? shellDrop;
    private int shellDropStatus;
    private bool startupStarted, shutdownStarted, allowClose;
    private Task<LibraryService>? serviceLaunch;
    private static bool StartupBenchmark => Option("--smoke-result") != null && Option("--smoke-mode") == "startup-benchmark";
    internal static string? Option(string name)
    {
        var args = Environment.GetCommandLineArgs(); var index = Array.IndexOf(args, name);
        return index >= 0 && index + 1 < args.Length ? args[index + 1] : null;
    }
    private static LibraryService LaunchLibraryService()
    {
        var directory = Option("--data-dir");
        if (directory == null && Option("--smoke-result") != null)
            throw new ArgumentException("自动测试必须指定隔离数据目录。");
        directory ??= Environment.GetEnvironmentVariable("SUCAIYU_DATA_DIR") ??
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData), "素材屿");
        var opened = StartupBenchmark ? StartServiceForSmoke(directory) : new LibraryService(directory);
        App.RecordStartupStage("service_process_created");
        return opened;
    }

    public MainWindow()
    {
        // 本机服务与 XAML 一起启动，窗口关闭时仍由同一处回收服务进程。
        if (!(StartupBenchmark && Option("--smoke-service-launch") == "synchronous"))
            serviceLaunch = Task.Run(LaunchLibraryService);
        App.RecordStartupStage("window_xaml_begin");
        InitializeComponent();
        App.RecordStartupStage("window_xaml_end");
        Title = "素材中心";
        SystemBackdrop = new MicaBackdrop();
        WindowSizing.Resize(this, new Windows.Graphics.SizeInt32(1360, 880));
        ExtendsContentIntoTitleBar = true;
        SetTitleBar(TitleBar);
        if (AppWindowTitleBar.IsCustomizationSupported())
        {
            void MatchCaptionTheme() => AppWindow.TitleBar.PreferredTheme = RootGrid.ActualTheme == ElementTheme.Dark
                ? TitleBarTheme.Dark : TitleBarTheme.Light;
            MatchCaptionTheme();
            RootGrid.ActualThemeChanged += (_, _) => MatchCaptionTheme();
        }
        App.RecordStartupStage("window_chrome_ready");
        InitializeGalleryControls();
        InitializeSelectionControls();
        App.RecordStartupStage("window_controls_ready");
        searchDelay.Tick += async (_, _) => { searchDelay.Stop(); if (!searchComposing) await ChangeSearchAsync(); };
        tagDraftSaveTimer.Tick += async (_, _) => { tagDraftSaveTimer.Stop(); await PersistAsync(); };
        refreshTimer.Tick += async (_, _) => await CheckCatalogAsync();
        deferredCatalogTimer.Tick += async (_, _) =>
        {
            deferredCatalogTimer.Stop();
            await CheckCatalogAsync();
        };
        sourceWatchTimer.Tick += async (_, _) => await PollSourceAsync();
        AppWindow.Closing += OnClosing;
        AddShortcut(VirtualKey.F, VirtualKeyModifiers.Control, FocusSearch);
        AddShortcut(VirtualKey.K, VirtualKeyModifiers.Control, FocusSearch);
        AddShortcut(VirtualKey.F, VirtualKeyModifiers.Control | VirtualKeyModifiers.Shift, () => FolderSearch.Focus(FocusState.Keyboard));
        AddShortcut(VirtualKey.Left, VirtualKeyModifiers.Menu, () => GoBack(this, new RoutedEventArgs()));
        AddShortcut(VirtualKey.Right, VirtualKeyModifiers.Menu, () => GoForward(this, new RoutedEventArgs()));
        AddShortcut(VirtualKey.Up, VirtualKeyModifiers.Menu, () => GoUp(this, new RoutedEventArgs()));
        AddShortcut(VirtualKey.F5, VirtualKeyModifiers.None, () => _ = RefreshCurrentViewAsync());
        AddShortcut(VirtualKey.F2, VirtualKeyModifiers.None, () => { if (!EditingText()) _ = RenameSelectedAsync(); });
        AddShortcut(VirtualKey.F11, VirtualKeyModifiers.None, () =>
        {
            if (PlayerElement is { Visibility: Visibility.Visible, IsHitTestVisible: true } player)
                player.IsFullWindow = !player.IsFullWindow;
        });
        AddShortcut(VirtualKey.Escape, VirtualKeyModifiers.None, () => { if (PlayerElement is { } player) player.IsFullWindow = false; });
        AddShortcut(VirtualKey.Delete, VirtualKeyModifiers.None, () => { if (!EditingText()) _ = RecycleAsync(); });
        AddShortcut(VirtualKey.O, VirtualKeyModifiers.Control, () => _ = PickFolderAsync());
        AddShortcut(VirtualKey.L, VirtualKeyModifiers.Control | VirtualKeyModifiers.Shift, () =>
        {
            ListModeButton.IsChecked = ListModeButton.IsChecked != true;
            ToggleView(this, new RoutedEventArgs());
        });
        AddShortcut(VirtualKey.R, VirtualKeyModifiers.Control | VirtualKeyModifiers.Shift, () => _ = OpenAssetAsync("reveal"));
        AddShortcut(VirtualKey.T, VirtualKeyModifiers.Control, FocusTagEditor);
        AddShortcut(VirtualKey.D, VirtualKeyModifiers.Control, ToggleSelectedFavorite);
        AddShortcut(VirtualKey.C, VirtualKeyModifiers.Control, () => _ = CopyOriginalFilesAsync(chosen.Values.ToArray()));
        AddShortcut(VirtualKey.C, VirtualKeyModifiers.Control | VirtualKeyModifiers.Shift, CopySelectedPaths);
        AddShortcut(VirtualKey.Tab, VirtualKeyModifiers.Control, () => _ = CycleLibraryTabAsync(1));
        AddShortcut(VirtualKey.Tab, VirtualKeyModifiers.Control | VirtualKeyModifiers.Shift, () => _ = CycleLibraryTabAsync(-1));
        AddShortcut(VirtualKey.W, VirtualKeyModifiers.Control, () => _ = CloseLibraryTabAsync(route.Source));
    }

    private bool EditingText() => FocusManager.GetFocusedElement(RootGrid.XamlRoot) is TextBox or AutoSuggestBox;
    private void AddShortcut(VirtualKey key, VirtualKeyModifiers modifiers, Action action)
    {
        var shortcut = new KeyboardAccelerator { Key = key, Modifiers = modifiers };
        shortcut.Invoked += (_, args) =>
        {
            if ((key == VirtualKey.Delete ||
                key == VirtualKey.C && modifiers == VirtualKeyModifiers.Control) && EditingText()) return;
            if (key == VirtualKey.Escape && PlayerElement?.IsFullWindow != true) return;
            action(); args.Handled = true;
        };
        RootGrid.KeyboardAccelerators.Add(shortcut);
    }
    private async void OnLoaded(object sender, RoutedEventArgs args)
    {
        if (startupStarted || stopped) return;
        startupStarted = true;
        App.RecordStartupStage("window_loaded");
        try
        {
            if (StartupBenchmark) BeginStartupSmoke();
            if (serviceLaunch is { } launching)
            {
                var launched = await launching;
                if (stopped) return;
                service = launched;
                serviceLaunch = null;
            }
            else service = LaunchLibraryService();
            RecordStartupSmoke("process_started_ms");
            await service.Ready.WaitAsync(closing.Token);
            RecordStartupSmoke("service_ready_ms");
            // 工作区和目录快照都来自本机索引，可以同时读取。
            var workspaceRead = service.CallAsync("workspace", cancellation: closing.Token);
            var catalogRead = service.CallAsync("catalog", cancellation: closing.Token);
            await Task.WhenAll(workspaceRead, catalogRead);
            var workspace = await workspaceRead;
            if (stopped) return;
            RecordStartupSmoke("workspace_read_ms");
            if (workspace["route"] != null) route = workspace["route"]!.Deserialize<BrowseRoute>() ?? new();
            else if (workspace["scope"] is JsonObject scope)
                route = new BrowseRoute(scope["mode"]?.ToString() ?? "all", scope["source"]?.ToString() ?? "", scope["folder"]?.ToString() ?? "",
                    Sort: workspace["sort"]?.ToString() ?? "modified", Recursive: workspace["include_children"]?.GetValue<bool>() == true);
            lastLibrary = workspace["last_library"]?.ToString() ?? route.Source;
            restoreWorkspace = workspace["restore_workspace"]?.GetValue<bool>() ?? true;
            backgroundThumbnails = workspace["background_thumbnails"]?.GetValue<bool>() ?? true;
            if (restoreWorkspace) RestoreLibraryTabs(workspace);
            else route = new();
            organizerEndpoint = workspace["organizer_endpoint"]?.ToString() ?? "";
            organizerModel = workspace["organizer_model"]?.ToString() ?? "";
            organizerShare = workspace["organizer_share"]?.GetValue<bool>() ?? true;
            if (int.TryParse(workspace["organizer_limit"]?.ToString(), out var savedLimit))
                organizerCallLimit = Math.Clamp(savedLimit, 0, 100);
            RestoreFolderPins(workspace);
            RestoreSmartFolders(workspace);
            RestoreSourceRecovery(workspace);
            RestoreTagDrafts(workspace);
            if (workspace["expanded"] is JsonArray entries) foreach (var entry in entries) expanded.Add(entry!.ToString());
            else if (workspace["expanded_folders"] is JsonObject previous)
                foreach (var (source, value) in previous)
                    if (value is JsonArray paths)
                        foreach (var path in paths) expanded.Add(source + "\0" + path);
            updating = true;
            ListModeButton.IsChecked = workspace["list"]?.GetValue<bool>() ?? workspace["grid"]?.GetValue<bool>() == false;
            RestoreLayoutPresets(workspace);
            RestoreGalleryPreferences(workspace);
            ApplyWorkspacePanels();
            ApplyAppIcon(workspace["app_icon"]?.ToString() ?? "original");
            if (workspace["folder_sort"]?.ToString() is { } savedSort && FolderSorts.ContainsKey(savedSort)) folderSort = savedSort;
            UpdateViewVisibility();
            if (Enum.TryParse<ElementTheme>(workspace["theme"]?.ToString(), out var theme)) RootGrid.RequestedTheme = theme;
            updating = false;
            initialized = true;
            AiQueueButton.IsEnabled = true;
            LayoutMenuButton.IsEnabled = true;
            var snapshot = await catalogRead;
            if (!backgroundThumbnails)
                await service.CallAsync("grid-cache-config", new { enabled = false }, closing.Token);
            if (stopped) return;
            RecordStartupSmoke("catalog_read_ms");
            await NavigateAsync(StartupLibraryRoute(snapshot), fetchedSummary: snapshot);
            if (stopped) return;
            RecordStartupSmoke("catalog_restored_ms");
            SetScanning(false);
            RegisterFolderDrop();
            App.RecordStartupStage("folder_drop_registered");
            refreshTimer.Start();
            var smokeMode = Option("--smoke-mode");
            if (Option("--smoke-result") == null || smokeMode is "source-watch" or "source-recovery" or "source-startup-restore")
            {
                // 先恢复本机索引。退出期间的变化由后台补查当前目录。
                if (route.Mode == "folder" && CurrentRoot != null)
                {
                    var restoredScope = new SourceWatchScope(route.Source, route.Folder, route.Recursive);
                    if (!recoveryRetryAt.ContainsKey(restoredScope))
                        QueueSourceRecovery(restoredScope with { Recursive = false });
                }
                sourceWatchTimer.Start();
                DispatcherQueue.TryEnqueue(() => _ = PollSourceAsync());
            }
            if (smokeMode != "source-recovery") _ = WatchTagsAsync();
            if (Option("--smoke-result") == null && backgroundThumbnails)
                DispatcherQueue.TryEnqueue(Microsoft.UI.Dispatching.DispatcherQueuePriority.Low, async () =>
                {
                    if (!stopped && backgroundThumbnails)
                        try { await service.CallAsync("grid-cache-config", new { enabled = true }, closing.Token); }
                        catch (OperationCanceledException) when (stopped) { }
                        catch (Exception error) { ShowNotice(error.Message, InfoBarSeverity.Warning); }
                });
            if (Option("--smoke-result") is { } report) _ = RunSmokeAsync(report);
        }
        catch (Exception error)
        {
            if (stopped) return;
            ShowNotice(error.Message, InfoBarSeverity.Error);
            await SmokeFailureAsync(error);
        }
    }

    private BrowseRoute StartupLibraryRoute(JsonNode snapshot)
    {
        var roots = snapshot["roots"]!.AsArray().OfType<JsonObject>().ToArray();
        if (ActiveSmartFolder != null || route.Mode == "folder" && roots.Any(root => root["path"]?.ToString() == route.Source)) return route;
        if (libraryTabWorkspaceRestored)
        {
            var connectedTabs = libraryTabRoutes.Where(tab => roots.Any(root => root["path"]?.ToString() == tab.Source)).ToArray();
            var savedTab = connectedTabs.FirstOrDefault(tab => tab.Source == lastLibrary) ?? connectedTabs.FirstOrDefault();
            return savedTab != null ? TabRoute(savedTab.Source) : new();
        }
        var library = roots.FirstOrDefault(root => root["path"]?.ToString() == lastLibrary)
            ?? roots.OrderBy(root => root["id"]!.GetValue<long>()).FirstOrDefault();
        return library == null ? new() : new("folder", library["path"]!.ToString(), Recursive: true);
    }

    private async void RetryLibraryConnection(object sender, RoutedEventArgs args)
    {
        if (!scanning) await RetryLibraryConnectionAsync();
    }

    private async Task RetryLibraryConnectionAsync()
    {
        if (retryingLibrary || stopped || service == null || !LibraryOfflineNotice.IsOpen) return;
        var path = route.Source;
        retryingLibrary = true;
        RetryLibraryButton.IsEnabled = false;
        RetryLibraryButton.Content = "正在检查…";
        try
        {
            if (!await VerifyShareAccessAsync(path) || stopped || route.Source != path) return;
            await service.CallAsync("retry-root", new { path }, closing.Token);
            for (var attempt = 0; attempt < 12 && !stopped && route.Source == path; attempt++)
            {
                await CheckCatalogAsync();
                if (!LibraryOfflineNotice.IsOpen) return;
                await Task.Delay(300, closing.Token);
            }
        }
        catch (OperationCanceledException) { }
        catch (Exception error) { ShowNotice("无法检查连接：" + error.Message, InfoBarSeverity.Warning); }
        finally
        {
            retryingLibrary = false;
            RetryLibraryButton.IsEnabled = true;
            RetryLibraryButton.Content = "重试连接";
        }
    }

    private async Task<bool> VerifyShareAccessAsync(string path)
    {
        if (WindowsSmbConnection.ShareRoot(path) is not { } share) return true;
        Task<int> ProbeAsync() => Task.Run(() => smbReadErrorForSmoke?.Invoke(path) ?? WindowsSmbConnection.ReadError(path))
            .WaitAsync(TimeSpan.FromSeconds(8), closing.Token);

        var error = await ProbeAsync();
        if (error == 0) return true;
        if (!WindowsSmbConnection.NeedsCredentials(error)) throw WindowsSmbConnection.ConnectionError(error);

        var owner = WinRT.Interop.WindowNative.GetWindowHandle(this);
        error = await Task.Run(() => smbSignInForSmoke?.Invoke(share) ?? WindowsSmbConnection.SignIn(owner, share))
            .WaitAsync(closing.Token);
        if (error == WindowsSmbConnection.Cancelled) return false;
        if (error != 0) throw WindowsSmbConnection.ConnectionError(error);
        error = await ProbeAsync();
        if (error != 0) throw WindowsSmbConnection.ConnectionError(error);
        return true;
    }

    private async void OnClosing(AppWindow sender, AppWindowClosingEventArgs args)
    {
        if (allowClose) return;
        args.Cancel = true;
        await CloseWorkspaceAsync();
    }

    private async Task CloseWorkspaceAsync()
    {
        if (shutdownStarted) return;
        shutdownStarted = true;
        App.RecordStartupStage("close_started");
        tagDraftSaveTimer.Stop();
        var saving = PersistAsync();
        stopped = true; closing.Cancel(); searchDelay.Stop(); refreshTimer.Stop(); deferredCatalogTimer.Stop();
        cachedPosterReadScope?.Dispose();
        sourceWatchTimer.Stop(); sourceWatch?.Dispose();
        layoutDelay.Stop(); ClearHover();
        CancelSelectionRead(); EndRectangle();
        quickPreview?.Close();
        assistantWindow?.Close();
        ModelConnectionsWindow.OpenWindow?.Close();
        shellDrop?.Dispose();
        if (collection != null) collection.Cancelled = true;
        ClearAudition();
        StopPlayer();
        App.RecordStartupStage("close_window_resources_released");
        try { await saving.WaitAsync(TimeSpan.FromSeconds(2)); } catch { }
        if (serviceLaunch is { } launching)
        {
            // 窗口关闭时统一回收已经开始启动的素材服务。
            try { service = await launching; } catch { }
        }
        if (service != null) await service.DisposeAsync();
        App.RecordStartupStage("close_service_stopped");
        allowClose = true;
        Close();
    }
    private void ShowNotice(string message, InfoBarSeverity severity = InfoBarSeverity.Informational)
    {
        if (stopped) return;
        Notice.Message = message; Notice.Severity = severity; Notice.IsOpen = true;
    }
    private Task CheckCatalogAsync()
    {
        if (publishingWatchedRenames) return Task.CompletedTask;
        if (catalogRefresh is { IsCompleted: false }) return catalogRefresh;
        if (service == null || loading || stopped) return Task.CompletedTask;
        return catalogRefresh = ReadCatalogChangesAsync(service, catalogCycle);
    }

    private void DeferCatalogRefresh()
    {
        if (stopped) return;
        deferredCatalogTimer.Stop();
        deferredCatalogTimer.Start();
    }

    private async Task ReadCatalogChangesAsync(LibraryService current, int cycle)
    {
        try
        {
            var latest = await current.CallAsync("catalog", new { include_directories = false }, closing.Token);
            if (cycle != catalogCycle || stopped) return;
            UpdateThumbnailCacheStatus(latest);
            var trashChanged = latest["trash_revision"]?.ToString() != catalog?["trash_revision"]?.ToString();
            var viewRevision = BrowseRevision(latest, route.Filters, route.AssistantQuery);
            var versionChanged = viewRevision != (collection?.Query.GetValueOrDefault("revision") ??
                BrowseRevision(catalog, route.Filters, route.AssistantQuery));
            var availabilityChanged = string.Join("|", latest["roots"]!.AsArray().Select(root => root?["available"]?.ToString())) !=
                string.Join("|", Roots.Select(root => root["available"]?.ToString()));
            if (versionChanged || trashChanged && route.Mode == "trash" || availabilityChanged)
            {
                if (Environment.TickCount64 - lastAssetScroll < deferredCatalogTimer.Interval.TotalMilliseconds)
                    DeferCatalogRefresh();
                else
                {
                    var snapshot = await current.CallAsync("catalog", cancellation: closing.Token);
                    if (cycle == catalogCycle && !stopped && !loading)
                        await ReloadAsync(fetchedSummary: snapshot, background: true);
                }
            }
            else if (catalog != null)
            {
                catalog["revision"] = latest["revision"]?.DeepClone();
                catalog["browse_revisions"] = latest["browse_revisions"]?.DeepClone();
                if (trashChanged)
                {
                    catalog["trash_revision"] = latest["trash_revision"]?.DeepClone();
                    catalog["trash_count"] = latest["trash_count"]?.DeepClone();
                    TrashNavCount.Text = catalog["trash_count"]?.GetValue<int>().ToString("N0") ?? "";
                }
            }
        }
        catch (Exception error) { if (!stopped) StatusText.Text = error.Message; }
    }

    private int reportedGridCacheReady;

    private void UpdateThumbnailCacheStatus(JsonNode snapshot)
    {
        var cache = snapshot["thumbnail_cache"];
        var total = cache?["total"]?.GetValue<int>() ?? 0;
        if (total <= 0) { reportedGridCacheReady = 0; ThumbnailCacheStatus.Visibility = Visibility.Collapsed; return; }
        var ready = cache?["ready"]?.GetValue<int>() ?? 0;
        if (ready != reportedGridCacheReady)
        {
            reportedGridCacheReady = ready;
            RetryMissingFolderCovers();
        }
        var failed = cache?["failed"]?.GetValue<int>() ?? 0;
        var detail = cache?["phase"]?.ToString() switch
        {
            "space" => " · 磁盘空间不足",
            "limit" => " · 已到缓存容量上限",
            "paused" => " · 已暂停",
            _ => failed == 0 ? "" : $" · {failed:N0} 项暂不可生成"
        };
        ThumbnailCacheStatus.Text = $"缩略图缓存 · {ready:N0}/{total:N0}{detail}";
        ThumbnailCacheStatus.Visibility = Visibility.Visible;
    }
    private async Task WatchTagsAsync()
    {
        var nextTrashCheck = DateTime.UtcNow.AddSeconds(15);
        while (!stopped && service != null)
        {
            try
            {
                var checkTrash = DateTime.UtcNow >= nextTrashCheck;
                if (checkTrash) nextTrashCheck = DateTime.UtcNow.AddSeconds(15);
                var result = await service.ActionAsync("sync-tags", new { tags_only = !checkTrash });
                if (stopped) break;
                var errors = result["errors"]?.AsArray().Count ?? 0;
                var count = result["shared_roots"]?.AsArray().Count(root => root?["enabled"]?.GetValue<int>() == 1) ?? 0;
                var moving = result["pending_moves"]?.GetValue<int>() ?? 0;
                SharedStatus.Text = errors > 0 ? "共享标签 · 同步失败，正在重试"
                    : moving > 0 ? "共享标签 · 改名后正在同步"
                    : count > 0 ? $"共享标签 · {count} 个共享库" : "共享标签 · 暂无共享库";
                ToolTipService.SetToolTip(SharedStatus, "可在侧栏「管理」中查看共享标签状态");
                // 同步返回的版本可能早于刚完成的导航，重新确认当前快照再刷新视图。
                if (result["revision"]?.ToString() != catalog?["revision"]?.ToString() ||
                    (result["trash_revision"] is { } trashRevision && trashRevision.ToString() != catalog?["trash_revision"]?.ToString()))
                    await CheckCatalogAsync();
                if (!stopped &&
                    (await service.ActionAsync("wait-tags", new { after = result["cursor"]!.GetValue<long>() }))["waited"]?.GetValue<bool>() == true)
                    continue;
                await Task.Delay(2000, closing.Token);
            }
            catch (OperationCanceledException) { break; }
            catch (Exception error)
            {
                if (stopped) break;
                SharedStatus.Text = "共享标签 · 暂未同步"; ToolTipService.SetToolTip(SharedStatus, error.Message);
                try { await Task.Delay(2000, closing.Token); } catch (OperationCanceledException) { break; }
            }
        }
    }

    private async void OnConnectClicked(SplitButton sender, SplitButtonClickEventArgs args) => await PickFolderAsync();
    private async void ChooseFolder(object sender, RoutedEventArgs args) => await PickFolderAsync();

    private async Task PickFolderAsync()
    {
        if (!initialized || stopped || scanning || pickingFolder || folderPathDialog != null ||
            sharedDialog != null || settingsDialog != null) return;
        pickingFolder = true;
        try
        {
            var picker = new FolderPicker(AppWindow.Id);
            if (await picker.PickSingleFolderAsync() is { } folder) await ConnectPathAsync(folder.Path);
        }
        catch (Exception error) { ShowNotice("无法选择文件夹：" + error.Message, InfoBarSeverity.Error); }
        finally { pickingFolder = false; }
    }
    private async void EnterFolderPath(object sender, RoutedEventArgs args)
    {
        if (!initialized || stopped || scanning || pickingFolder || folderPathDialog != null) return;
        var input = new TextBox { Name = "FolderPathInput", Header = "文件夹路径或 SMB 地址",
            PlaceholderText = @"例如 \\NAS\团队素材 或 smb://NAS/团队素材" };
        var dialog = new ContentDialog
        {
            XamlRoot = RootGrid.XamlRoot, Title = "通过路径连接文件夹", Content = input,
            PrimaryButtonText = "连接并扫描", CloseButtonText = "取消",
            DefaultButton = ContentDialogButton.Primary, IsPrimaryButtonEnabled = false
        };
        input.TextChanged += (_, _) => dialog.IsPrimaryButtonEnabled = !string.IsNullOrWhiteSpace(input.Text);
        folderPathDialog = dialog;
        ContentDialogResult result;
        try { result = await dialog.ShowAsync(); }
        finally { folderPathDialog = null; }
        if (result == ContentDialogResult.Primary) await ConnectPathAsync(input.Text.Trim().Trim('"'));
    }
    private async Task ConnectPathAsync(string path)
    {
        if (service == null || path.Length == 0 || scanning || retryingLibrary || stopped) return;
        SetScanning(true);
        try
        {
            path = await Task.Run(() => WindowsSmbConnection.NormalizeInput(path))
                .WaitAsync(TimeSpan.FromSeconds(8), closing.Token);
            if (FindConnectedRoot(path) is { } saved && saved["path"] is { } source)
            {
                if (route.Mode != "folder" || route.Source != source.ToString())
                    await SelectLibraryTabAsync(source.ToString());
                if (LibraryOfflineNotice.IsOpen) await RetryLibraryConnectionAsync();
                return;
            }
            if (!await VerifyShareAccessAsync(path) || stopped) return;
            var scanned = await ScanPathAsync(path, "正在连接素材库");
            if (stopped) return;
            var presentation = Option("--smoke-mode") == "scan-benchmark" ? System.Diagnostics.Stopwatch.StartNew() : null;
            var snapshot = await service.CallAsync("catalog");
            var root = FindConnectedRoot(scanned.Source ?? path, snapshot["roots"]!.AsArray().OfType<JsonObject>());
            if (root != null)
            {
                var target = new BrowseRoute("folder", root["path"]!.ToString(), Recursive: true);
                expanded.Add(FolderKey(target)); treeSignature = "";
                // 首次连接直接显示新库，避免先重建原浏览页再切换目录。
                await NavigateAsync(target, fetchedSummary: snapshot);
            }
            else await ReloadAsync(fetchedSummary: snapshot);
            if (presentation != null) smokeTimings["initial_show_page_ms"] = presentation.Elapsed.TotalMilliseconds;
        }
        catch (OperationCanceledException) { }
        catch (Exception error) { ShowNotice("连接失败：" + error.Message, InfoBarSeverity.Error); }
        finally { SetScanning(false); }
    }

    private JsonObject? FindConnectedRoot(string fullPath, IEnumerable<JsonObject>? available = null) => (available ?? Roots).FirstOrDefault(item =>
        string.Equals(WindowsSmbConnection.StandardUnc(Path.GetFullPath(item["path"]!.ToString())).TrimEnd('\\'),
            fullPath.TrimEnd('\\'),
            StringComparison.OrdinalIgnoreCase));
    private void SetScanning(bool active)
    {
        scanning = active;
        if (!stopped) ConnectButton.IsEnabled = ConnectAnotherLibraryItem.IsEnabled = RescanAllLibrariesItem.IsEnabled = !active;
    }

    private async Task<(int Count, string? Source)> ScanPathAsync(string path, string label, string folder = "", SourceWatchScope? recovery = null)
    {
        if (scanInFlight) throw new IOException("已有扫描任务正在运行，请等待完成");
        scanInFlight = true;
        try
        {
            var tracked = TrackedAssetPaths();
            scanTracksPaths = true;
            var scan = await service!.ActionAsync("scan-start", new
            {
                path, folder, reconcile = recovery != null, recursive = recovery?.Recursive ?? true, tracked
            });
            while (scan["running"]?.GetValue<bool>() == true)
            {
                if (stopped) throw new OperationCanceledException();
                if (recovery == null || IsCurrentRecovery(recovery))
                    StatusText.Text = $"{label} · {scan["files"] ?? JsonValue.Create(0)} 项";
                scan = await service.CallAsync("scan_status", new { id = scan["id"]!.ToString(), wait_ms = 150 }, closing.Token);
            }
            if (scan["error"]?.ToString() is { Length: > 0 } error) throw new IOException(error);
            if (Option("--smoke-mode") == "scan-benchmark" &&
                scan["started"] is JsonNode started && scan["publishing_started"] is JsonNode publishing &&
                scan["finished"] is JsonNode finished)
            {
                var stage = scanBenchmarkStage;
                smokeTimings[$"{stage}_walk_ms"] = (publishing.GetValue<double>() - started.GetValue<double>()) * 1000;
                smokeTimings[$"{stage}_publish_ms"] = (finished.GetValue<double>() - publishing.GetValue<double>()) * 1000;
            }
            scanTracksPaths = false;
            var renamed = scan["renamed"] as JsonObject;
            var folders = scan["renamed_folders"] as JsonObject;
            if (!stopped && (renamed is { Count: > 0 } || folders is { Count: > 0 }))
            {
                var state = CaptureRoute();
                if (renamed is { Count: > 0 }) state = RemapAssetPaths(state, renamed);
                if (folders is { Count: > 0 }) state = RemapWatchedFolders(scan["source"]!.ToString(), state, folders);
                await ReloadAsync(state);
            }
            return (scan["count"]?.GetValue<int>() ?? 0, scan["source"]?.ToString());
        }
        finally { scanInFlight = scanTracksPaths = false; }
    }

    private async void RescanAllFolders(object sender, RoutedEventArgs args)
    {
        await RescanLibrariesAsync(Roots.Select(root => root["path"]!.ToString()).ToArray());
    }

    private async Task RescanLibrariesAsync(string[] paths, string folder = "")
    {
        if (service == null || scanning || paths.Length == 0) return;
        SetScanning(true);
        var failures = new List<string>();
        long count = 0;
        try
        {
            for (var index = 0; index < paths.Length && !stopped; index++)
            {
                var path = paths[index];
                var label = folder.Length == 0
                    ? $"重新扫描 {index + 1}/{paths.Length} · {RootName(path)}"
                    : $"刷新文件夹 · {folder[(folder.LastIndexOf('/') + 1)..]}";
                try { count += (await ScanPathAsync(path, label, folder)).Count; }
                catch (OperationCanceledException) { return; }
                catch (Exception error) { failures.Add($"{RootName(path)}：{error.Message}"); }
            }
            if (stopped) return;
            await ReloadLibraryViewAsync();
            if (failures.Count > 0)
                ShowNotice($"已核对 {count:N0} 项。扫描失败：{string.Join("；", failures)}", InfoBarSeverity.Warning);
            else StatusText.Text = $"扫描完成 · 已核对 {count:N0} 项";
        }
        finally { SetScanning(false); }
    }

    private void OnFolderContext(UIElement sender, ContextRequestedEventArgs args)
    {
        if (service == null || stopped || loading) return;
        BrowseRoute? target = null;
        if (ReferenceEquals(sender, FolderTree) && FindParent<TreeViewItem>(args.OriginalSource, FolderTree) is { } treeItem &&
            FolderTree.NodeFromContainer(treeItem) is { } node && folders.TryGetValue(node, out var treeTarget))
            target = treeTarget;
        if (sender is Button { Tag: FolderEntry entry })
        {
            SelectFolderCard(entry);
            target = new("folder", entry.Source, entry.Folder);
        }
        if (target != null) ShowContextMenu(CreateFolderMenu(target), sender, args);
    }

    private MenuFlyout CreateFolderMenu(BrowseRoute target, PinnedFolderRow? shortcut = null)
    {
        var root = target.Folder.Length == 0;
        var pin = new FolderPin(target.Source, target.Folder);
        var pinned = folderPins.Contains(pin);
        var menu = new MenuFlyout();
        var open = new MenuFlyoutItem
        {
            Text = root ? "打开素材库" : "打开文件夹", Icon = new SymbolIcon(Symbol.Folder),
            IsEnabled = shortcut?.CanOpen ?? true
        };
        open.Click += async (_, _) =>
        {
            if (shortcut == null) await OpenBrowseFolderAsync(target);
            else await OpenPinnedFolderAsync(shortcut);
        };
        menu.Items.Add(open);
        var copy = new MenuFlyoutItem { Text = "复制文件夹路径", Icon = new SymbolIcon(Symbol.Copy) };
        copy.Click += (_, _) =>
        {
            var content = new DataPackage();
            content.SetText(pin.FullPath);
            Clipboard.SetContent(content);
        };
        menu.Items.Add(copy);
        var pinItem = new MenuFlyoutItem
        {
            Text = pinned ? "从快速访问取消固定" : "固定到快速访问",
            Icon = new SymbolIcon(pinned ? Symbol.UnPin : Symbol.Pin)
        };
        pinItem.Click += (_, _) => SetFolderPin(pin, !pinned);
        menu.Items.Add(pinItem);
        if (!root || shortcut == null)
        {
            menu.Items.Add(new MenuFlyoutSeparator());
            var scan = new MenuFlyoutItem
            {
                Text = root ? "重新扫描此素材库" : "刷新此文件夹",
                Icon = new SymbolIcon(Symbol.Refresh), IsEnabled = !scanning && (shortcut?.CanOpen ?? true)
            };
            scan.Click += async (_, _) => await RescanLibrariesAsync([target.Source], target.Folder);
            menu.Items.Add(scan);
        }
        if (root && shortcut == null)
        {
            var disconnect = new MenuFlyoutItem { Text = "断开此素材库…", IsEnabled = !scanning };
            disconnect.Click += async (_, _) => await DisconnectLibraryAsync(target.Source);
            menu.Items.Add(disconnect);
        }
        return menu;
    }

    private void ShowViewContext(UIElement sender, ContextRequestedEventArgs args)
    {
        if (service == null || stopped) return;
        var refresh = new MenuFlyoutItem
        {
            Text = route.Mode == "folder" ? "刷新当前文件夹" : "重新加载当前视图",
            Icon = new SymbolIcon(Symbol.Refresh), IsEnabled = !scanning
        };
        refresh.Click += async (_, _) => await RefreshCurrentViewAsync();
        var menu = new MenuFlyout();
        menu.Items.Add(refresh);
        ShowContextMenu(menu, sender, args);
    }

    private void ShowContextMenu(MenuFlyout menu, UIElement sender, ContextRequestedEventArgs args)
    {
        if (args.TryGetPosition(sender, out var point)) menu.ShowAt(sender, new Microsoft.UI.Xaml.Controls.Primitives.FlyoutShowOptions { Position = point });
        else menu.ShowAt(sender as FrameworkElement ?? RootGrid);
        args.Handled = true;
    }

    private Task RefreshCurrentViewAsync() => route.Mode == "folder" && CurrentRoot != null
        ? RescanLibrariesAsync([route.Source], route.Folder)
        : ReloadLibraryViewAsync();

    private async Task ReloadLibraryViewAsync()
    {
        posterMisses.Clear();
        cachedPosterMisses.Clear();
        await ReloadAsync();
        QueueVisiblePosters();
    }
    private async Task DisconnectLibraryAsync(string path)
    {
        if (scanning || stopped || service == null ||
            Roots.FirstOrDefault(root => root["path"]?.ToString() == path)?["id"] is not JsonValue identifier) return;
        var id = identifier.GetValue<long>();
        var confirm = new ContentDialog
        {
            XamlRoot = RootGrid.XamlRoot, Title = $"断开「{RootName(path)}」？",
            Content = "移除本机索引，原文件和 NAS 共享标签会保留。",
            PrimaryButtonText = "断开", CloseButtonText = "取消", DefaultButton = ContentDialogButton.Close
        };
        if (await confirm.ShowAsync() != ContentDialogResult.Primary) return;
        try
        {
            await service.ActionAsync("remove", new { id });
            if (route.Source == path) await NavigateAsync(new());
            else await ReloadAsync();
        }
        catch (Exception error) { ShowNotice(error.Message, InfoBarSeverity.Error); }
    }
    private async void OnFilterChanged(object sender, RoutedEventArgs args) { if (!updating && initialized) await ChangeFiltersAsync(); }
    private async Task ChangeFiltersAsync()
    {
        if (!initialized || updating) return;
        var target = CurrentFilterRule() with { SmartFolderId = route.SmartFolderId };
        if (!route.SameQuery(target)) await NavigateAsync(target);
    }
    private void OnFolderSearch(AutoSuggestBox sender, AutoSuggestBoxTextChangedEventArgs args) { if (initialized && !updating) { treeSignature = ""; BuildTree(); RefreshNavigation(); } }
    private async void OnLibraryNavigation(object sender, SelectionChangedEventArgs args)
    {
        if (!updating && initialized && LibraryNavigation.SelectedItem is ListViewItem { Tag: string mode })
            await NavigateAsync(new(mode, Search: SearchBox.Text, Sort: route.Sort, Recursive: route.Recursive));
    }
    private Task OpenBrowseFolderAsync(BrowseRoute target)
    {
        target = target with { Recursive = route.Recursive, Sort = route.Sort };
        return stopped || route.SameView(target) ? Task.CompletedTask : NavigateAsync(target);
    }

    private async void OnFolderInvoked(TreeView sender, TreeViewItemInvokedEventArgs args)
    {
        if (!updating && args.InvokedItem is TreeViewNode node && folders.TryGetValue(node, out var target))
            await OpenBrowseFolderAsync(target);
    }
    private void OnFolderExpanded(TreeView sender, TreeViewExpandingEventArgs args)
    {
        if (updating || !folders.TryGetValue(args.Node, out var target)) return;
        updating = true;
        try { RestoreExpandedFolderTree(args.Node, FolderSearch.Text.Trim().Length != 0); }
        finally { updating = false; }
        if (FolderSearch.Text.Length == 0 && expanded.Add(FolderKey(target))) _ = PersistAsync();
    }
    private void OnFolderCollapsed(TreeView sender, TreeViewCollapsedEventArgs args) { if (!updating && FolderSearch.Text.Length == 0 && folders.TryGetValue(args.Node, out var target)) { expanded.Remove(FolderKey(target)); _ = PersistAsync(); } }
    private async void OnTagSelected(object sender, SelectionChangedEventArgs args) { if (!updating && initialized && TagsList.SelectedItem is SidebarTag tag) await NavigateAsync(new("tag", Folder: tag.Name)); }
    private void OnTagSearchKeyDown(object sender, KeyRoutedEventArgs args)
    {
        if (args.Key != VirtualKey.Escape || TagSearch.Visibility != Visibility.Visible) return;
        ToggleTagSearch(sender, args);
        TagSearchButton.Focus(FocusState.Keyboard);
        args.Handled = true;
    }
    private async void GoBack(object sender, RoutedEventArgs args) { if (!loading) history.Remember(CaptureRoute()); if (history.Travel(-1) is { } target) await NavigateAsync(target, travel: true); }
    private async void GoForward(object sender, RoutedEventArgs args) { if (!loading) history.Remember(CaptureRoute()); if (history.Travel(1) is { } target) await NavigateAsync(target, travel: true); }
    private async void GoUp(object sender, RoutedEventArgs args) { if (route.Mode == "folder") await NavigateAsync(route.Folder.Length > 0 ? new("folder", route.Source, ParentFolder(route.Folder), Recursive: route.Recursive) : new()); }
    private async void OnLocationClicked(BreadcrumbBar sender, BreadcrumbBarItemClickedEventArgs args) { if (route.Mode == "folder") await NavigateAsync(new("folder", route.Source, string.Join('/', route.Folder.Split('/', StringSplitOptions.RemoveEmptyEntries).Take(args.Index)), Recursive: route.Recursive)); }
    private void UpdateViewVisibility()
    {
        var list = ListModeButton.IsChecked == true;
        var active = list ? (ListViewBase)DetailsList : Gallery;
        var inactive = list ? (ListViewBase)Gallery : DetailsList;
        if (!ReferenceEquals(active.Header, DirectFolderPanel))
        {
            inactive.Header = null;
            inactive.UpdateLayout();
            active.Header = DirectFolderPanel;
        }
        Gallery.Visibility = list ? Visibility.Collapsed : Visibility.Visible;
        DetailsList.Visibility = list ? Visibility.Visible : Visibility.Collapsed;
        UpdateViewToolsVisibility();
        if (list) ClearHover();
    }
    private void OnBrowserNavigationSizeChanged(object sender, SizeChangedEventArgs args) => UpdateViewToolsVisibility();

    private void OnBrowserHeadingSizeChanged(object sender, SizeChangedEventArgs args)
    {
        var compact = args.NewSize.Width < 486;
        Grid.SetColumnSpan(BrowserTitleStack, compact ? 2 : 1);
        Grid.SetRow(BrowserFilters, compact ? 1 : 0);
        Grid.SetColumn(BrowserFilters, compact ? 0 : 1);
        Grid.SetColumnSpan(BrowserFilters, compact ? 2 : 1);
        BrowserFilters.Margin = compact ? new Thickness(0, 8, 0, 0) : new Thickness(0);
        BrowserFilters.Width = compact ? double.NaN : 312;
        BrowserFilters.HorizontalAlignment = compact ? HorizontalAlignment.Stretch : HorizontalAlignment.Right;
        // 窄栏保留两个下拉框的完整标签，含子文件夹使用带文字提示的图标按钮。
        if (args.NewSize.Width < 305 && RecursiveButton.Content is string)
            RecursiveButton.Content = new FontIcon { Glyph = "\uE8B7", FontSize = 15 };
        else if (args.NewSize.Width >= 305 && RecursiveButton.Content is FontIcon)
            RecursiveButton.Content = "含子文件夹";
    }

    private void UpdateViewToolsVisibility()
    {
        if (ListModeButton == null || CardFieldsButton == null || ThumbnailSlider == null) return;
        var grid = ListModeButton.IsChecked != true;
        CardFieldsButton.Visibility = grid ? Visibility.Visible : Visibility.Collapsed;
        ThumbnailSlider.Visibility = grid && BrowserNavigation.ActualWidth >= 474 ? Visibility.Visible : Visibility.Collapsed;
    }
    private void ToggleView(object sender, RoutedEventArgs args)
    {
        if (collection == null)
        {
            UpdateViewVisibility();
            return;
        }
        EndRectangle();
        var previous = ListModeButton.IsChecked == true ? (ListViewBase)Gallery : DetailsList;
        var position = previous.ItemsPanelRoot switch
        {
            ItemsWrapGrid grid => grid.FirstVisibleIndex,
            ItemsStackPanel list => list.FirstVisibleIndex,
            _ => topIndex
        };
        var folderOffset = CaptureFolderOffset(previous);
        updating = true;
        Gallery.ItemsSource = null; DetailsList.ItemsSource = null;
        UpdateViewVisibility(); ActiveView.ItemsSource = collection;
        foreach (var row in collection.LoadedRows) if (chosen.ContainsKey(row.Path)) ActiveView.SelectedItems.Add(row);
        RestoreBrowserPosition(ActiveView, position, folderOffset);
        updating = false; _ = PersistAsync();
    }
    private void OnDragOver(object sender, DragEventArgs args)
    {
        if (args.DataView.Contains(StandardDataFormats.StorageItems))
        {
            args.AcceptedOperation = DataPackageOperation.Copy;
            args.Handled = true;
        }
    }
    private void RegisterFolderDrop()
    {
        var target = new ShellFolderDrop(WinRT.Interop.WindowNative.GetWindowHandle(this), paths => DispatcherQueue.TryEnqueue(async () => await ConnectDroppedFoldersAsync(paths)));
        shellDropStatus = target.Register();
        if (shellDropStatus >= 0) shellDrop = target;
        else RootGrid.AllowDrop = ConnectButton.AllowDrop = Gallery.AllowDrop = DetailsList.AllowDrop = true;
    }

    private async Task ConnectDroppedFoldersAsync(string[] paths)
    {
        try
        {
            var directories = await Task.Run(() => paths.Where(Directory.Exists).Distinct(StringComparer.OrdinalIgnoreCase).ToArray());
            if (stopped) return;
            if (directories.Length == 0) { ShowNotice("请选择要连接的素材文件夹。"); return; }
            foreach (var path in directories) await ConnectPathAsync(path);
        }
        catch (Exception error) { ShowNotice(error.Message, InfoBarSeverity.Error); }
    }
    private async void OnDrop(object sender, DragEventArgs args)
    {
        if (!args.DataView.Contains(StandardDataFormats.StorageItems)) return;
        args.Handled = true;
        var deferral = args.GetDeferral();
        try { var items = await args.DataView.GetStorageItemsAsync(); foreach (var folder in items.OfType<StorageFolder>()) await ConnectPathAsync(folder.Path); }
        catch (Exception error) { ShowNotice(error.Message, InfoBarSeverity.Error); }
        finally { deferral.Complete(); }
    }
    private async void OnAssetDragStarting(UIElement sender, DragStartingEventArgs args)
    {
        var press = assetPointer;
        assetPointer = null;
        lastAssetClick = null;
        var deferral = args.GetDeferral();
        try
        {
            var view = ActiveView;
            var index = FindParent<SelectorItem>(sender, view) is { } item ? view.IndexFromContainer(item) : -1;
            if (index < 0 && press is { } origin && origin.Catalog == collection && origin.View == view)
                index = origin.Index;
            var row = collection?.LoadedAt(index) ?? (sender as FrameworkElement)?.DataContext as MediaAsset;
            if (row is not { Loaded: true, IsTrash: false })
            {
                if (Option("--smoke-mode") == "input") smokeDragState = "未取得有效素材";
                args.Cancel = true;
                return;
            }
            var rows = chosen.ContainsKey(row.Path) ? chosen.Values.Take(500).ToArray() : [row];
            var files = await Task.WhenAll(rows.Select(async row => await StorageFile.GetFileFromPathAsync(row.Path)));
            args.Data.SetStorageItems(files); args.Data.RequestedOperation = DataPackageOperation.Copy; args.Cancel = files.Length == 0;
            if (Option("--smoke-mode") == "input") smokeDragState = $"已交给系统 {files.Length} 个原文件";
        }
        catch (Exception error)
        {
            if (Option("--smoke-mode") == "input") smokeDragState = error.Message;
            args.Cancel = true;
            ShowNotice("无法拖出素材：" + error.Message, InfoBarSeverity.Error);
        }
        finally { deferral.Complete(); }
    }
}

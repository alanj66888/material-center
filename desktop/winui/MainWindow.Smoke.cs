using System.Diagnostics;
using System.Runtime.InteropServices.WindowsRuntime;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.UI.Windowing;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Media.Imaging;
using Windows.Media.Playback;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private readonly List<string> smokeChecks = [];
    private readonly List<string> playbackSmokeErrors = [];
    private readonly Dictionary<string, double> smokeTimings = [];
    private string scanBenchmarkStage = "initial";
    private bool denseDirectPosterStream, measureDensePosterStages, measureGridPosterStages;
    private readonly bool smokeLegacyGalleryDecoder = Option("--smoke-poster-decoder") == "legacy";
    private readonly bool smokeIgnorePosterByteBudget = Option("--smoke-poster-budget") == "count";
    private readonly bool smokeKeepStalePosterReads = Option("--smoke-result") != null && Option("--smoke-poster-jump") == "keep";
    internal static readonly bool SmokeLegacyCatalogApply = Option("--smoke-result") != null && Option("--smoke-catalog-apply") == "legacy";
    private Stopwatch? startupSmokeClock;
    private static readonly bool MeasureStartupGallery = StartupBenchmark && Option("--smoke-startup-gallery") == "enabled";
    private static readonly bool SmokeWaitForGalleryViewport = MeasureStartupGallery &&
        Option("--smoke-first-screen") == "visible";
    private static readonly bool MeasureFolderFirstScreen = Option("--smoke-result") != null &&
        Option("--smoke-mode") == "folder-first-screen";
    private static readonly bool SmokeWaitForFolderViewport = MeasureFolderFirstScreen &&
        Option("--smoke-folder-first-screen") == "visible";
    private static readonly bool SmokeDisableFolderSnapshot = MeasureFolderFirstScreen &&
        Option("--smoke-folder-first-screen") is "visible" or "overlap";
    internal static readonly bool SmokeLegacyServiceContext = MeasureFolderFirstScreen &&
        Option("--smoke-service-context") == "legacy";
    private static readonly bool SmokeScanDirectFolders = MeasureFolderFirstScreen &&
        Option("--smoke-folder-children") == "scan";
    private static readonly bool SmokeClearAssetViewBeforeBinding = MeasureFolderFirstScreen &&
        Option("--smoke-folder-rebind") == "clear";
    private string? folderStagePrefix;

    private void RecordFolderStage(string stage, long started)
    {
        if (folderStagePrefix is not { } prefix || started == 0) return;
        var key = $"{prefix}_{stage}_ms";
        smokeTimings[key] = smokeTimings.GetValueOrDefault(key) + Stopwatch.GetElapsedTime(started).TotalMilliseconds;
    }

    private long StartFolderStage() => folderStagePrefix != null ? Stopwatch.GetTimestamp() : 0;

    private void BeginStartupSmoke()
    {
        startupSmokeClock = Stopwatch.StartNew();
        DispatcherQueue.TryEnqueue(() => RecordStartupSmoke("first_dispatch_ms"));
    }

    private static LibraryService StartServiceForSmoke(string directory)
    {
        if (int.TryParse(Option("--smoke-service-delay-ms"), out var delay))
            Thread.Sleep(Math.Clamp(delay, 0, 3000));
        return new LibraryService(directory);
    }

    private void RecordStartupSmoke(string stage)
    {
        App.RecordStartupStage(stage);
        if (startupSmokeClock != null)
            smokeTimings[stage] = Math.Round(startupSmokeClock.Elapsed.TotalMilliseconds, 1);
    }

    private void RecordStartupGalleryStage(string stage)
    {
        if (MeasureStartupGallery && !smokeTimings.ContainsKey(stage)) RecordStartupSmoke(stage);
    }

    private void MeasureDensePosterStage(string stage, long start, long end = 0)
    {
        var elapsed = Stopwatch.GetElapsedTime(start, end == 0 ? Stopwatch.GetTimestamp() : end).TotalMilliseconds;
        smokeTimings[stage + "_total_ms"] = smokeTimings.GetValueOrDefault(stage + "_total_ms") + elapsed;
        smokeTimings[stage + "_max_ms"] = Math.Max(smokeTimings.GetValueOrDefault(stage + "_max_ms"), elapsed);
        smokeTimings[stage + "_samples"] = smokeTimings.GetValueOrDefault(stage + "_samples") + 1;
    }
    private Func<Task>? holdPosterCacheForSmoke;
    private string? lastPosterDecodeFailure;
    private Func<string, int>? smbReadErrorForSmoke;
    private Func<string, int>? smbSignInForSmoke;
    private async Task UntilAsync(Func<bool> condition, string stage, int timeout = 12000)
    {
        var clock = Stopwatch.StartNew();
        while (!condition()) { if (clock.ElapsedMilliseconds > timeout) throw new TimeoutException(stage); await Task.Delay(40); }
        smokeTimings[stage] = Math.Round(clock.Elapsed.TotalMilliseconds, 1);
    }
    private void Check(bool condition, string message)
    {
        if (!condition) throw new InvalidOperationException(message);
        smokeChecks.Add(message);
    }
    private async Task RunSmokeAsync(string report)
    {
        try
        {
            refreshTimer.Stop();
            measureGridPosterStages = Option("--smoke-mode") is "grid-cache" or "cold-grid";
            if (Option("--smoke-mode") == "recovery") { await RunPlaybackRecoverySmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "stream") { await RunStreamSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "rapid-preview") { await RunRapidPreviewSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "rapid-inspector") { await RunRapidInspectorSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "hevc-start") { await RunHevcStartSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "next-video") { await RunNextVideoSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "stream-audio-seek") { await RunStreamAudioSeekSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "input") { await RunInputSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "search-assistant") { await RunSearchAssistantSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "source-watch") { await RunSourceWatchSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "source-recovery") { await RunSourceRecoverySmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "source-startup-save") { await SaveSourceStartupSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "source-startup-restore") { await VerifySourceStartupSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "startup-benchmark")
            {
                Check(CurrentRoot != null && route.Mode == "folder" && collection?.Count > 0, "重新打开已连接素材库并显示已索引素材");
                Check(PlayerElement == null && AuditionElement == null, "只浏览目录时不创建播放器或试听控制条");
                await UntilAsync(() => ActiveView.ContainerFromIndex(VisibleIndex) is FrameworkElement { ActualWidth: > 0 },
                    "重新打开素材库的首张卡片完成布局");
                RecordStartupSmoke("first_card_ms");
                if (MeasureStartupGallery)
                {
                    Check(inspectorEffects == null && inspectorSequence == null, "浏览普通素材时按需初始化工程时间线");
                    await UntilAsync(() => collection?.LoadedAt(VisibleIndex)?.Poster?.PixelWidth > 0,
                        "已索引目录的首张缩略图可见");
                    RecordStartupSmoke("first_poster_ms");
                    await WaitForGridViewportAsync("已索引目录的首屏缩略图齐全", 12000);
                    RecordStartupSmoke("startup_viewport_ms");
                    if (Gallery.ItemsPanelRoot is ItemsWrapGrid panel)
                    {
                        smokeTimings["startup_gallery_containers"] = panel.Children.OfType<GridViewItem>().Count();
                        smokeTimings["startup_gallery_visible"] = panel.LastVisibleIndex - panel.FirstVisibleIndex + 1;
                        smokeTimings["startup_gallery_container_cache_screens"] = panel.CacheLength;
                    }
                }
                await UntilAsync(() => TitleIcon.Source is BitmapImage { PixelWidth: > 0 }, "初次打开时显示素材中心图标");
                if (Option("--smoke-tree-scale") == "enabled") await VerifyLargeFolderTreeAsync();
                await FinishSmokeAsync(report);
                return;
            }
            if (Option("--smoke-mode") == "unc") { await RunUncSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "scan-benchmark") { await RunScanBenchmarkAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "share-login") { await RunShareLoginSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "share-addresses") { await RunShareAddressesSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "large") { await RunLargeSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "resume-view-save") { await SaveResumeViewSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "resume-view-open") { await OpenResumeViewSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "covers") { await RunCoverSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "grid-cache") { await RunGridCacheSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "cold-grid") { await RunColdGridSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "folder-first-screen") { await RunFolderFirstScreenSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "poster-memory") { await VerifyPosterMemoryAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "scroll-cache")
            {
                await ConnectPathAsync(Option("--smoke-samples")!);
                await VerifyAdjacentGridCacheAsync(Roots.Single()["path"]!.ToString());
                await FinishSmokeAsync(report);
                return;
            }
            if (Option("--smoke-mode") == "dense-grid")
            {
                denseDirectPosterStream = Option("--smoke-poster-stream") == "file";
                if (int.TryParse(Option("--smoke-decode-limit"), out var decodeLimit))
                    smokePosterDecodeLimit = Math.Clamp(decodeLimit, 2, 32);
                await ConnectPathAsync(Option("--smoke-samples")!);
                await VerifyDenseGridCacheAsync(Roots.Single()["path"]!.ToString());
                await FinishSmokeAsync(report);
                return;
            }
            if (Option("--smoke-mode") == "scroll-analysis")
            {
                await VerifyScrollingDuringAnalysisAsync(report);
                await FinishSmokeAsync(report);
                return;
            }
            if (Option("--smoke-mode") is "settings" or "settings-reopen")
            {
                await VerifySettingsAsync(Option("--smoke-mode") == "settings-reopen");
                await FinishSmokeAsync(report);
                return;
            }
            if (Option("--smoke-mode") is "ai-queue-save" or "ai-queue-reopen")
            {
                await VerifyOrganizerQueueAsync(Option("--smoke-mode") == "ai-queue-reopen");
                await FinishSmokeAsync(report);
                return;
            }
            if (Option("--smoke-mode") is "assistant" or "assistant-reopen" or "assistant-progress" or "assistant-duplicates" or
                "assistant-templates" or "assistant-templates-reopen" or "assistant-transcript" or "assistant-stream" or "assistant-history")
            {
                await VerifyAssistantAsync(Option("--smoke-mode")!);
                await FinishSmokeAsync(report);
                return;
            }
            if (Option("--smoke-mode") is "organizer" or "organizer-team-reuse")
            {
                await VerifyOrganizerAsync(Option("--smoke-mode") == "organizer-team-reuse");
                await FinishSmokeAsync(report);
                return;
            }
            if (Option("--smoke-mode") == "grid-restore") { await VerifyRestoredGridCacheAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "layout") { await RunInspectorLayoutSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "browser-layout") { await RunBrowserLayoutSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "web-parity") { await RunWebParitySmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "design-formats") { await RunDesignFormatsSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "photoshop-layers") { await RunPhotoshopLayersSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "xcf-preview") { await RunXcfPreviewSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "clip-preview") { await RunClipPreviewSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "affinity-preview") { await RunAffinityPreviewSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "procreate-preview") { await RunProcreatePreviewSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "procreate-timelapse") { await RunProcreateTimelapseSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "raster-layers") { await RunRasterLayersSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "sketch-artboards") { await RunSketchArtboardsSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "fig-artboards") { await RunFigmaArtboardsSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "idml-offline") { await RunIdmlOfflineSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "idml-links") { await RunIdmlLinksSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "xd-artboards") { await RunXdArtboardsSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "photoshop-canvas") { await RunPhotoshopCanvasSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "after-effects-timeline") { await RunAfterEffectsTimelineSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "after-effects-composition") { await RunAfterEffectsCompositionSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "after-effects-render-real") { await RunAfterEffectsRenderSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "premiere-timeline") { await RunPremiereTimelineSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "premiere-frame-real") { await RunPremiereFrameSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "premiere-sequence-real") { await RunPremiereSequenceSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "fcpxml-timeline") { await RunFinalCutTimelineSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "resolve-timeline") { await RunResolveTimelineSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "document-pages") { await RunDocumentPagesSmokeAsync(); await FinishSmokeAsync(report); return; }
            var drawingMode = Option("--smoke-mode");
            if (drawingMode is "dxf-layouts" or "dwg-layouts")
            { await RunCadLayoutsSmokeAsync(drawingMode[..3]); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "coreldraw") { await RunCorelDrawSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "animate-scenes") { await RunAnimateScenesSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "animate-keyframes") { await RunAnimateScenesSmokeAsync(verifyFrames: true); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "indesign-pages") { await RunInDesignPagesSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "indesign-rendered") { await RunInDesignRenderedSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "illustrator-native") { await RunIllustratorNativeSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "illustrator-artboards") { await RunIllustratorArtboardsSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "image-animation") { await RunImageAnimationSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "professional-stills") { await RunProfessionalStillsSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "blender-preview") { await RunBlenderPreviewSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "cinema4d-preview") { await RunCinema4dPreviewSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "mesh-preview") { await RunMeshPreviewSmokeAsync(); await FinishSmokeAsync(report); return; }
            var animationMode = Option("--smoke-mode");
            if (animationMode is "fbx-animation" or "gltf-animation" or "usd-animation")
            {
                await RunMeshAnimationSmokeAsync(animationMode);
                await FinishSmokeAsync(report);
                return;
            }
            if (Option("--smoke-mode") == "gltf-preview") { await RunGltfPreviewSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "project-motion") { await RunProjectMotionSmokeAsync(); await FinishSmokeAsync(report); return; }
            if (Option("--smoke-mode") == "restore")
            {
                Check(route.Folder == "品牌项目/风光" && collection?.Count == 6 && chosen.Count == 1, "重启恢复已连接目录和选中素材");
                Check(thumbnailSize == 244 && cardFields["dimensions"] && cardFields["size"] && sidebarWidth == 252 && inspectorWidth == 320,
                    "重启恢复分栏宽度、缩略图大小和卡片显示项");
                Check(folderSort == "count-asc", "重启恢复文件夹独立排序方式");
                Check(PinnedFoldersPanel.Visibility == Visibility.Visible &&
                    PinnedFolders.ItemsSource is PinnedFolderRow[] { Length: 1 } pins &&
                    pins[0].Pin == new FolderPin(route.Source, "品牌项目/风光") && pins[0].CanOpen,
                    "重启恢复个人固定的深层项目目录");
                Check(SmartFolderList.ItemsSource is SmartFolder[] { Length: 1 } saved &&
                    saved[0].Rule is { Folder: "品牌项目/风光", Search: "智能文件夹验收", Kind: "image",
                        Filters: { Extensions.Length: > 0, MinSize: > 0, MaxSize: > 0, ModifiedFrom: not null, ModifiedThrough: not null } },
                    "重启恢复智能文件夹保存的目录、关键词和高级筛选");
                Check(appIcon == "dark" && Math.Abs(directoryRatio - 0.53) < 0.001, "重启恢复应用图标和目录区域比例");
                await UntilAsync(() => preferredPreviewHeight == 258 && Math.Abs(PreviewWell.ActualHeight - 258) <= 1, "重启恢复自定义预览高度");
                await FinishSmokeAsync(report); return;
            }
            if (Option("--smoke-mode") == "restore-library")
            {
                var expected = Option("--smoke-samples");
                Check(expected != null && route.Mode == "folder" && Roots.Count() > 1 &&
                    string.Equals(route.Source, expected, StringComparison.OrdinalIgnoreCase),
                    "退出前在聚合视图时重启仍默认打开最近的素材库");
                Check(ConnectButton.Visibility == Visibility.Collapsed && LibraryTabStrip.Visibility == Visibility.Visible &&
                    LibraryTabs.SelectedItem is TabViewItem currentTab && Equals(currentTab.Tag, route.Source),
                    "多库场景选中当前素材库标签页");
                await VerifyLibraryTabSwitchingAsync();
                await FinishSmokeAsync(report); return;
            }
            if (Option("--smoke-mode") == "restore-library-tabs")
            {
                await VerifyRestoredLibraryTabsAsync(Option("--smoke-samples")!);
                await FinishSmokeAsync(report); return;
            }
            if (Option("--smoke-mode") == "legacy")
            {
                Check(route.Mode == "folder" && route.Folder == "品牌项目/风光" && route.Recursive && route.Sort == "size" && collection?.Count == 6, "首次启动读取旧版目录、范围和素材排序");
                Check(ListModeButton.IsChecked == true && thumbnailSize == 232 && sidebarWidth == 248 && inspectorWidth == 330 && !cardFields["tags"] && cardFields["duration"], "首次启动读取旧版视图、分栏、缩略图和卡片字段");
                Check(folderSort == "name-desc" && expanded.Contains(FolderKey(new BrowseRoute("folder", route.Source, "目录排序"))), "首次启动读取旧版目录排序及独立分支的展开偏好");
                Check(preferredPreviewHeight == null, "旧版工作区使用自动预览高度");
                await FinishSmokeAsync(report); return;
            }
            var samples = Option("--smoke-samples") ?? throw new ArgumentException("缺少测试素材目录");
            Check(ConnectButton.Visibility == Visibility.Visible && EmptyState.Visibility == Visibility.Visible &&
                SidebarPane.Visibility == Visibility.Collapsed && InspectorPane.Visibility == Visibility.Collapsed,
                "首次启动只显示中央连接引导");
            await ConnectPathAsync(samples);
            await UntilAsync(() => collection?.Count >= 230 && !loading, "扫描隔离素材库");
            Check(collection!.Count >= 230 && CurrentRoot != null, "真实 WinUI 窗口连接并索引素材");
            Check(ConnectButton.Visibility == Visibility.Collapsed && LibraryTabs.SelectedItem is TabViewItem firstTab &&
                Equals(firstTab.Tag, route.Source),
                "连接后隐藏引导并在工具栏显示当前库");
            var source = route.Source;
            VerifyWindowScaling();
            await VerifyFolderCountAlignmentAsync(source);
            await NavigateAsync(new("folder", source, "目录排序/目录2"));
            string[] FolderOrder() => folders.Single(entry => entry.Value.Source == source && entry.Value.Folder == "目录排序").Key.Children
                .Select(child => folders[child].Folder.Split('/')[^1]).ToArray();
            SetFolderSort("name-asc");
            Check(FolderOrder().SequenceEqual(["目录2", "目录10"]), "文件夹名称按自然数字顺序排列");
            SetFolderSort("name-desc");
            Check(FolderOrder().SequenceEqual(["目录10", "目录2"]), "文件夹名称降序");
            SetFolderSort("count-desc");
            Check(FolderOrder().SequenceEqual(["目录10", "目录2"]), "文件夹按素材数量降序");
            SetFolderSort("count-asc");
            Check(FolderOrder().SequenceEqual(["目录2", "目录10"]), "文件夹按素材数量升序");
            var parent = new BrowseRoute("folder", source, "品牌项目");
            await NavigateAsync(parent);
            var direct = ((FolderEntry[])DirectFolders.ItemsSource).ToDictionary(entry => entry.Name);
            Check(collection?.Count == 0 && DirectFolderPanel.Visibility == Visibility.Visible &&
                direct.Count == 3 && direct["空目录"].CountText == "0" && direct["风光"].Folder == "品牌项目/风光",
                "关闭子文件夹素材时在中央显示直属文件夹，包括空目录");
            await NavigateAsync(parent with { Recursive = true });
            Check(collection?.Count == 236 && DirectFolderPanel.Visibility == Visibility.Visible, "递归浏览时子文件夹和素材分区同时可用");
            Check(ReferenceEquals(Gallery.Header, DirectFolderPanel), "子文件夹与素材共用浏览视口");
            await NavigateAsync(new("folder", source, direct["空目录"].Folder));
            Check(collection?.Count == 0 && route.Folder == "品牌项目/空目录", "可进入空文件夹并保持目录位置");
            await NavigateAsync(new("folder", source, Recursive: true));
            await service!.ActionAsync("shared-enable", new { root = CurrentRoot!["id"]!.GetValue<long>() });
            await using var colleague = new LibraryService(Path.Combine(Path.GetDirectoryName(service.DataDirectory)!, "colleague"));
            await colleague.Ready;
            var colleagueScan = await colleague.ActionAsync("scan-start", new { path = source });
            while (colleagueScan["running"]?.GetValue<bool>() == true)
            {
                await Task.Delay(100);
                colleagueScan = await colleague.CallAsync("scan_status", new { id = colleagueScan["id"]!.ToString() });
            }
            var target = new BrowseRoute("folder", source, "品牌项目/风光", Sort: "name");
            await NavigateAsync(target);
            Check(collection!.Count == 6, "目录与名称排序正确");
            var first = collection.Row(0);
            ActiveView.SelectedItems.Add(first); RenderSelection(first);
            await UntilAsync(() => first.Poster != null && PreviewImage.Source != null, "图片预览");
            await UntilAsync(() => Gallery.ContainerFromIndex(0) is GridViewItem { ContentTemplateRoot: Grid card } &&
                card.Children.FirstOrDefault() is Border { Tag: MediaAsset asset, Child: SquareThumbnailGrid cover } &&
                ReferenceEquals(asset, first) &&
                cover.Children.OfType<Microsoft.UI.Xaml.Shapes.Rectangle>()
                    .Any(shape => shape.Fill is ImageBrush brush && ReferenceEquals(brush.ImageSource, first.CardPoster)),
                "卡片画刷与悬停标识绑定到同一素材");
            Check(PreviewHeading.Text == "预览与详情" && PreviewWell.Visibility == Visibility.Visible &&
                first.CardFormatVisibility == Visibility.Visible, "选中素材时显示预览与独立格式角标");
            SetCardField("dimensions", true);
            SetCardField("size", true);
            await UntilAsync(() => first.CardExtra.Contains("1920 × 1080"), "按需读取卡片尺寸");
            Check(first.CardExtra.Contains("KB") && first.CardExtra.Contains("1920 × 1080"), "卡片显示缓存文件大小与图片尺寸");
            ThumbnailSlider.Value = 244;
            await UntilAsync(() => Gallery.ItemsPanelRoot is Microsoft.UI.Xaml.Controls.ItemsWrapGrid panel && panel.ItemWidth == 256, "调整缩略图网格尺寸");
            Check(chosen.ContainsKey(first.Path), "缩放保留当前选择");
            ChangePaneWidth(true, 252);
            ChangePaneWidth(false, 320);
            await UntilAsync(() => BodyGrid.ColumnDefinitions[0].ActualWidth == 252 && BodyGrid.ColumnDefinitions[4].ActualWidth == 320, "调整分栏宽度");
            ChangePreviewHeight(258);
            var screenWidth = AppWindow.Size.Width;
            AppWindow.Resize(new Windows.Graphics.SizeInt32(760, AppWindow.Size.Height));
            await UntilAsync(() => BodyGrid.ColumnDefinitions[4].ActualWidth < 320, "窄窗口临时收缩分栏");
            AppWindow.Resize(new Windows.Graphics.SizeInt32(screenWidth, AppWindow.Size.Height));
            await UntilAsync(() => BodyGrid.ColumnDefinitions[4].ActualWidth == 320, "扩大窗口恢复分栏偏好");
            await SelectAllAsync();
            Check(chosen.Count == 6 && BatchTagsButton.Visibility == Visibility.Visible, "选中当前范围全部素材并显示批量操作");
            await SelectPositionsAsync([0], 0, additive: false);
            Check(chosen.Count == 1 && selected?.Path == first.Path, "原生网格选择与右侧预览联动");
            FolderSearch.Text = "风光"; treeSignature = ""; BuildTree();
            Check(FolderTree.RootNodes.Count == 1 && collection.Count == 6 && chosen.Count == 1, "目录搜索保持素材范围与选择");
            var previous = CaptureRoute(); history.Remember(previous);
            await NavigateAsync(target with { Search = "无匹配结果" });
            Check(collection!.Count == 0, "素材搜索空结果");
            var back = history.Travel(-1)!; await NavigateAsync(back, travel: true);
            Check(collection!.Count == 6 && chosen.ContainsKey(first.Path), "后退恢复目录、排序与选择");
            TagsBox.Text = "风景, 已审";
            await UntilAsync(() => selected != null && drafts.ContainsKey(DraftKey(selected)), "标签输入事件");
            await SaveTagsAsync();
            Check(selected?.Tags.Contains("已审") == true && !drafts.ContainsKey(DraftKey(selected!)), "标签经真实共享数据层保存并刷新");
            ToggleTagSearch(this, new RoutedEventArgs());
            TagSearch.Text = "已审";
            await UntilAsync(() => TagsList.ItemsSource is SidebarTag[] { Length: 1 } matches && matches[0].Name == "已审" &&
                int.TryParse(matches[0].Count, out var count) && count > 0 && TagSearch.Visibility == Visibility.Visible,
                "标签可独立查找并显示使用数量");
            ToggleTagSearch(this, new RoutedEventArgs());
            TagsBox.Text = "风景, 已审, 待整理";
            RefreshTagEditor();
            Check(selected != null && drafts.GetValueOrDefault(DraftKey(selected))?.Text.Contains("待整理") == true &&
                TagsBox.Text.Contains("待整理"), "同一轮的后台刷新保留刚输入的标签草稿");
            var colleaguePage = await colleague.CallAsync("items", new { recursive = 1, search = first.Name });
            var colleagueRow = colleaguePage["files"]!.AsArray().Single()!;
            await colleague.ActionAsync("tags", new { ids = new[] { colleagueRow["id"]!.GetValue<long>() }, tags = new[] { "同事已选" } });
            await UntilAsync(() => selected?.Tags.Contains("同事已选") == true, "共享目录标签自动更新");
            Check(TagsBox.Text.Contains("待整理") && drafts.Count > 0, "同事更新标签时保留未提交草稿");
            await SaveTagsAsync();
            Check(selected?.Tags.Contains("同事已选") == true && selected.Tags.Contains("待整理"), "两份独立索引的标签修改合并成功");
            await SelectPositionsAsync([0, 1], 1, false);
            Check(TagsEditor.Visibility == Visibility.Visible && SaveTagsButton.Content?.ToString() == "追加标签", "多选可直接在右栏追加标签");
            TagsBox.Text = "同事";
            Check(SuggestedTags().Contains("同事已选"), "标签建议按输入尾段匹配已有标签");
            InsertTagSuggestion("同事已选");
            await UntilAsync(() => drafts.GetValueOrDefault(tagIdentity)?.Text.Contains("同事已选") == true, "标签建议插入草稿");
            await SaveTagsAsync();
            Check(chosen.Count == 2 && chosen.Values.All(asset => asset.Tags.Contains("同事已选")) && chosen.Values.Any(asset => asset.Tags.Contains("待整理")), "批量追加保留每项已有标签");
            var clipboardTags = await ReadClipboardTagsAsync(CreateTagClipboardData(["批次标记", "拍摄"]).GetView());
            Check(clipboardTags.SequenceEqual(["批次标记", "拍摄"]), "标签剪贴板保留多项标签");
            await ApplyTagOperationAsync(clipboardTags, remove: false);
            Check(chosen.Count == 2 && chosen.Values.All(asset => SplitTags(asset.Tags).Contains("批次标记")) &&
                chosen.Values.Any(asset => SplitTags(asset.Tags).Contains("待整理")), "粘贴向多项追加并保留原标签");
            await colleague.ActionAsync("tags", new { ids = new[] { colleagueRow["id"]!.GetValue<long>() }, tags = new[] { "同事后来添加" } });
            await UntilAsync(() => !loading && TagsBox.IsEnabled, "批量移除前所选素材可编辑");
            await ApplyTagOperationAsync(["批次标记", "拍摄"], remove: true);
            Check(chosen.Count == 2 && chosen.Values.All(asset => !SplitTags(asset.Tags).Intersect(clipboardTags).Any()) &&
                chosen.Values.Any(asset => SplitTags(asset.Tags).Contains("同事后来添加")), "批量移除仅删除指定标签并保留同事的新标签");
            await UntilAsync(CanRateSelection, "多选素材可设置评分");
            var ratingMenu = new List<MenuFlyoutItemBase>();
            FillRatingMenu(ratingMenu);
            Check(ratingMenu.OfType<ToggleMenuFlyoutItem>().Count(item => item.IsEnabled) == 6,
                "原生菜单提供五个星级和清除评分");
            await ApplyRatingAsync(tagTargets, 4);
            Check(chosen.Count == 2 && chosen.Values.All(asset => asset.Rating == 4), "原生批量评分保存两项");
            await UntilAsync(() => RatingButton.Content?.ToString()?.Contains("★★★★") == true, "右栏显示共同星级");
            var refreshedPeer = await colleague.CallAsync("items", new { recursive = 1, search = first.Name });
            var peerId = refreshedPeer["files"]!.AsArray().Single()!["id"]!.GetValue<long>();
            await colleague.ActionAsync("rating", new { ids = new[] { peerId }, rating = 2 });
            await UntilAsync(() => chosen.Values.Any(asset => asset.Rating == 2), "同事修改星级后本机自动刷新");
            Check(RatingButton.Content?.ToString() == "评分混合", "多选显示不同星级");
            var beforeRatingFilter = route;
            await NavigateAsync(route with { Filters = route.Filters with { Rating = "4+" } });
            Check(collection?.Count == 1 && collection.Row(0).Rating == 4, "目录浏览可按最低星级筛选");
            await NavigateAsync(beforeRatingFilter);
            await SelectPositionsAsync([0], 0, false);
            FavoriteButton.IsChecked = true;
            await service!.ActionAsync("update", new { id = selected!.Id, favorite = true, expected_paths = ExpectedPaths([selected]) });
            await NavigateAsync(new("favorite"));
            await UntilAsync(() => collection?.Count == 1, "收藏索引");
            Check(collection!.Row(0).Path == first.Path, "个人收藏复用原有本机索引");
            await SelectPositionsAsync([0], 0, false);
            await LocateSourceFolderAsync(collection.Row(0));
            Check(route.Source == source && route.Folder == target.Folder && !route.Recursive &&
                chosen.Count == 1 && selected?.Path == first.Path &&
                ActiveView.SelectedItem is MediaAsset located && located.Path == first.Path,
                "从收藏定位到原素材的子目录并选中文件");
            await NavigateAsync(history.Travel(-1)!, travel: true);
            Check(route.Mode == "favorite" && selected?.Path == first.Path, "返回收藏并恢复选择");
            await NavigateAsync(new("folder", source, "快速预览", Sort: "name"));
            var browse = collection!;
            Check(browse.LoadedAt(160) == null && browse.LoadedAt(159)?.Kind == "image", "快速预览准备了实际图片的分段边界");
            await SelectPositionsAsync([159], 159, false);
            await OpenQuickPreviewAsync();
            await UntilAsync(() => quickPreview?.StillImageReady == true, "打开分页末尾的真实图片");
            await UntilAsync(() => quickPreview?.NearbyImageReady == true, "主视口以外的附近素材能显示缩略图");
            Check(quickPreview?.NearbyIndices.SequenceEqual(Enumerable.Range(121, 41)) == true,
                $"附近素材与 Web 同样支持 41 项，跨页读索引但不挤占主视口缓存（读到 {quickPreview?.NearbyIndices.Count ?? 0} 项，主视图已换页 {browse != collection}）");
            await MoveQuickPreviewAsync(1);
            await UntilAsync(() => quickPreview?.Asset?.Index == 160 && quickPreview.StillImageReady, "浏览未缓存分段首张图片");
            await MoveQuickPreviewAsync(-1);
            Check(quickPreview?.Asset?.Index == 159 && selected?.Index == 159 && browse.LoadedAt(160) == null,
                "快速预览跨段前进后退且保持主浏览窗口的选择和缓存");
            quickPreview?.Close();
            await NavigateAsync(new("folder", source, "播放测试", Sort: "name"));
            var video = collection!.LoadedRows.Single(row => row.Kind == "video");
            SetCardField("duration", true);
            await UntilAsync(() => video.CardExtra.Contains("0:04"), "按需读取视频时长");
            AimHover(video, 0.25);
            await UntilAsync(() => video.HoverTime == "0:01" && video.CardPoster?.PixelWidth > 0, "悬停播放 25% 帧");
            AimHover(video, 0.75);
            await UntilAsync(() => video.HoverTime == "0:03" && video.CardPoster?.PixelWidth > 0, "悬停播放 75% 帧");
            ClearHover();
            Check(video.HoverTime == "" && video.CardPoster == video.Poster && hoverFrames.Count >= 2, "抽帧随鼠标位置切换，离开恢复封面");
            ActiveView.SelectedItems.Add(video); RenderSelection(video);
            await UntilAsync(() => player?.PlaybackSession.NaturalDuration.TotalSeconds > 1, "原生视频准备");
            TogglePlayback();
            await UntilAsync(() => player?.PlaybackSession.Position.TotalMilliseconds > 200, "原生视频推进");
            Check(player!.PlaybackSession.PlaybackState == MediaPlaybackState.Playing, "MediaPlayerElement 实际播放视频");
            await OpenQuickPreviewAsync();
            await UntilAsync(() => quickPreview?.ActivePlayer?.PlaybackSession.NaturalDuration.TotalSeconds > 1, "快速预览准备原生视频");
            Check(PlayerElement is { MediaPlayer: null } && quickPreview?.ActivePlayer == player, "快速预览接管侧栏的原生播放器");
            quickPreview!.ActivePlayer!.Play();
            await UntilAsync(() => quickPreview?.ActivePlayer?.PlaybackSession.Position.TotalMilliseconds > 100, "快速预览实际播放视频");
            quickPreview?.Close();
            Check(PlayerElement?.MediaPlayer == player, "关闭快速预览把同一个播放器交还侧栏");
            player.Play();
            PlayerElement!.IsFullWindow = true;
            if (AppWindow.Presenter is OverlappedPresenter presenter) presenter.Maximize();
            await Task.Delay(500);
            var position = player.PlaybackSession.Position;
            await Task.Delay(350);
            Check(PlayerElement.IsFullWindow && player.PlaybackSession.Position > position, "最大化与全窗口播放持续推进");
            PlayerElement!.IsFullWindow = false;
            if (AppWindow.Presenter is OverlappedPresenter restored) restored.Restore();
            player.Pause(); player.PlaybackSession.Position = TimeSpan.FromSeconds(1.8);
            await UntilAsync(() => player?.PlaybackSession.Position.TotalSeconds > 1.5, "原生视频定位");
            var audio = collection.LoadedRows.Single(row => row.Kind == "audio");
            ActiveView.SelectedItems.Clear(); ActiveView.SelectedItems.Add(audio); RenderSelection(audio);
            await UntilAsync(() => player?.PlaybackSession.NaturalDuration.TotalSeconds > 1, "原生音频准备");
            TogglePlayback(); await UntilAsync(() => player?.PlaybackSession.Position.TotalMilliseconds > 150, "原生音频推进");
            Check(player!.PlaybackSession.PlaybackState == MediaPlaybackState.Playing, "MediaPlayerElement 实际播放音频");
            await RunCompatibleSmokeAsync(source);
            await RunTrashMediaSmokeAsync(video, audio);
            await RunOfflineSmokeAsync(source, first.Path);
            await RunSharedStatusSmokeAsync();
            await NavigateAsync(target);
            var recyclable = collection!.Row(5);
            await RecycleRowsAsync([recyclable]);
            Check(!File.Exists(recyclable.Path), "素材移动到共享回收站");
            await NavigateAsync(new("trash"));
            Check(collection!.Count == 1 && collection.Row(0).IsTrash, "WinUI 回收站读取实际记录");
            await RestoreRowsAsync([collection.Row(0)]);
            Check(File.Exists(recyclable.Path), "共享回收站还原原文件");
            await VerifyPermanentRemovalAsync(source);
            FolderSearch.Text = ""; treeSignature = "";
            await NavigateAsync(new("folder", source, "品牌项目"));
            await UntilAsync(() => DirectFolders.ItemsSource is FolderEntry[] entries &&
                entries.Any(entry => entry.Name == "风光" && entry.Cover != null), "文件夹卡片复用已有缩略图封面");
            await NavigateAsync(target);
            await UntilAsync(() => FolderOverviewImage.Visibility == Visibility.Visible &&
                FolderOverviewImage.Source is Microsoft.UI.Xaml.Media.Imaging.BitmapImage { PixelWidth: > 0 },
                "目录概览显示已有缓存封面");
            var cover = collection!.Row(0); ActiveView.SelectedItems.Add(cover); RenderSelection(cover);
            Check(FolderOverviewImage.Visibility == Visibility.Collapsed, "选择素材后切换为素材预览");
            await UntilAsync(() => PreviewImage.Source != null, "还原后图片预览");
            RootGrid.RequestedTheme = ElementTheme.Dark; await Task.Delay(150);
            Check(RootGrid.ActualTheme == ElementTheme.Dark, "深色主题切换");
            RootGrid.RequestedTheme = ElementTheme.Light;
            await VerifyAppearanceAsync();
            await VerifySmartFoldersAsync();
            SetFolderPin(new FolderPin(source, "品牌项目/风光"), true);
            await PersistAsync();
            var workspace = await service.CallAsync("workspace");
            Check(workspace["route"]?["Source"]?.ToString() == source, "工作区保存素材目录身份");
            await colleague.DisposeAsync();
            await FinishSmokeAsync(report);
        }
        catch (Exception error) { await SmokeFailureAsync(error); }
    }

    private async Task RunPlaybackRecoverySmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples")!);
        var clip = collection!.LoadedRows.Single(row => row.Name == "恢复播放.mp4");
        await SelectPositionsAsync([clip.Index], clip.Index, false);
        await UntilAsync(() => player?.PlaybackSession.CanSeek == true && PlayerElement?.Visibility == Visibility.Visible, "原片已打开，可定位");
        Check(inspectorSource?.Mode == "original", "验证从原片直放进入");
        player!.Volume = 0;
        player.PlaybackSession.Position = TimeSpan.FromSeconds(5);
        player.Play();
        await UntilAsync(() => player?.PlaybackSession.Position.TotalSeconds > 5.2, "原片已在中段播放");
        var prior = player;
        var resume = player.PlaybackSession.Position.TotalSeconds;
        await simulatePlaybackFailure!("隔离测试中模拟系统在中途报告解码失败", null);
        await UntilAsync(() => player != prior && inspectorCompatible && PlayerElement?.Visibility == Visibility.Visible, "播放器回退就绪", 30000);
        Check(inspectorSource?.Mode is "stream-encode" or "file" &&
            playbackSmokeErrors.All(error => !error.StartsWith("stream-copy", StringComparison.Ordinal)),
            $"中途解码失败使用重新编码的兼容源（{inspectorSource?.Mode}）");
        var resumed = inspectorPlayback!.Position.TotalSeconds;
        Check(Math.Abs(resumed - resume) < 1, $"兼容播放器定位到原位置附近（{resume:F2} → {resumed:F2}秒）");
        await UntilAsync(() => inspectorPlayback?.Position.TotalSeconds > resumed + 0.15 &&
            player?.PlaybackSession.PlaybackState == MediaPlaybackState.Playing, "定位后自动恢复播放", 4500);
        var cameraClip = collection.LoadedRows.Single(row => row.Name == "十位四二二.mp4");
        var metadata = await ReadMetadataAsync(cameraClip, interactive: true);
        Check(metadata["pixel_format"]?.ToString() == "yuv422p10le", "正确识别 10 位 4:2:2 取样");
        await SelectPositionsAsync([cameraClip.Index], cameraClip.Index, false);
        await UntilAsync(() => inspectorCompatible && PlayerElement?.Visibility == Visibility.Visible, "打开 10 位 4:2:2 样片");
        Check(inspectorSource?.Mode == "stream-encode" && playbackSmokeErrors.Count(error => error.StartsWith("original", StringComparison.Ordinal)) == 1,
            "已知不兼容的样片直接进入分段解码");
        player!.Volume = 0;
        player.Play();
        await UntilAsync(() => inspectorSource?.Mode == "stream-encode" &&
            player?.PlaybackSession.Position.TotalSeconds > 0.2, "10 位 4:2:2 样片走解码兼容路径并实际播放");

        const int noAudioOutput = unchecked((int)0xC00D4E84);
        var lease = inspectorSource!.Lease;
        Check(lease != null, "模拟音频设备中断前已持有预览流");
        await simulatePlaybackFailure!("", noAudioOutput);
        Check(inspectorPlayback == null && Notice.Message.Contains("音频输出不可用", StringComparison.Ordinal) &&
            playbackSmokeErrors.Last().Contains("0xC00D4E84", StringComparison.Ordinal),
            "音频设备不可用时停止回退，提示设备错误并记录系统诊断码");
        var release = Stopwatch.StartNew();
        while ((await service!.CallAsync("stream-status", new { lease }))["active"]?.GetValue<bool>() == true)
        {
            if (release.ElapsedMilliseconds > 1500) throw new TimeoutException("设备故障后仍持有旧预览流");
            await Task.Delay(40);
        }
        Check(true, "设备故障关闭播放器并释放旧预览流");
    }

    private async Task RunHevcStartSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples")!);
        var clip = collection!.LoadedRows.Single(row => row.Name == "高分辨率 HEVC.mp4");
        var info = await ReadMetadataAsync(clip, interactive: true);
        Check(info["codec"]?.ToString() == "hevc" && info["width"]?.GetValue<int>() == 3840 &&
            info["pixel_format"]?.ToString() == "yuv420p10le" && info["preview_mode"]?.ToString() == "stream-encode",
            "样本为 4K 10 位 HEVC 并使用兼容播放");
        var clock = Stopwatch.StartNew();
        await SelectPositionsAsync([clip.Index], clip.Index, false);
        await UntilAsync(() => inspectorPlayback is { Ready: true, Source.Mode: "stream-encode" } &&
            player?.PlaybackSession.NaturalVideoWidth == 1280, "4K HEVC 准备好兼容播放");
        smokeTimings["hevc_ready_ms"] = clock.Elapsed.TotalMilliseconds;
        player!.Volume = 0;
        inspectorPlayback!.SetPlaying(true);
        await UntilAsync(() => player.PlaybackSession.Position.TotalMilliseconds > 210, "4K HEVC 正式播放");
        smokeTimings["hevc_play_ms"] = clock.Elapsed.TotalMilliseconds;
        var status = await service!.CallAsync("stream-status", new { lease = inspectorPlayback.Source?.Lease });
        Check(status["active"]?.GetValue<bool>() == true && status["complete"]?.GetValue<bool>() == false,
            "视频可在整段转码完成前播放");
    }

    private async Task RunNextVideoSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples")!);
        await NavigateAsync(route with { Sort = "name" });
        var source = collection!;
        var index = source.LoadedRows.Single(row => row.Name == "并行首段.mp4").Index;
        var rows = await source.ReadPositionsAsync(Enumerable.Range(index, 3), closing.Token);
        Check(rows.Count == 3 && rows.All(row => row.Kind == "video"), "模拟 NAS 含连续的兼容视频");
        foreach (var row in rows) await ReadMetadataAsync(row, interactive: true);
        await SelectPositionsAsync([index], index, false);
        await OpenQuickPreviewAsync();
        var preview = quickPreview!;
        await UntilAsync(() => preview.PlaybackPosition.TotalMilliseconds > 210, "当前视频已播放");
        // 两版用同样的停留时间，再向右切换到下一条。
        var dwell = int.TryParse(Option("--smoke-neighbor-dwell-ms"), out var parsed) ? Math.Clamp(parsed, 0, 4500) : 1450;
        if (Option("--smoke-neighbor-skip-ready") == "enabled")
            await UntilAsync(() => preview.PreparedNeighborLease != null, "已开始后台准备");
        await Task.Delay(dwell);
        var prepared = preview.PreparedNeighborPlayer;
        var previousLease = preview.PreparedNeighborLease;
        smokeTimings["neighbor_lease_before_switch"] = preview.PreparedNeighborLease == null ? 0 : 1;
        smokeTimings["neighbor_paused_player_before_switch"] = prepared == null ? 0 : 1;
        var wasPaused = prepared?.PlaybackSession.PlaybackState == MediaPlaybackState.Paused &&
            prepared.PlaybackSession.Position.TotalMilliseconds < 100;
        var watch = Stopwatch.StartNew();
        await MoveQuickPreviewAsync(1);
        await UntilAsync(() => preview.Asset?.Index == index + 1 && preview.ActivePlayer?.PlaybackSession.NaturalVideoWidth > 0 &&
            preview.PlaybackPosition.TotalMilliseconds > 210, "下一段从片头播放");
        smokeTimings["neighbor_play_ms"] = watch.Elapsed.TotalMilliseconds;
        Check(preview.PlaybackPosition.TotalSeconds < 3, "下一段开播位置正确");
        var reused = prepared != null && ReferenceEquals(prepared, preview.ActivePlayer);
        smokeTimings["neighbor_player_reused"] = reused ? 1 : 0;
        if (prepared != null)
        {
            Check(reused, "切换时直接使用已准备的 Windows 播放器");
            Check(wasPaused, "后台准备保持暂停在片头");
        }
        else
        {
            Check(!reused, "目标尚未准备好时按正常流程打开");
            if (previousLease != null)
                Check(preview.ActivePlaybackLease == previousLease &&
                      (await service!.CallAsync("stream-status", new { lease = previousLease }))["active"]?.GetValue<bool>() == true,
                    "更换未就绪播放器时复用同一个分段地址");
        }
        Check(selected?.Index == index, "预览向右切换保留主窗口选择");
        await UntilAsync(() => preview.PreparedNeighborLease != null, "继续播放时准备下一条会话");
        var lease = preview.PreparedNeighborLease;
        var playingLease = preview.ActivePlaybackLease;
        preview.Close();
        var deadline = Stopwatch.StartNew();
        foreach (var closingLease in new[] { lease, playingLease })
        {
            while ((await service!.CallAsync("stream-status", new { lease = closingLease }))["active"]?.GetValue<bool>() == true &&
                   deadline.ElapsedMilliseconds < 1500) await Task.Delay(40);
            Check((await service!.CallAsync("stream-status", new { lease = closingLease }))["active"]?.GetValue<bool>() == false,
                closingLease == lease ? "关闭快速预览释放未使用的后台会话" : "关闭快速预览释放正在播放的分段地址");
        }
    }

    private async Task RunSearchAssistantSmokeAsync()
    {
        var source = Option("--smoke-samples") ?? throw new ArgumentException("缺少搜索测试素材");
        var first = Path.Combine(source, "样本甲");
        var second = Path.Combine(source, "样本乙");
        await ConnectPathAsync(first);
        await ConnectPathAsync(second);
        await NavigateAsync(new("folder", first, "项目甲", Sort: "name"));
        var local = collection!.LoadedRows.Single(row => row.Name == "澄碧湖现场.txt");
        await service!.ActionAsync("tags", new { ids = new[] { local.Id }, tags = new[] { "航拍镜头" }, expected_paths = ExpectedPaths([local]) });
        await ReloadAsync();
        SearchBox.Text = "澄碧湖";
        await ChangeSearchAsync();
        SearchBox.Text = "航拍镜头  澄碧湖";
        await ChangeSearchAsync();
        Check(collection?.Count == 1 && collection.LoadedRows.Single().Path == local.Path,
            "当前目录可用文件名与标签的多个关键词组合查找");
        var back = history.Travel(-1);
        Check(back is { Search: "", Folder: "项目甲" }, "逐步输入的新词共用一条搜索历史");
        await NavigateAsync(back!, travel: true);
        SearchBox.Text = "航拍镜头  澄碧湖";
        await ChangeSearchAsync("subfolders");
        Check(collection?.Count == 2 && (string)SearchScopeButton.Content == "含子文件夹", "可在当前目录及子文件夹中查找");
        await ChangeSearchAsync("library");
        Check(collection?.Count == 3 && (string)SearchScopeButton.Content == "当前素材库", "可在当前素材库的所有目录中查找");
        await ChangeSearchAsync("all");
        Check(collection?.Count == 4 && collection.LoadedRows.Select(row => row.Root).Distinct().Count() == 2 &&
            SearchAssistantButton.Visibility == Visibility.Visible, "搜索两个模拟 NAS 素材库并显示助手入口");
        Check(route.ListingSort == "relevance" && collection?.LoadedAt(0)?.Path != local.Path &&
            RelevanceSortItem.IsSelected, "搜索默认把命中文件名的素材排在只部分命中的素材前");
        SortBox.SelectedItem = SortBox.Items.OfType<ComboBoxItem>().Single(item => Equals(item.Tag, "size"));
        await UntilAsync(() => route.ListingSort == "size" && !loading, "搜索中仍可按文件大小排列");
        await ClearSearchAsync();
        Check(route.Search.Length == 0 && route.ListingSort == "name" && RelevanceSortItem.Visibility == Visibility.Collapsed,
            "清空关键词后恢复文件夹的原排序");
        SearchBox.Text = "航拍镜头  澄碧湖";
        await ChangeSearchAsync("all");
        PressAssistantButton(SearchAssistantButton);
        await UntilAsync(() => assistantWindow?.Content is FrameworkElement content &&
            FindDialogButton(content, "取消引用") != null, "助手显示已引用的搜索条件");
        var assistant = assistantWindow!;
        var assistantRoot = (FrameworkElement)assistant.Content;
        await NavigateAsync(new("folder", second, Search: "其他现场", Recursive: true));
        Check(collection?.Count == 1 && collection.LoadedRows.Single().Name == "其他现场.txt", "主窗口已切到另一个搜索范围");
        Controls<TextBox>(assistantRoot).Single(field => field.AcceptsReturn).Text = "现场";
        await UntilAsync(() => FindDialogButton(assistantRoot, "本机查找") != null, "引用范围可以直接执行本机查找");
        PressAssistantButton(FindDialogButton(assistantRoot, "本机查找")!);
        await UntilAsync(() =>
        {
            if (FindDialogButton(assistantRoot, "查看 1 项匹配素材") is not { } match) return false;
            PressAssistantButton(match);
            return true;
        }, "助手显示并打开一项匹配素材");
        await UntilAsync(() => route.Mode == "assistant" && !loading, "从助手打开搜索结果");
        var state = await service.CallAsync("assistant-state");
        var turn = state["turns"]!.AsArray().Last()!;
        var result = turn["results"]!.AsArray().Single()!;
        Check(turn["calls"]?.GetValue<int>() == 0 && result["count"]?.GetValue<int>() == 1 &&
            turn["scope_summary"]?.ToString().Contains("航拍镜头", StringComparison.Ordinal) == true,
            "本机助手只在引用的搜索范围内查找且不调用模型");
        Check(route.Mode == "assistant" && route.ListingSort == "relevance" &&
            collection?.Count == 1 && collection.LoadedRows.Single().Path == local.Path,
            "助手结果返回素材库后准确定位原素材");
        await VerifyLocalAssistantEditAsync(assistant, assistantRoot);
        assistant.Close();
    }

    private async Task VerifyLocalAssistantEditAsync(AssistantWindow assistant, FrameworkElement root)
    {
        assistant.Activate();
        var menuButton = Controls<DropDownButton>(root).Single(button => Equals(button.Content, "本机整理"));
        await UntilAsync(() => menuButton.IsEnabled, "本机整理入口可用");
        var menu = (MenuFlyout)menuButton.Flyout;
        var rate = menu.Items.OfType<MenuFlyoutItem>().Single(item => item.Text == "统一评分…");
        menu.ShowAt(menuButton);
        await UntilAsync(() => rate.IsLoaded, "本机菜单显示评分操作");
        var peer = new Microsoft.UI.Xaml.Automation.Peers.MenuFlyoutItemAutomationPeer(rate);
        ((Microsoft.UI.Xaml.Automation.Provider.IInvokeProvider)peer.GetPattern(
            Microsoft.UI.Xaml.Automation.Peers.PatternInterface.Invoke)).Invoke();

        IEnumerable<FrameworkElement> Popups() => VisualTreeHelper.GetOpenPopupsForXamlRoot(root.XamlRoot)
            .Select(popup => popup.Child).OfType<FrameworkElement>();
        Button? PopupButton(string name) => Popups().Select(popup => FindDialogButton(popup, name)).FirstOrDefault(button => button != null);
        ComboBox? Rating() => Popups().SelectMany(Controls<ComboBox>).FirstOrDefault(box => Equals(box.Header, "评分"));
        await UntilAsync(() => Rating() != null, "使用原生对话框选择评分");
        Rating()!.SelectedIndex = 4;
        await UntilAsync(() =>
        {
            if (PopupButton("生成方案") is not { } button) return false;
            PressAssistantButton(button);
            return true;
        }, "生成本机评分方案");
        await UntilAsync(() => FindDialogButton(root, "审核改动") != null, "显示待审核的本机评分方案");
        var state = await service!.CallAsync("assistant-state");
        var turn = state["turns"]!.AsArray().Last()!;
        Check(turn["calls"]?.GetValue<int>() == 0 && turn["plans"]?[0]?["count"]?.GetValue<int>() == 4,
            "按引用的原搜索范围生成四条改动，模型调用为零");
        async Task<JsonArray> RatingsAsync() => (await service!.CallAsync("items", new { recursive = "1" }))["files"]!.AsArray();
        Check((await RatingsAsync()).All(asset => asset?["rating"]?.GetValue<int>() == 0), "审核前没有写入评分");
        await UntilAsync(() =>
        {
            if (FindDialogButton(root, "审核改动") is not { } button) return false;
            PressAssistantButton(button);
            return true;
        }, "打开逐项改动审核");
        await UntilAsync(() =>
        {
            if (PopupButton("应用勾选项") is not { } button) return false;
            PressAssistantButton(button);
            return true;
        }, "确认后应用评分");
        await UntilAsync(() => FindDialogButton(root, "撤销改动（4）") != null, "已应用评分并提供撤销");
        var scores = await RatingsAsync();
        Check(scores.Count(asset => asset?["rating"]?.GetValue<int>() == 4) == 4 &&
              scores.Single(asset => asset?["name"]?.ToString() == "其他现场.txt")?["rating"]?.GetValue<int>() == 0,
            "确认只修改引用的素材，其他范围的素材保持原评分");
    }

    private async Task RunRapidPreviewSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples")!);
        await NavigateAsync(route with { Sort = "name" });
        var data = collection!;
        var start = data.LoadedRows.Single(row => row.Name == "并行首段.mp4").Index;
        var rows = await data.ReadPositionsAsync(Enumerable.Range(start, 5), closing.Token);
        Check(rows.All(row => row.Kind == "video"), "连续五个位置都是 SMB 视频");
        foreach (var row in rows) await ReadMetadataAsync(row, interactive: true);
        await SelectPositionsAsync([start], start, false);
        await OpenQuickPreviewAsync();
        var preview = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => preview.ActivePlayer?.PlaybackSession.NaturalVideoWidth > 0, "首段视频已经显示");
        var clock = Stopwatch.StartNew();
        preview.ObservePlayback = (row, state) =>
        {
            if (row.Index != start + 4) return;
            smokeTimings["rapid_video_session_ms"] = clock.Elapsed.TotalMilliseconds;
            state.StartupMeasured += (stage, ms) => smokeTimings[$"rapid_video_{stage}_ms"] = ms;
            state.OpenMeasured += (_, sourceMs, playerMs) =>
            {
                smokeTimings["rapid_video_source_ms"] = sourceMs;
                smokeTimings["rapid_video_decoder_ms"] = playerMs;
            };
            state.Opened += () => smokeTimings["rapid_video_player_attached_ms"] = clock.Elapsed.TotalMilliseconds;
            state.Started += () => smokeTimings.TryAdd("rapid_video_playing_event_ms", clock.Elapsed.TotalMilliseconds);
        };
        var moves = Enumerable.Range(0, 4).Select(_ => MoveQuickPreviewAsync(1)).ToArray();
        Check(preview.Asset?.Index == start + 4, "连续点击立即更新当前视频位置");
        smokeTimings["rapid_video_target_visible_ms"] = clock.Elapsed.TotalMilliseconds;
        await Task.WhenAll(moves);
        Check(preview.Asset?.Index == start + 4,
            $"四次切换均生效（目标 {start + 4}，当前 {preview.Asset?.Index}）");
        await UntilAsync(() => preview.PlaybackPosition.TotalMilliseconds > 210 &&
            preview.ActivePlayer?.PlaybackSession.NaturalVideoWidth > 0, "最后一段视频开始播放");
        smokeTimings["rapid_video_final_play_ms"] = clock.Elapsed.TotalMilliseconds;
        Check(selected?.Index == start, "连续切换快速预览不改变主窗口选择");
        Check(preview.NearbyIndices.Contains(start + 4), "连续切换保留附近素材浏览条");
        preview.Close();
        var target = rows[4];
        var poster = await service!.CallAsync("poster", new
        {
            id = target.Id, path = target.Path, root = target.Root, grid = true, quick = true, interactive = true
        });
        Check(poster["path"]?.ToString() is { } path && File.Exists(path), "目标视频已有本机磁盘封面");
        var isolated = new MediaAsset(target.Index);
        isolated.Fill((JsonObject)target.Data!.DeepClone());
        isolated.ForgetCachedPosterHint();
        var coldWindow = GetQuickPreview();
        coldWindow.Activate();
        clock.Restart();
        var openFromDisk = coldWindow.ShowAssetAsync(isolated, data.Count, offline: false, navigating: true);
        await UntilAsync(() => coldWindow.StillImageReady && coldWindow.ActivePlayer == null,
            "邻近栏和内存均无封面时先显示本机磁盘封面", 1800);
        smokeTimings["quick_disk_cover_ms"] = clock.Elapsed.TotalMilliseconds;
        await openFromDisk;
        coldWindow.Close();
        Check(await WindowsFileMenu.ShowAsync(WinRT.Interop.WindowNative.GetWindowHandle(this), [rows[0].Path], queryOnly: true) > 0,
            "Windows 外壳为 SMB 文件提供真实系统菜单");
        Check(await WindowsFileMenu.ShowAsync(WinRT.Interop.WindowNative.GetWindowHandle(this), [rows[0].Path, rows[1].Path], queryOnly: true) > 0,
            "Windows 外壳为同目录的多个 SMB 文件提供菜单");
    }

    private async Task RunRapidInspectorSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples")!);
        await NavigateAsync(route with { Sort = "name" });
        var rows = collection!.LoadedRows.Where(row => row.Kind == "video").OrderBy(row => row.Index).Take(5).ToArray();
        Check(rows.Length == 5, "模拟 NAS 提供五条视频");
        var isolated = new List<MediaAsset>();
        foreach (var row in rows)
        {
            var poster = await service!.CallAsync("poster", new
            {
                id = row.Id, path = row.Path, root = row.Root, grid = true, quick = true, interactive = true
            });
            Check(poster["path"]?.ToString() is { } path && File.Exists(path), $"{row.Name} 已写入本机磁盘封面");
            var item = new MediaAsset(row.Index);
            item.Fill((JsonObject)row.Data!.DeepClone());
            item.ForgetCachedPosterHint();
            Check(item.Poster == null, $"{row.Name} 无内存封面");
            isolated.Add(item);
        }

        SelectLoadedAsset(isolated[0], additive: false);
        await UntilAsync(() => inspectorPlayback?.Ready == true, "起始视频已就绪");
        inspectorPlayback!.Player!.Volume = 0;
        inspectorPlayback.SetPlaying(true);
        await UntilAsync(() => inspectorPlayback?.Position.TotalMilliseconds > 210, "起始视频正在播放");
        var clock = new Stopwatch();
        async Task MeasureFinalSegmentsAsync()
        {
            // 用同一计时器区分等待分段生成和等待系统播放器打开播放源。
            var stages = new[] { (1, "first"), (1900, "second"), (2850, "third") };
            var stage = 0;
            while (inspectorPlayback is { Ready: false } pending && clock.ElapsedMilliseconds < 10000)
            {
                if (pending.Source?.Lease is { } lease)
                {
                    var status = await service!.CallAsync("stream-status", new { lease });
                    if (status["startup_ms"] is JsonObject startup)
                        foreach (var (name, value) in startup)
                            smokeTimings[$"rapid_inspector_transcode_{name}_ms"] = value!.GetValue<double>();
                    if (status["local_decoder"]?.GetValue<bool>() == true)
                        smokeTimings["rapid_inspector_local_decoder"] = 1;
                    var available = status["available_ms"]?.GetValue<long>() ?? 0;
                    while (stage < stages.Length && available >= stages[stage].Item1)
                        smokeTimings[$"rapid_inspector_segment_{stages[stage++].Item2}_ms"] = clock.Elapsed.TotalMilliseconds;
                    if (stage == stages.Length || status["failed"]?.GetValue<bool>() == true) return;
                }
                await Task.Delay(25);
            }
        }
        Task finalSegments = Task.CompletedTask;
        var covers = 0;
        foreach (var item in isolated.Skip(1))
        {
            clock.Restart();
            SelectLoadedAsset(item, additive: false);
            Check(ReferenceEquals(selected, item), $"立即选中 {item.Name}");
            smokeTimings[$"{item.Name} · 更新选中"] = clock.Elapsed.TotalMilliseconds;
            if (item == isolated[^1]) finalSegments = MeasureFinalSegmentsAsync();
            while (PreviewImage.Source == null && inspectorPlayback?.Ready != true && clock.ElapsedMilliseconds < 180)
                await Task.Delay(10);
            if (PreviewImage.Source != null)
            {
                covers++;
                smokeTimings[$"{item.Name} · 本机封面"] = clock.Elapsed.TotalMilliseconds;
            }
            if (clock.ElapsedMilliseconds < 180) await Task.Delay(180 - (int)clock.ElapsedMilliseconds);
        }

        await UntilAsync(() => inspectorPlayback is { Ready: true } state && state.Matches(isolated[^1]), "最后一条视频的播放器已就绪");
        smokeTimings["rapid_inspector_ready_ms"] = clock.Elapsed.TotalMilliseconds;
        var playback = inspectorPlayback!;
        playback.Player!.Volume = 0;
        playback.SetPlaying(true);
        await UntilAsync(() => playback.Position.TotalMilliseconds > 210 && playback.Player?.PlaybackSession.NaturalVideoWidth > 0,
            "最后一条视频开始播放");
        smokeTimings["rapid_inspector_play_ms"] = clock.Elapsed.TotalMilliseconds;
        await finalSegments;
        smokeTimings["rapid_inspector_cached_covers"] = covers;
        Check(covers == isolated.Count - 1, $"连续切换先显示本机封面（{covers}/{isolated.Count - 1}）");
    }

    private async Task RunStreamAudioSeekSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples")!);
        var audio = collection!.LoadedRows.Single(row => row.Name == "分段音频.m4a");
        await SelectPositionsAsync([audio.Index], audio.Index, false);
        await UntilAsync(() => inspectorPlayback is { Ready: true, Source.Mode: "stream-audio" }, "分段试听已就绪");
        var playback = inspectorPlayback!;
        player!.Volume = 0;
        AuditionAudio();
        await UntilAsync(() => playback.Position.TotalSeconds > 0.2 &&
            InspectorTransport.SourceTimeline is { Visibility: Visibility.Visible, Maximum: > 44 }, "时间轴可用且正在试听");
        var transport = InspectorTransport;
        var template = transport.Template;
        var previous = transport.SourceTimeline!;
        previous.Value = 8;
        // 在去抖提交前重建模板，模拟预览控件在调整显示状态时重新应用模板。
        transport.Template = null;
        transport.ApplyTemplate();
        transport.Template = template;
        transport.ApplyTemplate();
        Check(transport.SourceTimeline is { } timeline && !ReferenceEquals(previous, timeline), "定位期间已重建时间轴");
        await UntilAsync(() => playback.Ready && playback.Playing && playback.Position.TotalSeconds is >= 7.9 and < 10,
            "重建时间轴后从第 8 秒继续试听", 4500);
        Check(playback.Source?.Lease != null, "重建时间轴保留待提交定位和分段试听");

        playback.SetPlaying(false);
        await UntilAsync(() => playback.Player?.PlaybackSession.PlaybackState == MediaPlaybackState.Paused, "试听已暂停");
        transport.SourceTimeline!.Value = 13;
        transport.SourceTimeline!.Value = 19;
        await UntilAsync(() => playback.Ready && playback.Position.TotalSeconds is >= 18.8 and <= 19.5,
            "连续修改进度条后定位到最后选择的位置");
        Check(!playback.Playing, "暂停状态下定位后保持暂停");

        playback.SetPlaying(true);
        await UntilAsync(() => playback.Player?.PlaybackSession.PlaybackState == MediaPlaybackState.Playing, "暂停后恢复试听");
        transport.SourceTimeline!.Value = 31;
        var other = collection.LoadedRows.Single(row => row.Name == "重编码.mp4");
        await SelectPositionsAsync([other.Index], other.Index, false);
        Check(auditionPlayback == playback && AuditionTray.Visibility == Visibility.Visible, "切换素材时试听转到底栏");
        await UntilAsync(() => playback.Ready && playback.Playing && playback.Position.TotalSeconds is >= 30.9 and < 34,
            "切换到其他素材前的定位在底栏完成");
        Check(auditionPlayback == playback && auditionSource?.Lease != null, "底栏保留原试听和提交的定位");
    }

    private async Task RunStreamSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples")!);
        var rows = collection!.LoadedRows.ToArray();
        var encoded = rows.Single(row => row.Name.StartsWith("重编码", StringComparison.Ordinal));
        var clock = Stopwatch.StartNew();
        await SelectPositionsAsync([encoded.Index], encoded.Index, false);
        await UntilAsync(() => inspectorCompatible && PlayerElement?.Visibility == Visibility.Visible, "转码视频流进入原生播放器");
        Check(inspectorSource is { Mode: "stream-encode", Lease: not null, Cached: false }, $"冷启动走分段转码（{inspectorSource?.Mode}）");
        var stream = inspectorSource!;
        player!.Volume = 0;
        player.Play();
        await UntilAsync(() => player?.PlaybackSession is { NaturalVideoWidth: > 0 } session &&
            session.Position.TotalMilliseconds > 210, "分段视频帧开始播放");
        smokeTimings["stream_cold_play_ms"] = clock.Elapsed.TotalMilliseconds;
        Check(player.PlaybackSession.Position.TotalSeconds < 5, "首次播放从片头进入");
        var startupStatus = await service!.CallAsync("stream-status", new { lease = stream.Lease });
        if (startupStatus["startup_ms"] is JsonObject startup)
            foreach (var (name, value) in startup)
                smokeTimings[$"stream_transcode_{name}_ms"] = value!.GetValue<double>();
        Check(startupStatus["complete"]!.GetValue<bool>() == false, "画面已播放时整段转码仍在进行");
        if (Option("--smoke-first-play-only") == "enabled") return;
        var copied = rows.Single(row => row.Name.StartsWith("换封装", StringComparison.Ordinal));
        var interrupted = rows.Single(row => row.Name.StartsWith("中断播放", StringComparison.Ordinal));
        var unbuffered = rows.Single(row => row.Name == "未缓冲定位.mp4");
        var duringAudition = rows.Single(row => row.Name == "试听并发.mp4");
        var quickSeekAsset = rows.Single(row => row.Name == "快速定位.mp4");
        async Task<bool> CompleteAsync(PlaybackSource source) =>
            (await service!.CallAsync("stream-status", new { lease = source.Lease }))["complete"]!.GetValue<bool>();
        while (!await CompleteAsync(stream))
        {
            if (clock.Elapsed > TimeSpan.FromSeconds(50)) throw new TimeoutException("整段转码未完成");
            await Task.Delay(100);
        }
        smokeTimings["stream_total_encode_ms"] = clock.Elapsed.TotalMilliseconds;
        await UntilAsync(() => player?.PlaybackSession.CanSeek == true, "视频流支持定位");
        player.Pause();
        player.PlaybackSession.Position = TimeSpan.FromSeconds(5);
        await UntilAsync(() => Math.Abs((player?.PlaybackSession.Position.TotalSeconds ?? 0) - 5) < 0.5, "兼容流可跳到指定时间");

        await SelectPositionsAsync([copied.Index], copied.Index, false);
        await UntilAsync(() => inspectorCompatible && PlayerElement?.Visibility == Visibility.Visible, "打开可换封装的视频");
        Check(inspectorSource is { Mode: "stream-copy", Lease: not null }, $"兼容编码直接换封装（{inspectorSource?.Mode}）");
        await SelectPositionsAsync([encoded.Index], encoded.Index, false);
        await UntilAsync(() => inspectorCompatible && PlayerElement?.Visibility == Visibility.Visible, "再次打开兼容视频");
        Check(inspectorSource is { Mode: "stream-encode", Cached: true }, "重开直接复用已完成的本机播放缓存");
        var coverAsset = collection!.LoadedAt(interrupted.Index) ?? interrupted;
        if (coverAsset.Poster is not { PixelWidth: > 0 })
        {
            // 测试已缓存封面时，先读取该素材的实际缩略图，不依赖当前网格的预读范围。
            var coverPath = await ReadPosterPathAsync(coverAsset, offline: false, interactive: true)
                ?? throw new InvalidOperationException("缺少待测视频的本机封面");
            var width = GalleryPosterWidth();
            coverAsset.GalleryThumbnail = new(await DecodePosterFileAsync(coverPath, width), width);
        }
        var expectedCover = coverAsset.Poster;
        var coverMetadata = await ReadMetadataAsync(coverAsset, interactive: true);
        Check(coverMetadata["preview_mode"]?.GetValue<string>() == "stream-encode", "预热详情识别超出标清的 MPEG-4 Part 2");
        var coverClock = Stopwatch.StartNew();
        double? coverReady = null;
        var watch = PreviewImage.RegisterPropertyChangedCallback(Image.SourceProperty, (_, _) =>
        {
            if (ReferenceEquals(PreviewImage.Source, expectedCover) && PreviewImage.Opacity == 1 &&
                PreviewHint.Visibility == Visibility.Visible)
                coverReady ??= coverClock.Elapsed.TotalMilliseconds;
        });
        try { await SelectPositionsAsync([interrupted.Index], interrupted.Index, false); }
        finally { PreviewImage.UnregisterPropertyChangedCallback(Image.SourceProperty, watch); }
        Check(coverReady.HasValue,
            $"冷视频选中后立即显示本机封面与准备状态（选中 {selected?.Name} · 已准备 {expectedCover?.PixelWidth} 像素 · 预览 {PreviewImage.Source?.GetType().Name}）");
        smokeTimings["video_cached_cover_ready_ms"] = coverReady!.Value;
        await UntilAsync(() => inspectorCompatible && PlayerElement?.Visibility == Visibility.Visible, "另一个冷视频开始解码");
        Check(!smokeTimings.ContainsKey($"{interrupted.Name} · original · 选择来源"),
            "已知不兼容的高清 MPEG-4 Part 2 跳过原片试播");
        Check(selected?.Poster != null && ReferenceEquals(PlayerElement?.PosterSource, selected.Poster) && PreviewImage.Source == null,
            "系统播放器接管封面并继续显示视频");
        var abandoned = inspectorSource!;
        Check(abandoned.Lease != null && !await CompleteAsync(abandoned), "切换前确认兼容解码仍在进行");
        await SelectPositionsAsync([encoded.Index], encoded.Index, false);
        var lifetime = Stopwatch.StartNew();
        while ((await service!.CallAsync("stream-status", new { lease = abandoned.Lease }))["active"]!.GetValue<bool>())
        {
            if (lifetime.ElapsedMilliseconds > 1500) throw new TimeoutException("离开素材后仍未释放兼容流");
            await Task.Delay(40);
        }
        Check(true, "切换素材释放未完成的兼容流");

        await SelectPositionsAsync([unbuffered.Index], unbuffered.Index, false);
        await UntilAsync(() => inspectorCompatible && InspectorTransport.SourceTimeline is
            { Visibility: Visibility.Visible, Maximum: > 170 }, "侧栏进度条使用未转完视频的原片总时长");
        var video = inspectorPlayback!;
        var startingVideo = video.Source!;
        PlayerElement!.IsFullWindow = true;
        await UntilAsync(() => InspectorTransport.SourceTimeline is { Visibility: Visibility.Visible, Maximum: > 170 },
            "全窗口预览可以使用完整时间轴");
        var status = await service!.CallAsync("stream-status", new { lease = startingVideo.Lease });
        var targetSeek = Math.Floor(video.Duration.TotalSeconds) - 22;
        var generated = status["available_ms"]!.GetValue<int>();
        Check(generated < (targetSeek - 1) * 1000 && !video.Playing,
            $"确认快进目标在暂停视频的已生成范围之外（已生成 {generated} ms · 目标 {targetSeek:F0} 秒 · 播放中 {video.Playing}）");
        clock.Restart();
        InspectorTransport.SourceTimeline!.Value = targetSeek + 12;
        await UntilAsync(() => video.Positioning || video.Source!.Offset > TimeSpan.Zero, "开始第一次快进");
        var latestSeek = Stopwatch.StartNew();
        InspectorTransport.SourceTimeline!.Value = targetSeek;
        await UntilAsync(() => video.Ready && Math.Abs(video.Source!.Offset.TotalSeconds - targetSeek) < 0.1,
            "只完成最新的快进请求", 6000);
        smokeTimings["video_unbuffered_seek_ms"] = clock.Elapsed.TotalMilliseconds;
        smokeTimings["video_latest_seek_ms"] = latestSeek.Elapsed.TotalMilliseconds;
        Check(Math.Abs(video.Position.TotalSeconds - targetSeek) < 0.7 && !video.Playing && PlayerElement?.IsFullWindow == true,
            "快进后保持绝对进度、暂停状态和全窗口");
        Check(!(await service.CallAsync("stream-status", new { lease = startingVideo.Lease }))["active"]!.GetValue<bool>(),
            "重定位释放旧视频流");
        video.SetPlaying(true);
        await UntilAsync(() => video.Player?.PlaybackSession.NaturalVideoWidth > 0 &&
            video.Position.TotalSeconds > targetSeek + 0.2 && video.Position.TotalSeconds < targetSeek + 2 && video.Playing,
            "快进后能从目标位置实际播放");
        video.SetPlaying(false);
        PlayerElement!.IsFullWindow = false;

        var audio = rows.Single(row => row.Name == "分段音频.m4a");
        clock.Restart();
        await SelectPositionsAsync([audio.Index], audio.Index, false);
        await UntilAsync(() => inspectorCompatible && PlayerElement?.Visibility == Visibility.Visible, "兼容音频已进入系统播放器");
        Check(inspectorSource is { Mode: "stream-audio", Lease: not null }, $"不兼容音频改用 AAC 分段（{inspectorSource?.Mode}）");
        var audioPlayback = inspectorPlayback!;
        player!.Volume = 0;
        AuditionAudio();
        await UntilAsync(() => audioPlayback.Position.TotalSeconds > 0.2, "AAC 分段实际播放");
        smokeTimings["audio_compatible_play_ms"] = clock.Elapsed.TotalMilliseconds;
        await UntilAsync(() => InspectorTransport.SourceTimeline is { Visibility: Visibility.Visible, Maximum: > 44 },
            "兼容音频使用原片总时长");
        clock.Restart();
        InspectorTransport.SourceTimeline!.Value = 8;
        await UntilAsync(() => audioPlayback.Ready && audioPlayback.Position.TotalSeconds is >= 7.9 and < 10 &&
            audioPlayback.Playing, "兼容音频快进到第 8 秒并继续播放", 5500);
        smokeTimings["audio_seek_to_8_seconds_ms"] = clock.Elapsed.TotalMilliseconds;
        var position = audioPlayback.Position;
        var listening = player!;
        var audioSource = inspectorSource!;
        await SelectPositionsAsync([duringAudition.Index], duringAudition.Index, false);
        Check(auditionPlayer == listening && auditionSource?.Lease == audioSource.Lease && AuditionTray.Visibility == Visibility.Visible,
            "切换素材时试听的分段流随播放器转到底栏");
        await UntilAsync(() => audioPlayback.Position > position + TimeSpan.FromMilliseconds(160), "底栏音频继续播放");
        var tray = (InspectorTransportControls)AuditionElement!.TransportControls;
        await UntilAsync(() => tray.SourceTimeline is { Visibility: Visibility.Visible, Maximum: > 44 },
            "底栏沿用当前音频的完整时间轴");
        await UntilAsync(() => inspectorSource is { Mode: "stream-encode", Cached: false } && inspectorCompatible,
            "同时打开尚未转完的长视频");
        Check(!await CompleteAsync(inspectorSource!), "确认另一素材仍在整段解码");
        tray.SourceTimeline!.Value = 25;
        await UntilAsync(() => audioPlayback.Ready && audioPlayback.Position.TotalSeconds is >= 24.9 and < 27 &&
            audioPlayback.Playing, "底栏在后台快进并继续播放", 6000);
        listening = auditionPlayer!;
        audioSource = auditionSource!;
        OpenAuditionDetails(AuditionTray, new RoutedEventArgs());
        await UntilAsync(() => quickPreview?.ActivePlayer == listening && AuditionTray.Visibility == Visibility.Collapsed,
            "底栏试听可把同一播放器移到快速预览");
        quickPreview!.Close();
        Check(auditionPlayer == listening && auditionSource?.Lease == audioSource.Lease &&
            AuditionTray.Visibility == Visibility.Visible, "关闭试听预览交回同一底栏播放源");
        await SelectPositionsAsync([audio.Index], audio.Index, false);
        await UntilAsync(() => player == listening && inspectorSource?.Lease == audioSource.Lease, "返回音频时复用同一播放器和进度");
        audioPlayback.SetPlaying(false);
        await UntilAsync(() => player?.PlaybackSession.PlaybackState == MediaPlaybackState.Paused, "暂停试听以验证故障恢复");
        var resume = audioPlayback.Position;
        await audioPlayback.SimulateFailureAsync("隔离测试中模拟兼容分段中断");
        await UntilAsync(() => audioPlayback.Ready && audioPlayback.Source?.Mode == "file" &&
            Math.Abs((audioPlayback.Position - resume).TotalMilliseconds) < 800 && !audioPlayback.Playing,
            "兼容分段中断后按原进度暂停恢复", 12000);
        ClearAudition();
        await SelectPositionsAsync([encoded.Index], encoded.Index, false);
        lifetime.Restart();
        while ((await service!.CallAsync("stream-status", new { lease = audioSource.Lease }))["active"]?.GetValue<bool>() == true)
        {
            if (lifetime.ElapsedMilliseconds > 1500) throw new TimeoutException("停止试听后仍未释放分段音频");
            await Task.Delay(40);
        }
        Check(true, "停止试听后释放旧音频地址");

        await SelectPositionsAsync([quickSeekAsset.Index], quickSeekAsset.Index, false);
        await UntilAsync(() => inspectorPlayback?.Ready == true && inspectorSource is { Lease: not null },
            "侧栏已准备好可交给快速预览的视频");
        var loan = inspectorPlayback!;
        var startedInSidebar = loan.Player;
        var startingLease = loan.Source!.Lease;
        clock.Restart();
        await OpenQuickPreviewAsync();
        var quick = quickPreview!;
        await UntilAsync(() => quick.SourceTimeline is { Visibility: Visibility.Visible, Maximum: > 170 } &&
            quick.ActivePlayer?.PlaybackSession.PlaybackState == MediaPlaybackState.Playing, "独立快速预览显示原片时间轴");
        smokeTimings["quick_reuse_open_ms"] = clock.Elapsed.TotalMilliseconds;
        Check(previewLoan == loan && PlayerElement is { MediaPlayer: null } && quick.ActivePlayer == startedInSidebar &&
            loan.Source!.Lease == startingLease, "打开快速预览复用侧栏播放器与同一个分段地址");
        var prior = quick.ActivePlayer;
        clock.Restart();
        var quickTarget = Math.Floor(loan.Duration.TotalSeconds) - 8;
        quick.SourceTimeline!.Value = quickTarget;
        await UntilAsync(() => quick.ActivePlayer != prior && quick.PlaybackPosition.TotalSeconds >= quickTarget - 0.1 &&
            quick.PlaybackPosition.TotalSeconds < quickTarget + 2 &&
            quick.ActivePlayer?.PlaybackSession.PlaybackState == MediaPlaybackState.Playing,
            "独立快速预览跳到尚未缓冲的位置", 6500);
        smokeTimings["quick_unbuffered_seek_ms"] = clock.Elapsed.TotalMilliseconds;
        var sought = quick.ActivePlayer;
        var soughtLease = loan.Source!.Lease;
        var soughtPosition = quick.PlaybackPosition;
        quick.Close();
        await UntilAsync(() => PlayerElement?.MediaPlayer == sought && loan.Source?.Lease == soughtLease &&
            !loan.Playing && loan.Position >= soughtPosition - TimeSpan.FromMilliseconds(160),
            "关闭快速预览后侧栏恢复暂停并保留新的进度");
        Check(!(await service.CallAsync("stream-status", new { lease = startingLease }))["active"]!.GetValue<bool>(),
            "快进后释放旧播放地址");
        await OpenQuickPreviewAsync();
        var movingPreview = quickPreview!;
        await MoveQuickPreviewAsync(copied.Index - quickSeekAsset.Index);
        Check(movingPreview.Asset?.Path == copied.Path && PlayerElement?.MediaPlayer == sought && !loan.Playing,
            "快速预览换片时交回原播放器并保留主窗口选择");
        await MoveQuickPreviewAsync(quickSeekAsset.Index - copied.Index);
        await UntilAsync(() => movingPreview.ActivePlayer == sought && PlayerElement is { MediaPlayer: null },
            "在快速预览返回原素材时继续复用进度与播放器");
        await SelectPositionsAsync([encoded.Index], encoded.Index, false);
        Check(movingPreview.ActivePlayer == sought && movingPreview.Asset?.Path == quickSeekAsset.Path,
            "快速预览打开时主窗口换选不会回收预览里的播放器");
        movingPreview.Close();
        await UntilAsync(() => inspectorPlayback?.Ready == true && selected?.Path == encoded.Path,
            "关闭快速预览后保留主窗口的新选中项");
        Check(!(await service.CallAsync("stream-status", new { lease = soughtLease }))["active"]!.GetValue<bool>(),
            "关闭已离开主窗口选中的预览时释放播放地址");

        var sparse = rows.Single(row => row.Name == "低帧率带音轨.mp4");
        await SelectPositionsAsync([sparse.Index], sparse.Index, false);
        var sparsePlayback = inspectorPlayback;
        await OpenQuickPreviewAsync();
        await UntilAsync(() => inspectorSource is { Mode: "stream-encode", Lease: not null } && quickPreview?.Compatible == true,
            "低帧率带声轨样片仍使用分段播放");
        Check(sparsePlayback != null && previewLoan == sparsePlayback && quickPreview?.ActivePlayer == player &&
            PlayerElement is { MediaPlayer: null }, "快速预览接管仍在准备的兼容视频");
        player!.Volume = 0;
        player.Play();
        try
        {
            await UntilAsync(() => player?.PlaybackSession.NaturalVideoWidth == 320 &&
                player.PlaybackSession.Position.TotalSeconds > 0.25, "低帧率视频在系统播放器中实际推进", 5000);
        }
        catch (TimeoutException error)
        {
            var playback = player?.PlaybackSession;
            throw new TimeoutException($"低帧率样片 · {playback?.PlaybackState} · {playback?.NaturalVideoWidth} × " +
                $"{playback?.NaturalVideoHeight} · 位置 {playback?.Position.TotalMilliseconds:F0} ms，" +
                $"时长 {playback?.NaturalDuration.TotalMilliseconds:F0} ms", error);
        }
        quickPreview!.Close();

        var firstClip = rows.Single(row => row.Name == "并行首段.mp4");
        var secondClip = rows.Single(row => row.Name == "并行第二段.mp4");
        await SelectPositionsAsync([firstClip.Index], firstClip.Index, false);
        await UntilAsync(() => inspectorPlayback?.Ready == true && inspectorSource is { Mode: "stream-encode", Cached: false },
            "并行测试的第一段视频开始转码");
        var firstPlayback = inspectorPlayback!;
        var firstSource = firstPlayback.Source!;
        firstPlayback.Player!.Volume = 0;
        await OpenQuickPreviewAsync();
        var parallelPreview = quickPreview!;
        Check(previewLoan == firstPlayback && !await CompleteAsync(firstSource),
            "快速预览持有尚未转完的长视频");

        clock.Restart();
        await SelectPositionsAsync([secondClip.Index], secondClip.Index, false);
        await UntilAsync(() => inspectorPlayback?.Ready == true && inspectorSource is { Mode: "stream-encode", Cached: false },
            "长视频继续转码时侧栏打开另一段冷视频", 5000);
        player!.Volume = 0;
        player.Play();
        await UntilAsync(() => inspectorPlayback?.Position.TotalMilliseconds > 210 &&
            parallelPreview.ActivePlayer == firstPlayback.Player && firstPlayback.Position.TotalMilliseconds > 210,
            "侧栏和快速预览分别播放自己的画面", 5000);
        smokeTimings["parallel_cold_play_ms"] = clock.Elapsed.TotalMilliseconds;
        if (!await CompleteAsync(firstSource)) Check(true, "第一段转码结束前，第二段已实际播放");
        parallelPreview.Close();
    }

    private async Task RunCompatibleSmokeAsync(string source)
    {
        await NavigateAsync(new("folder", source, "兼容播放", Sort: "name"));
        var element = EnsureInspectorPlayer();
        foreach (var row in collection!.LoadedRows.OrderBy(asset => asset.Kind).ToArray())
        {
            var name = row.Kind == "audio" ? "音频" : "视频";
            var exposedUnreadyPlayer = false;
            var token = element.RegisterPropertyChangedCallback(UIElement.VisibilityProperty, (_, _) =>
            {
                if (PlayerElement?.Visibility == Visibility.Visible && !inspectorCompatible) exposedUnreadyPlayer = true;
            });
            try
            {
                await SelectPositionsAsync([row.Index], row.Index, false);
                await UntilAsync(() => inspectorCompatible && PlayerElement?.Visibility == Visibility.Visible, $"系统无法解码时生成兼容{name}");
                Check(!exposedUnreadyPlayer && PlayerElement?.Visibility == Visibility.Visible,
                    $"兼容{name}准备时隐藏可能显示错误的系统控制条，解码成功后恢复");
            }
            finally { element.UnregisterPropertyChangedCallback(UIElement.VisibilityProperty, token); }
            player!.Volume = 0;
            player.Play();
            await UntilAsync(() => player?.PlaybackSession.Position.TotalMilliseconds > 200, $"侧栏兼容{name}实际播放");
            await OpenQuickPreviewAsync();
            await UntilAsync(() => quickPreview?.Compatible == true, $"快速预览回退到兼容{name}");
            Check(PlayerElement is { MediaPlayer: null } && quickPreview?.ActivePlayer == player, $"快速预览接管侧栏的兼容{name}播放器");
            quickPreview!.ActivePlayer!.Volume = 0;
            quickPreview.ActivePlayer.Play();
            await UntilAsync(() => quickPreview?.ActivePlayer?.PlaybackSession.Position.TotalMilliseconds > 200, $"快速预览兼容{name}实际播放");
            quickPreview.Close();
        }
        await NavigateAsync(new("folder", source, "损坏播放"));
        await SelectPositionsAsync([0], 0, false);
        await UntilAsync(() => player == null && PreviewHint.Text == "暂时无法播放此素材", "原片和兼容预览均失败时给出明确提示");
        Check(PlayerElement?.Visibility != Visibility.Visible && OpenOriginalButton.IsEnabled, "实际失败后保持原文件操作可用");
        await OpenQuickPreviewAsync();
        await UntilAsync(() => quickPreview?.PreviewMessage == "暂时无法播放此素材", "快速预览明确区分兼容等待和最终失败");
        quickPreview?.Close();
    }

    private async Task RunScanBenchmarkAsync()
    {
        var path = Option("--smoke-samples") ?? throw new ArgumentException("缺少隔离扫描目录");
        var clock = Stopwatch.StartNew();
        await ConnectPathAsync(path);
        smokeTimings["initial_total_ms"] = clock.Elapsed.TotalMilliseconds;
        Check(collection is { Count: 14400 } && CurrentRoot != null && route is { Mode: "folder", Recursive: true },
            "首次连接直接显示完整的新素材库");
        await UntilAsync(() => ActiveView.ContainerFromIndex(0) != null, "新素材库的首张卡片完成布局");
        smokeTimings["initial_layout_ms"] = clock.Elapsed.TotalMilliseconds;
        var root = CurrentRoot!["path"]!.ToString();
        scanBenchmarkStage = "unchanged";
        clock.Restart();
        await RescanLibrariesAsync([root]);
        smokeTimings["unchanged_total_ms"] = clock.Elapsed.TotalMilliseconds;
        Check(collection?.Count == 14400 && route.Source == root &&
              StatusText.Text.StartsWith("扫描完成", StringComparison.Ordinal), "原样复扫后当前素材库和条目数量正确");
    }

    private async Task RunUncSmokeAsync()
    {
        var path = Option("--smoke-samples") ?? throw new ArgumentException("缺少隔离共享目录");
        await ConnectPathAsync(path);
        refreshTimer.Start();
        await UntilAsync(() => CurrentRoot?["shared_tags"]?.GetValue<int>() == 1 && collection?.Count == 1 && !loading, "UNC 根目录自动开启共享标签");
        Check(route.Source.StartsWith(@"\\", StringComparison.Ordinal) && SharedRootStatus(CurrentRoot!) == "共享标签已连接", "实际 SMB 目录经 UNC 连接并自动同步");
        await SelectPositionsAsync([0], 0, false);
        var asset = selected!;
        TagsBox.Text = "本机编辑";
        await UntilAsync(() => SaveTagsButton.IsEnabled, "UNC 素材可编辑标签");
        await SaveTagsAsync();
        await using var peer = new LibraryService(Path.Combine(Path.GetDirectoryName(service!.DataDirectory)!, "peer"));
        await peer.Ready;
        var scan = await peer.ActionAsync("scan-start", new { path });
        while (scan["running"]?.GetValue<bool>() == true)
        {
            await Task.Delay(100);
            scan = await peer.CallAsync("scan_status", new { id = scan["id"]!.ToString() });
        }
        var result = await peer.CallAsync("items", new { recursive = 1 });
        var peerAsset = result["files"]!.AsArray().Single()!;
        var peerId = peerAsset["id"]!.GetValue<long>();
        var clock = Stopwatch.StartNew();
        await peer.ActionAsync("tags", new { ids = new[] { peerId }, tags = new[] { "第二份索引" } });
        await UntilAsync(() => selected?.Tags.Contains("第二份索引") == true, "SMB 另一份索引的标签自动刷新");
        smokeTimings["smb_peer_update_ms"] = clock.Elapsed.TotalMilliseconds;
        Check(selected?.Tags.Contains("本机编辑") == true && selected.Path == asset.Path, "两份本机索引通过实际 SMB 共享合并标签");
        var baseline = selected!.Tags;
        TagsBox.Text = "本机编辑, 本机同时新增";
        await UntilAsync(() => SaveTagsButton.IsEnabled, "本机草稿包含删减和新增");
        clock.Restart();
        await Task.WhenAll(
            SaveTagsAsync(),
            peer.ActionAsync("update", new { id = peerId, tags = baseline + ", 同事同时新增", base_tags = baseline }));
        var merged = new[] { "本机编辑", "本机同时新增", "同事同时新增" };
        bool HasTags(string? tags, string[] expected) => tags != null &&
            SplitTags(tags).ToHashSet(StringComparer.Ordinal).SetEquals(expected);
        await UntilAsync(() => HasTags(selected?.Tags, merged), "同时编辑同一素材时保留两边新增和显式删除");
        smokeTimings["smb_concurrent_merge_ms"] = clock.Elapsed.TotalMilliseconds;
        await peer.ActionAsync("sync-tags", new { tags_only = true });
        var peerResult = await peer.CallAsync("items", new { recursive = 1 });
        Check(HasTags(peerResult["files"]!.AsArray().Single()?["tags"]?.ToString(), merged),
            "同一组并发修改在两份索引中收敛为相同结果");

        var draftText = selected!.Tags + ", 本机未保存";
        TagsBox.Text = draftText;
        await peer.ActionAsync("tags", new { ids = new[] { peerId }, tags = new[] { "编辑期间同事新增" } });
        await UntilAsync(() => selected?.Tags.Contains("编辑期间同事新增") == true, "编辑期间收到同事的标签变更");
        Check(TagsBox.Text == draftText && TagDraftText.Text.Contains("将合并"),
            "后台同步不覆盖编辑框里的草稿");
        await SaveTagsAsync();
        var final = merged.Concat(new[] { "本机未保存", "编辑期间同事新增" }).ToArray();
        await UntilAsync(() => HasTags(selected?.Tags, final), "保存草稿保留编辑中收到的标签");
        await VerifyReadOnlyShareAsync(path, asset, peer, peerId);
        refreshTimer.Stop();
    }

    private async Task VerifyReadOnlyShareAsync(string unc, MediaAsset asset, LibraryService peer, long peerId)
    {
        var session = Path.GetDirectoryName(service!.DataDirectory)!;
        var fixture = new DirectoryInfo(Path.Combine(session, "团队素材库"));
        var canonical = new DirectoryInfo(fixture.FullName).FullName;
        var drive = Path.GetPathRoot(canonical)!;
        var expected = @"\\localhost\" + drive[0] + "$\\" + canonical[drive.Length..];
        // 权限更改只作用于此冒烟测试新建的回环 SMB 夹具，服务和源文件不改权限。
        if (!Path.GetFileName(session).StartsWith("material-winui-", StringComparison.Ordinal) || !unc.Equals(expected, StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException("拒绝修改隔离夹具以外的目录权限");
        var events = new DirectoryInfo(Path.Combine(canonical, ".material-center", "tags-v1", "events"));
        if ((events.Attributes & FileAttributes.ReparsePoint) != 0) throw new InvalidOperationException("共享样本事件目录不应为链接");
        using var account = WindowsIdentity.GetCurrent();
        var acl = events.GetAccessControl(AccessControlSections.Access);
        var original = acl.GetSecurityDescriptorBinaryForm();
        var recovered = new DirectorySecurity();
        recovered.SetSecurityDescriptorBinaryForm(original, AccessControlSections.Access);
        var denied = new FileSystemAccessRule(account.User!, FileSystemRights.CreateFiles | FileSystemRights.CreateDirectories, AccessControlType.Deny);
        acl.AddAccessRule(denied);
        events.SetAccessControl(acl);
        const string addition = "保留草稿后重试";
        try
        {
            TagsBox.Text = selected!.Tags + ", " + addition;
            await UntilAsync(() => SaveTagsButton.IsEnabled, "共享只读时可保留待保存草稿");
            await SaveTagsAsync();
            Check(drafts.TryGetValue(DraftKey(asset), out var draft) && draft.Error.Length > 0 && TagsBox.Text.Contains(addition) && selected?.Tags.Contains(addition) == false,
                "实际 SMB 权限拒绝时显示失败且保留草稿和原标签");
            await ReloadAsync();
            Check(TagsBox.Text.Contains(addition) && TagDraftText.Text.Contains("草稿已保留"), "后台刷新后仍可重试只读期间的草稿");
            await PersistAsync();
            drafts.Clear();
            RestoreTagDrafts(await service.CallAsync("workspace"));
            RefreshTagEditor();
            Check(TagsBox.Text.Contains(addition) && SaveTagsButton.IsEnabled, "写入失败后可从本机恢复草稿和编辑基线");
        }
        finally { events.SetAccessControl(recovered); }
        await peer.ActionAsync("tags", new { ids = new[] { peerId }, tags = new[] { "恢复后同事更新" } });
        await UntilAsync(() => selected?.Tags.Contains("恢复后同事更新") == true && !loading, "权限恢复后重新同步同事标签");
        await SaveTagsAsync();
        Check(selected?.Tags.Contains(addition) == true && selected.Tags.Contains("恢复后同事更新") && !drafts.ContainsKey(DraftKey(asset)),
            "恢复写权限后重试成功并保留同事的新标签");
        TagsBox.Text += ", 上一份素材的草稿";
        await UntilAsync(() => SaveTagsButton.IsEnabled, "同名替换前创建标签草稿");
        await File.WriteAllTextAsync(asset.Path, "同名更新后的新素材内容");
        await ScanPathAsync(unc, "核对同名替换");
        await ReloadAsync();
        Check(selected?.Path == asset.Path && TagsBox.IsEnabled && !TagsBox.Text.Contains("上一份素材的草稿") &&
            !SaveTagsButton.IsEnabled, "素材版本变化后不把旧草稿交给新内容");
        Notice.IsOpen = false;
    }

    private async Task VerifySmartFoldersAsync()
    {
        var previous = CaptureRoute();
        var asset = collection!.Row(0);
        var modified = DateTimeOffset.FromUnixTimeSeconds((long)asset.Data!["modified"]!.GetValue<double>()).ToLocalTime();
        var day = DateOnly.FromDateTime(modified.Date);
        var filters = new AssetFilters(asset.Data["ext"]!.ToString(), asset.Size, asset.Size, day, day);
        var rule = new BrowseRoute("folder", previous.Source, previous.Folder, "智能文件夹验收", "image", "name") { Filters = filters };
        var smart = await AddSmartFolderAsync("待核对图片", rule);
        Check(ActiveSmartFolder == smart && ScopeTitle.Text == smart.Name && collection?.Count == 0 &&
            DirectFolderPanel.Visibility == Visibility.Collapsed, "智能文件夹采用已保存的筛选范围");
        await service!.ActionAsync("tags", new { ids = new[] { asset.Id }, tags = new[] { rule.Search }, expected_paths = ExpectedPaths([asset]) });
        await ReloadAsync();
        Check(collection?.Count == 1 && collection.Row(0).Path == asset.Path, "新增匹配标签后智能文件夹结果自动按索引更新");
        var unavailable = await AddSmartFolderAsync("暂时不可用", rule with { Folder = "不存在的项目" });
        Check(collection?.Count == 0 && route.Folder == "不存在的项目" && EmptyTitle.Text == "保存的目录不可用",
            "原目录不可用时保留筛选范围");
        smartFolders.Remove(unavailable);
        await OpenSmartFolderAsync(smart);
        Check(collection?.Count == 1 && route.Sort == "name" && route.Kind == "image" && route.Filters == filters &&
            AdvancedFilterIndicator.Visibility == Visibility.Visible, "重新打开智能文件夹还原扩展名、大小和修改日期筛选");
        await NavigateAsync(previous);
    }

    private async Task VerifyAppearanceAsync()
    {
        var available = SidebarContentHeight;
        ChangeDirectoryHeight(available * 0.53);
        await UntilAsync(() => Math.Abs(SidebarSections.RowDefinitions[0].ActualHeight - available * 0.53) < 1, "目录和标签区域独立调整");
        ApplyAppIcon("light");
        await UntilAsync(() => TitleIcon.Source is Microsoft.UI.Xaml.Media.Imaging.BitmapImage { PixelWidth: > 0 } icon && icon.UriSource.LocalPath.EndsWith("winui-icon-light.ico"), "浅色图标实际加载");
        ApplyAppIcon("dark");
        await UntilAsync(() => TitleIcon.Source is Microsoft.UI.Xaml.Media.Imaging.BitmapImage { PixelWidth: > 0 } icon && icon.UriSource.LocalPath.EndsWith("winui-icon-dark.ico"), "深色图标实际加载");
    }

    private async Task VerifyFolderCountAlignmentAsync(string source)
    {
        var branchPath = "目录排序";
        var leafPath = branchPath + "/目录2";
        for (var attempt = 0; attempt < 20 && CurrentRoot?["available"]?.GetValue<bool>() != true; attempt++)
        {
            await CheckCatalogAsync();
            await Task.Delay(80);
        }
        var previous = folderNodes[(source, "")];
        await NavigateAsync(new("folder", source, leafPath));
        Check(PreviewHeading.Text == "目录概览" && PreviewWell.Visibility == Visibility.Collapsed,
            "浏览目录时右栏显示目录概览");
        Check(ReferenceEquals(previous, folderNodes[(source, "")]), "切换目录时复用侧栏目录树");

        static TextBlock? Counter(DependencyObject? parent)
        {
            if (parent == null) return null;
            if (parent is TextBlock { Name: "FolderTreeCount" } count) return count;
            for (var index = 0; index < VisualTreeHelper.GetChildrenCount(parent); index++)
                if (Counter(VisualTreeHelper.GetChild(parent, index)) is { } found) return found;
            return null;
        }

        async Task CheckColumnAsync(string label)
        {
            TextBlock?[] Numbers() => new[] { "", branchPath, leafPath }
                .Select(path => Counter(FolderTree.ContainerFromNode(folderNodes[(source, path)]))).ToArray();
            await UntilAsync(() => Numbers().All(number => number is { ActualWidth: > 0 } && long.TryParse(number.Text, out _)),
                label + "目录数量列");
            var edges = Numbers().Select(number => number!.TransformToVisual(FolderTree)
                .TransformPoint(new Windows.Foundation.Point(number.ActualWidth, 0)).X).ToArray();
            Check(edges.Max() - edges.Min() <= 1 && FolderTree.ActualWidth - edges.Max() is >= 0 and <= 32,
                $"{label}根目录与两级子目录数量均贴右对齐（{string.Join(", ", edges.Select(edge => edge.ToString("F0")))}）");
        }

        await CheckColumnAsync("默认宽度");
        var width = sidebarWidth;
        ChangePaneWidth(true, 154);
        await UntilAsync(() => Math.Abs(BodyGrid.ColumnDefinitions[0].ActualWidth - 154) <= 1, "收窄目录侧栏");
        await CheckColumnAsync("紧凑宽度");
        ChangePaneWidth(true, width);
    }

    private void VerifyWindowScaling()
    {
        var logical = new Windows.Graphics.SizeInt32(1000, 700);
        var roomy = new Windows.Graphics.RectInt32(0, 0, 2560, 1440);
        var at100 = WindowSizing.Fit(logical, roomy, 96);
        var at150 = WindowSizing.Fit(logical, roomy, 144);
        var at200 = WindowSizing.Fit(logical, new Windows.Graphics.RectInt32(0, 0, 1920, 1080), 192);
        Check(at100.Width == 1000 && at150.Width == 1500 && at150.Height == 1050 && at200.Width == 1872 && at200.Height == 1032,
            "模拟 100%、150%、200% DPI 时窗口按逻辑尺寸缩放并适应工作区");
    }

    private async Task VerifyPermanentRemovalAsync(string source)
    {
        await NavigateAsync(new("folder", source, "目录排序/目录2", Sort: "name"));
        var fixture = collection!.Row(0);
        await RecycleRowsAsync([fixture]);
        await NavigateAsync(new("trash"));
        var recycled = collection!.Row(0);
        var rejected = false;
        try { await service!.ActionAsync("purge", new { items = new[] { new { id = recycled.Identifier, root = recycled.Root } } }); }
        catch (ServiceException error) { rejected = error.Message.Contains("确认"); }
        Check(rejected && File.Exists(recycled.Path), "未明确确认时保留回收站原文件");
        await PurgeRowsAsync([recycled]);
        Check(collection?.Count == 0 && !File.Exists(recycled.Path) && !File.Exists(fixture.Path), "明确确认后仅移除所选回收站样本");
    }

    private async Task RunTrashMediaSmokeAsync(MediaAsset video, MediaAsset audio)
    {
        var videoOriginal = File.ReadAllBytes(video.Path);
        await RecycleRowsAsync([video, audio]);
        await NavigateAsync(new("trash"));
        Check(collection!.Count == 2 && collection.LoadedRows.Select(row => row.Path).Distinct().Count() == 2, "回收站以独立存放位置区分多项素材");
        var trashVideo = collection.LoadedRows.Single(row => row.Kind == "video");
        var trashAudio = collection.LoadedRows.Single(row => row.Kind == "audio");
        var collision = new byte[] { 9, 8, 7, 6 };
        await File.WriteAllBytesAsync(video.Path, collision);
        await SelectPositionsAsync([0, 1], trashVideo.Index, false);
        Check(chosen.Count == 2 && selected?.OriginalPath == video.Path, "回收站可多选，详情仍显示原路径");
        await UntilAsync(() => player?.PlaybackSession.NaturalDuration.TotalSeconds > 1, "读取回收站的视频本体");
        player!.Volume = 0;
        player.Play();
        await UntilAsync(() => player?.PlaybackSession.Position.TotalMilliseconds > 200, "回收站侧栏视频实际播放");
        await OpenQuickPreviewAsync();
        await UntilAsync(() => quickPreview?.ActivePlayer?.PlaybackSession.NaturalDuration.TotalSeconds > 1, "回收站快速预览视频");
        quickPreview!.ActivePlayer!.Play();
        await UntilAsync(() => quickPreview?.ActivePlayer?.PlaybackSession.Position.TotalMilliseconds > 200, "回收站快速窗口视频实际播放");
        await RestoreRowsAsync([trashVideo]);
        Check(quickPreview == null && Notice.Message.Contains("同名") && chosen.ContainsKey(trashVideo.Path) && File.ReadAllBytes(video.Path).SequenceEqual(collision), "同名还原冲突保留原件、回收站和当前选择");
        File.Move(video.Path, video.Path + ".替代文件");
        await SelectPositionsAsync([trashAudio.Index], trashAudio.Index, false);
        await UntilAsync(() => player?.PlaybackSession.NaturalDuration.TotalSeconds > 1, "读取回收站的音频本体");
        player!.Volume = 0;
        player.Play();
        await UntilAsync(() => player?.PlaybackSession.Position.TotalMilliseconds > 200, "回收站侧栏音频实际播放");
        await RestoreRowsAsync([trashVideo, trashAudio]);
        Check(collection!.Count == 0 && File.ReadAllBytes(video.Path).SequenceEqual(videoOriginal) && File.Exists(audio.Path), "冲突处理后可安全还原原始媒体");
        Notice.IsOpen = false;
    }

    private async Task RunOfflineSmokeAsync(string source, string sample)
    {
        var isolated = Path.Combine(Path.GetDirectoryName(source)!, "离线恢复测试");
        var disconnected = isolated + "-临时断开";
        var pinned = new FolderPin(isolated, "项目/场景");
        Directory.CreateDirectory(pinned.FullPath);
        File.Copy(sample, Path.Combine(pinned.FullPath, "封面.jpg"));
        await ConnectPathAsync(isolated);
        refreshTimer.Start();
        try
        {
            await UntilAsync(() => CurrentRoot?["available"]?.GetValue<bool>() == true && collection?.Count == 1 && !loading, "目录在后台确认在线", 20000);
            SetFolderPin(pinned, true);
            await OpenPinnedFolderAsync(((PinnedFolderRow[])PinnedFolders.ItemsSource).Single());
            Check(route.Folder == pinned.Folder && collection?.Count == 1, "快速访问直接进入深层项目目录");
            await SelectPositionsAsync([0], 0, false);
            await UntilAsync(() => PreviewImage.Source is Microsoft.UI.Xaml.Media.Imaging.BitmapImage { PixelWidth: > 0 }, "在线缓存图片");
            Directory.Move(isolated, disconnected);
            await UntilAsync(() => CurrentRoot?["available"]?.GetValue<bool>() == false && !loading, "后台识别目录离线", 22000);
            Check(LibraryOfflineNotice.IsOpen && RetryLibraryButton.IsEnabled && ConnectButton.Visibility == Visibility.Collapsed,
                "当前库离线时就地显示重试入口");
            Check(collection?.Count == 1 && selected != null && !OpenOriginalButton.IsEnabled && TagsBox.IsEnabled && FavoriteButton.IsEnabled,
                "离线保留索引，可编辑本机标签草稿和个人收藏");
            TagsBox.Text = "断线时补写";
            await UntilAsync(() => TagDraftText.Text.Contains("离线草稿"), "离线显示草稿保存提示");
            Check(!SaveTagsButton.IsEnabled && selected!.Tags.Length == 0, "离线草稿仅写工作区");
            await UntilAsync(() => PreviewImage.Source is Microsoft.UI.Xaml.Media.Imaging.BitmapImage { PixelWidth: > 0 }, "离线使用已缓存图片");
            await SetFavoriteAsync(true);
            Check(selected?.Favorite == true, "离线可更新个人收藏");
            await NavigateAsync(new("favorite"));
            Check(collection!.LoadedRows.All(row => !row.Path.StartsWith(isolated, StringComparison.OrdinalIgnoreCase)), "离线来源不混入聚合收藏");
            var offlinePin = ((PinnedFolderRow[])PinnedFolders.ItemsSource).Single();
            Check(offlinePin is { CanOpen: true, Status: "离线" }, "固定目录显示离线并保留索引入口");
            await OpenPinnedFolderAsync(offlinePin);
            Check(LibraryOfflineNotice.IsOpen && route.Folder == pinned.Folder && collection?.Count == 1,
                "从快速访问返回离线库的深层目录");
            await SelectPositionsAsync([0], 0, false);
            Check(TagsBox.Text == "断线时补写" && !SaveTagsButton.IsEnabled, "返回原素材时找回离线草稿");
            Directory.Move(disconnected, isolated);
            await RetryLibraryConnectionAsync();
            Check(!LibraryOfflineNotice.IsOpen && CurrentRoot?["available"]?.GetValue<bool>() == true,
                "重试后恢复同一素材库，无需重新连接或扫描");
            Check(((PinnedFolderRow[])PinnedFolders.ItemsSource).Single() is { Status.Length: 0, CanOpen: true },
                "素材库恢复连接后快速访问更新在线状态");
            await SaveTagsAsync();
            Check(selected?.Tags == "断线时补写", "恢复连接后可提交离线草稿");
            SetFolderPin(pinned, false);
            await NavigateAsync(new("favorite"));
            await UntilAsync(() => collection?.LoadedRows.Any(row => row.Path.StartsWith(isolated, StringComparison.OrdinalIgnoreCase)) == true && !loading, "目录恢复后自动出现在聚合收藏", 18000);
        }
        finally { refreshTimer.Stop(); }
    }

    private async Task RunShareAddressesSmokeAsync()
    {
        var source = Option("--smoke-samples") ?? throw new ArgumentException("缺少隔离 SMB 目录");
        var mapped = Option("--smoke-mapped") ?? throw new ArgumentException("缺少隔离映射盘");
        var parts = source[2..].Split('\\');
        var link = $"smb://{parts[0]}:445/" + string.Join("/", parts.Skip(1).Select(Uri.EscapeDataString));
        Check(string.Equals(WindowsSmbConnection.NormalizeInput(mapped), source, StringComparison.OrdinalIgnoreCase)
            && string.Equals(WindowsSmbConnection.NormalizeInput(link), source, StringComparison.OrdinalIgnoreCase),
            "真实映射盘和带中文、空格、井号与百分号的 SMB 链接解析到同一 UNC 地址");
        Check(WindowsSmbConnection.NormalizeInput("smb://[fe80::1%2512]/素材") == @"\\fe80--1s12.ipv6-literal.net\素材"
            && WindowsSmbConnection.NormalizeInput("smb://[fe80::1%12]/素材") == @"\\fe80--1s12.ipv6-literal.net\素材",
            "带 IPv6 区域编号的 SMB 链接可转换为 Windows 路径");
        foreach (var invalid in new[]
        {
            "smb://测试用户:仅测试密码@localhost/素材",
            "smb://localhost:1445/素材",
            "smb://localhost/素材/a%2Fb",
            "smb://localhost/素材/%2e%2e/其他库",
        })
        {
            try
            {
                _ = WindowsSmbConnection.NormalizeInput(invalid);
                throw new InvalidOperationException("无效 SMB 链接应提前拒绝");
            }
            catch (ArgumentException error)
            {
                Check(!error.Message.Contains("仅测试密码"), "拒绝无效链接且错误提示不回显链接内密码");
            }
        }

        var connection = Stopwatch.StartNew();
        await ConnectPathAsync(mapped);
        await UntilAsync(() => Roots.Count() == 1 && route.Mode == "folder"
            && string.Equals(route.Source, source, StringComparison.OrdinalIgnoreCase) && !loading,
            "首次从映射盘连接后自动打开规范化的库目录");
        await UntilAsync(() => CurrentRoot?["shared_tags"]?.GetValue<int>() == 1, "从映射盘连接后自动启用共享标签");
        smokeTimings["new_share_tags_ready_ms"] = connection.Elapsed.TotalMilliseconds;
        await NavigateAsync(new("folder", route.Source, "A"));
        await UntilAsync(() => collection?.Count == 1 && !loading, "打开同一素材库的项目子目录");
        await SelectPositionsAsync([0], 0, false);
        var id = selected?.Id ?? throw new InvalidOperationException("没有选中素材");
        TagsBox.Text = "别名切换前草稿";
        var scan = (await service!.CallAsync("scan_status"))["id"]?.ToString();
        Check(!string.IsNullOrEmpty(scan), "首次连接已完成扫描");
        foreach (var address in new[] { link, source, mapped })
        {
            await ConnectPathAsync(address);
            Check(Roots.Count() == 1 && route.Folder == "A" && selected?.Id == id
                && TagsBox.Text == "别名切换前草稿" && (await service.CallAsync("scan_status"))["id"]?.ToString() == scan,
                "重复连接同一库时保留目录、选中素材和标签草稿，且不重新扫描");
        }
    }

    private async Task RunShareLoginSmokeAsync()
    {
        var source = Option("--smoke-samples") ?? throw new ArgumentException("缺少隔离 SMB 目录");
        var share = WindowsSmbConnection.ShareRoot(source) ?? throw new ArgumentException("需要 UNC 目录");
        var extended = @"\\?\UNC\" + source[2..];
        Check(WindowsSmbConnection.ShareRoot(extended) == share &&
            WindowsSmbConnection.ShareRoot(@"C:\素材") == null, "只把 UNC 的共享根交给系统登录");
        var prompts = 0;
        smbReadErrorForSmoke = _ => WindowsSmbConnection.LogonFailure;
        smbSignInForSmoke = requested =>
        {
            if (requested != share) throw new InvalidOperationException("登录范围应当是原 NAS 共享根");
            prompts++;
            return WindowsSmbConnection.Cancelled;
        };
        await ConnectPathAsync(source);
        Check(prompts == 1 && !Roots.Any() && !scanning && !Notice.IsOpen,
            "取消 Windows 登录后不创建空索引");

        smbSignInForSmoke = _ =>
        {
            prompts++;
            smbReadErrorForSmoke = null;
            return 0;
        };
        await ConnectPathAsync(extended);
        Check(prompts == 2 && Roots.Count() == 1 && route.Mode == "folder",
            "系统登录成功后读取真实 UNC 路径并连接素材库");
        source = route.Source;
        refreshTimer.Start();
        await NavigateAsync(new("folder", source, "A"));
        await UntilAsync(() => CurrentRoot?["available"]?.GetValue<bool>() == true && collection?.Count == 1,
            "打开已连接库中的深层项目");
        await SelectPositionsAsync([0], 0, false);
        var row = selected ?? throw new InvalidOperationException("没有选中素材");
        TagsBox.Text = "登录前草稿";
        await ConnectPathAsync(source + "\\");
        Check(route.Folder == "A" && selected?.Id == row.Id && TagsBox.Text == "登录前草稿" &&
            Roots.Count() == 1 && prompts == 2, "再次打开已记住的库直接复用原目录、索引和草稿");

        var disconnected = source + "-断开";
        Directory.Move(source, disconnected);
        try
        {
            await service!.CallAsync("retry-root", new { path = source });
            await UntilAsync(() => LibraryOfflineNotice.IsOpen && !loading && selected?.Id == row.Id,
                "断开后仍能查看原项目", 24000);
            await RetryLibraryConnectionAsync();
            Check(LibraryOfflineNotice.IsOpen && prompts == 2 && TagsBox.Text == "登录前草稿",
                "目录离线时不弹登录窗口");

            smbReadErrorForSmoke = _ => WindowsSmbConnection.CredentialConflict;
            await RetryLibraryConnectionAsync();
            Check(prompts == 2 && Notice.Message.Contains("其他账号"), "账户冲突时保留现有 SMB 会话并显示原因");

            smbReadErrorForSmoke = _ => WindowsSmbConnection.LogonFailure;
            smbSignInForSmoke = requested =>
            {
                if (requested != share) throw new InvalidOperationException("重连应保持原 NAS 共享");
                prompts++;
                Directory.Move(disconnected, source);
                smbReadErrorForSmoke = null;
                return 0;
            };
            await RetryLibraryConnectionAsync();
            Check(prompts == 3 && !LibraryOfflineNotice.IsOpen && route.Folder == "A" &&
                selected?.Id == row.Id && TagsBox.Text == "登录前草稿" && SaveTagsButton.IsEnabled,
                "从离线入口重新登录后恢复原目录、选中素材和标签草稿");
            await SaveTagsAsync();
            Check(selected?.Tags.Contains("登录前草稿") == true, "恢复连接后能把草稿保存到原素材");
        }
        finally
        {
            refreshTimer.Stop();
            smbReadErrorForSmoke = smbSignInForSmoke = null;
            if (Directory.Exists(disconnected) && !Directory.Exists(source)) Directory.Move(disconnected, source);
        }
    }

    private async Task RunSharedStatusSmokeAsync()
    {
        ShowSharedLibraries(this, new RoutedEventArgs());
        await UntilAsync(() => sharedDialog?.IsLoaded == true && sharedRows != null, "打开共享标签状态窗口");
        Check(sharedRows!.Children.OfType<Microsoft.UI.Xaml.Controls.StackPanel>().Count() == 2 &&
            Roots.Any(root => SharedRootStatus(root) == "共享标签已连接") &&
            Roots.Any(root => SharedRootStatus(root) == "标签保存在本机"), "共享状态区分自动同步目录和本机目录");
        sharedDialog!.Hide();
        await UntilAsync(() => sharedDialog == null, "关闭共享标签状态窗口");
    }
    private async Task RunXdArtboardsSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 Adobe XD 工程样本目录"));
        var rows = collection!.LoadedRows.ToDictionary(row => row.Name);
        var row = rows["遮罩与渐变.xd"];
        await SelectPositionsAsync([row.Index], row.Index, false);
        await UntilAsync(() => PreviewImage.Source is BitmapSource { PixelWidth: > 0 } &&
            InspectorDocumentPages.CanNavigatePages, "Adobe XD 先显示封面和画板选择", 20000);
        Check(InspectorDocumentPages.PageIndex == -1, "封面载入时未渲染第一块画板");
        var clock = System.Diagnostics.Stopwatch.StartNew();
        await InspectorDocumentPages.OpenAsync(2);
        Check(InspectorDocumentPages.PageIndex == 2 &&
              PreviewImage.Source is BitmapSource { PixelWidth: 428, PixelHeight: 926 }, "检查器可打开遮罩画板");
        smokeTimings["检查器首次打开遮罩画板"] = clock.Elapsed.TotalMilliseconds;
        await InspectorDocumentPages.OpenAsync(3);
        Check(InspectorDocumentPages.PageIndex == 3, "检查器可切换到渐变画板");

        var flow = rows["界面流程.xd"];
        await SelectPositionsAsync([flow.Index], flow.Index, false);
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.DocumentPages.CanNavigatePages, "快速预览加载 12 个画板", 20000);
        clock.Restart();
        await quick.DocumentPages.OpenAsync(11);
        Check(quick.DocumentPages.PageIndex == 11 && quick.StillImageSize == (375, 667),
            "快速预览可直接打开另一工程第 12 个画板");
        smokeTimings["快速预览首次打开登录画板"] = clock.Elapsed.TotalMilliseconds;
        quick.Close();
    }

    private async Task RunSketchArtboardsSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 Sketch 样本目录"));
        var row = collection!.LoadedRows.Single(asset => asset.Name == "咖啡产品.sketch");
        await SelectPositionsAsync([row.Index], row.Index, false);
        await UntilAsync(() => PreviewImage.Source is BitmapSource { PixelWidth: > 0 } &&
            InspectorDocumentPages.CanNavigatePages, "Sketch 先显示工程封面并提供画板选择", 20000);
        Check(InspectorDocumentPages.PageIndex == -1, "工程封面和首个画板分开");
        await InspectorDocumentPages.OpenAsync(0);
        await UntilAsync(() => InspectorDocumentPages.PageIndex == 0 &&
            PreviewImage.Source is BitmapSource { PixelWidth: 375, PixelHeight: 1435 }, "检查器显示 Products 独立画板", 20000);
        await InspectorDocumentPages.OpenAsync(3);
        await UntilAsync(() => InspectorDocumentPages.PageIndex == 3 &&
            PreviewImage.Source is BitmapSource { PixelWidth: 114, PixelHeight: 48 }, "可以跳到不同尺寸的组件画板", 15000);

        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.DocumentPages.CanNavigatePages, "快速预览提供同一份画板列表", 12000);
        await quick.DocumentPages.OpenAsync(1);
        await UntilAsync(() => quick.DocumentPages.PageIndex == 1 &&
            quick.StillImageSize == (375, 1265), "快速预览显示 Product Card Overlay 独立画板", 20000);
        quick.Close();
    }

    private async Task RunFigmaArtboardsSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 Figma 样本目录"));
        var row = collection!.LoadedRows.Single(asset => asset.Name == "组件设计.fig");
        await SelectPositionsAsync([row.Index], row.Index, false);
        await UntilAsync(() => PreviewImage.Source is BitmapSource { PixelWidth: > 0 } &&
            InspectorDocumentPages.CanNavigatePages, "Figma 显示封面与画板目录", 20000);
        Check(InspectorDocumentPages.PageIndex == -1, "内嵌封面和页面独立显示");
        var clock = System.Diagnostics.Stopwatch.StartNew();
        await InspectorDocumentPages.OpenAsync(1);
        await UntilAsync(() => InspectorDocumentPages.PageIndex == 1 &&
            PreviewImage.Source is BitmapSource { PixelWidth: 638, PixelHeight: 1152 }, "检查器打开独立画板", 20000);
        smokeTimings["检查器打开首个 Figma 画板"] = clock.Elapsed.TotalMilliseconds;

        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.DocumentPages.CanNavigatePages, "快速预览显示 Figma 画板目录", 12000);
        await quick.DocumentPages.OpenAsync(0);
        await UntilAsync(() => quick.DocumentPages.PageIndex == 0 && quick.StillImageReady, "快速预览打开整页", 20000);
        var canvas = quick.StillImageSize;
        await quick.DocumentPages.OpenAsync(3);
        await UntilAsync(() => quick.DocumentPages.PageIndex == 3 && quick.StillImageReady &&
            quick.StillImageSize != canvas, "快速预览打开分区中的独立画板", 20000);
        quick.Close();
    }

    private async Task RunIdmlOfflineSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 IDML 样本目录"));
        var row = collection!.LoadedRows.Single(asset => asset.Name == "画册.idml");
        await SelectPositionsAsync([row.Index], row.Index, false);
        await UntilAsync(() => PreviewImage.Source is BitmapSource { PixelHeight: > 0 } &&
            InspectorDocumentPages.CanNavigatePages, "检查器离线绘制 IDML 首页", 20000);
        var cover = PreviewImage.Source;
        await InspectorDocumentPages.OpenAsync(2);
        await UntilAsync(() => InspectorDocumentPages.PageIndex == 2 &&
            PreviewImage.Source is BitmapSource { PixelWidth: > 0 } && PreviewImage.Source != cover,
            "检查器跳转到第三页", 20000);
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.DocumentPages.CanNavigatePages && quick.StillImageReady,
            "快速预览显示 IDML 页面入口", 20000);
        await quick.DocumentPages.OpenAsync(7);
        await UntilAsync(() => quick.DocumentPages.PageIndex == 7 && quick.StillImageReady,
            "快速预览跳转到第八页", 20000);
        quick.Close();
    }

    private async Task RunIdmlLinksSmokeAsync()
    {
        var source = Option("--smoke-samples") ?? throw new ArgumentException("缺少 IDML 样本目录");
        var replacement = Option("--smoke-link-replacement") ?? throw new ArgumentException("缺少链接替换样本");
        await ConnectPathAsync(source);
        await NavigateAsync(route with { Recursive = false });
        sourceWatchTimer.Start();
        var row = collection!.LoadedRows.Single(asset => asset.Name == "链接画册.idml");
        await SelectPositionsAsync([row.Index], row.Index, false);
        await UntilAsync(() => PreviewImage.Source is BitmapSource { PixelHeight: > 0 } &&
            InspectorDocumentPages.CanNavigatePages, "IDML 首次预览登记链接", 20000);
        await InspectorDocumentPages.OpenAsync(1);
        Check(InspectorDocumentPages.PageIndex == 1, "打开包含链接图片的第二页");
        var before = await ReadPosterPathAsync(selected!, offline: true, interactive: true, documentPage: 1);
        Check(before != null && File.Exists(before), "旧的第二页保存在本机");
        var listing = await service!.CallAsync("items", new { extensions = "idml", search = row.Name });
        var revision = listing["files"]!.AsArray().Single()?["project_preview_revision"]?.ToString();
        Check(revision?.Contains("idml-links:", StringComparison.Ordinal) == true, "IDML 链接版本进入预览索引");
        await UntilAsync(() => sourceWatch != null && learnedPreviewPaths.Asset == row.Id &&
            learnedPreviewPaths.Paths.Length > 0, "监听 IDML 的链接文件");
        Check(!route.Recursive, "关闭包含子文件夹时仍监听链接图片");

        var priorImage = PreviewImage.Source;
        var imagePath = Path.Combine(source, "Links", "较大彩色图片.png");
        var modified = File.GetLastWriteTimeUtc(imagePath);
        File.Copy(replacement, imagePath, overwrite: true);
        File.SetLastWriteTimeUtc(imagePath, modified.AddSeconds(2));
        await UntilAsync(() => selected?.Id == row.Id && selected.ProjectPreviewRevision != revision &&
            selected.ProjectPreviewRevision?.Contains("idml-links:", StringComparison.Ordinal) == true &&
            InspectorDocumentPages.PageIndex == 1 && PreviewImage.Source is BitmapSource { PixelWidth: > 0 } &&
            !ReferenceEquals(PreviewImage.Source, priorImage), "同事换图后自动刷新当前页", 25000);
        var after = await ReadPosterPathAsync(selected!, offline: true, interactive: true, documentPage: 1);
        Check(after != null && after != before && !File.ReadAllBytes(after).SequenceEqual(File.ReadAllBytes(before!)),
            "第二页已显示替换后的图片并使用新的本机缓存");
    }

    private async Task RunRasterLayersSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少分层工程样本目录"));
        var rows = collection!.LoadedRows.ToDictionary(row => row.Name);
        var krita = rows["分层插画.kra"];
        await SelectPositionsAsync([krita.Index], krita.Index, false);
        await UntilAsync(() => PreviewImage.Source is BitmapSource { PixelWidth: 1000, PixelHeight: 753 } &&
            MetadataText.Text.Contains("1000 × 753", StringComparison.Ordinal), "Krita 显示存档合成图和实际尺寸", 20000);
        InspectorPhotoshopLayers.ShowPicker();
        await UntilAsync(() => InspectorPhotoshopLayers.Entries is { Count: > 6 }, "检查器读取分组和像素图层");
        var layers = InspectorPhotoshopLayers.Entries!;
        Check(layers.Any(x => x is { Name: "Group 2 (nested in Group 1)", Kind: "group", Depth: 1 }) &&
              layers.Any(x => x is { Name: "effect", Previewable: true, Depth: 1 }), "Krita 嵌套分组和蒙版层级正确");
        var top = layers.Single(x => x.Name == "topmost layer");
        await InspectorPhotoshopLayers.OpenAsync(top.Id);
        Check(InspectorPhotoshopLayers.SelectedLayer == top.Id, "检查器可打开 Krita 原始像素图层");
        await InspectorPhotoshopLayers.OpenAsync(-1);

        var ora = rows["分组素材.ora"];
        await SelectPositionsAsync([ora.Index], ora.Index, false);
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.StillImageReady, "快速预览显示 OpenRaster 存档画布", 20000);
        quick.PhotoshopLayers.ShowPicker();
        await UntilAsync(() => quick.PhotoshopLayers.Entries is { Count: > 4 }, "快速预览读取 OpenRaster 图层");
        var hidden = quick.PhotoshopLayers.Entries!.Single(x => x.Name == "SmallSimple");
        Check(hidden is { Visible: false, Depth: 1, Previewable: true }, "OpenRaster 隐藏组内的图层可以单独查看");
        await quick.PhotoshopLayers.OpenAsync(hidden.Id);
        Check(quick.PhotoshopLayers.SelectedLayer == hidden.Id && quick.StillImageSize == (1600, 1393),
            "快速预览保持 OpenRaster 画布比例及图层位置");
        quick.Close();
    }

    private async Task RunProcreateTimelapseSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少绘制过程样本目录"));
        var rows = collection!.LoadedRows.ToDictionary(row => row.Name);
        var row = rows["多段录像.procreate"];
        await SelectPositionsAsync([row.Index], row.Index, false);
        await UntilAsync(() => ProjectPreviewButton.Visibility == Visibility.Visible &&
            PreviewImage.Source is BitmapSource { PixelWidth: > 0 }, "先显示画布和绘制过程入口", 20000);
        var clock = System.Diagnostics.Stopwatch.StartNew();
        OnProjectPreviewClick(ProjectPreviewButton, new RoutedEventArgs());
        await UntilAsync(() => inspectorPlayback is { Ready: true } &&
            inspectorPlayback.Position > TimeSpan.Zero, "侧栏首次打开多段绘制过程并播放", 30000);
        smokeTimings["从点击到侧栏视频开始播放"] = clock.Elapsed.TotalMilliseconds;
        Check(inspectorPlayback!.Duration > TimeSpan.FromSeconds(40), "播放列表含有最后一段录像");
        var nearEnd = TimeSpan.FromSeconds(38);
        await inspectorPlayback.SeekAsync(nearEnd);
        await UntilAsync(() => inspectorPlayback?.Position >= nearEnd - TimeSpan.FromMilliseconds(250), "原生播放器可跳到末段", 15000);
        StopPlayer();

        var single = rows["单段录像.procreate"];
        await SelectPositionsAsync([single.Index], single.Index, false);
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.StillImageReady && quick.CanPlayProjectVideo, "快速预览显示封面和播放入口", 20000);
        await quick.PlayProjectVideoAsync();
        await UntilAsync(() => quick.ActivePlayer != null && quick.PlaybackPosition > TimeSpan.Zero,
            "快速预览可播放单段原始录像", 30000);
        quick.Close();

        var still = rows["仅画布.procreate"];
        await SelectPositionsAsync([still.Index], still.Index, false);
        await UntilAsync(() => PreviewImage.Source is BitmapSource { PixelWidth: > 0 }, "无录像工程仍可看画布");
        Check(ProjectPreviewButton.Visibility == Visibility.Collapsed, "无录像工程隐藏播放入口");
    }

    private async Task RunProcreatePreviewSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 Procreate 工程样本目录"));
        var rows = collection!.LoadedRows.ToDictionary(row => row.Name);
        var old = rows["分层画布.procreate"];
        await SelectPositionsAsync([old.Index], old.Index, false);
        await UntilAsync(() => selected?.Id == old.Id && PreviewImage.Source is BitmapSource { PixelWidth: 1600, PixelHeight: 1387 } &&
            MetadataText.Text.Contains("2118 × 1836", StringComparison.Ordinal), "旧版 LZO 工程显示旋转后的大图和画布尺寸");
        InspectorPhotoshopLayers.ShowPicker();
        await UntilAsync(() => InspectorPhotoshopLayers.Entries?.Count == 80, "展开真实 Procreate 分层工程的 79 条目录");
        var oldLayers = InspectorPhotoshopLayers.Entries!;
        Check(oldLayers.Any(item => item is { Name: "Divide", Kind: "group", Depth: 0 }) &&
              oldLayers.Any(item => item is { Name: "Inserted Image", Depth: 1, Previewable: true }), "分组和组内图层层级一致");
        var paint = oldLayers.Single(item => item.Name == "Layer 79");
        await InspectorPhotoshopLayers.OpenAsync(paint.Id);
        Check(InspectorPhotoshopLayers.SelectedLayer == paint.Id, "单独显示旧版 LZO 像素图层");

        var masked = rows["蒙版画布.procreate"];
        await SelectPositionsAsync([masked.Index], masked.Index, false);
        await UntilAsync(() => selected?.Id == masked.Id && PreviewImage.Source is BitmapSource { PixelWidth: 1600, PixelHeight: 1600 } &&
            MetadataText.Text.Contains("300 dpi", StringComparison.Ordinal), "新版 LZ4 工程显示已保存的大图和 DPI");
        InspectorPhotoshopLayers.ShowPicker();
        await UntilAsync(() => InspectorPhotoshopLayers.Entries?.Count == 3, "图层和蒙版可在目录中区分");
        var mask = InspectorPhotoshopLayers.Entries!.Single(item => item.Name == "Layer Mask");
        Check(mask.Depth == 1 && mask.Previewable, "蒙版是所属图层的子项");
        await InspectorPhotoshopLayers.OpenAsync(mask.Id);
        Check(InspectorPhotoshopLayers.SelectedLayer == mask.Id, "检查器可打开独立蒙版");
        await InspectorPhotoshopLayers.OpenAsync(-1);
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.StillImageSize == (1600, 1600), "快速预览显示 Procreate 合成大图");
        quick.PhotoshopLayers.ShowPicker();
        await UntilAsync(() => quick.PhotoshopLayers.Entries?.Count == 3, "快速预览复用 Procreate 图层目录");
        await quick.PhotoshopLayers.OpenAsync(mask.Id);
        Check(quick.PhotoshopLayers.SelectedLayer == mask.Id, "快速预览可切换到蒙版");
        quick.Close();
    }

    private async Task RunAffinityPreviewSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 Affinity 工程样本目录"));
        var rows = collection!.LoadedRows.ToDictionary(row => row.Name);
        foreach (var (name, width, height, version) in new[]
                 { ("旧版设计.afdesign", 512, 512, 9), ("照片.afphoto", 512, 512, 11), ("版面.afpub", 512, 288, 11),
                   ("统一工程.af", 512, 360, 12) })
        {
            var asset = rows[name];
            Check(asset.Kind == "project", $"{name}归入设计工程");
            await SelectPositionsAsync([asset.Index], asset.Index, false);
            await UntilAsync(() => selected?.Id == asset.Id && PreviewImage.Source is BitmapSource image &&
                image.PixelWidth == width && image.PixelHeight == height &&
                MetadataText.Text.Contains($"Affinity 工程格式版本   {version}", StringComparison.Ordinal),
                $"{name}显示保存的合成画面及工程版本");
            InspectorPhotoshopLayers.ShowPicker();
            await UntilAsync(() => InspectorPhotoshopLayers.Entries is { Count: > 1 }, $"{name}读取图层目录");
            if (version == 9)
            {
                var raster = InspectorPhotoshopLayers.Entries!.First(layer => layer.Id >= 0 && layer.Previewable);
                await InspectorPhotoshopLayers.OpenAsync(raster.Id);
                Check(InspectorPhotoshopLayers.SelectedLayer == raster.Id && PreviewImage.Source is BitmapSource { PixelWidth: > 0 },
                      "可单独预览 Affinity 的 RGB 像素图层");
                await InspectorPhotoshopLayers.OpenAsync(-1);
            }
        }
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.StillImageSize == (512, 360), "快速预览显示 Affinity 已保存的合成画面");
        quick.PhotoshopLayers.ShowPicker();
        await UntilAsync(() => quick.PhotoshopLayers.Entries is { Count: > 1 }, "快速预览可查看 Affinity 图层目录");
        quick.Close();
    }

    private async Task RunClipPreviewSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 Clip Studio Paint 样本目录"));
        var rows = collection!.LoadedRows.ToDictionary(row => row.Name);
        var asset = rows["分层手稿.clip"];
        await SelectPositionsAsync([asset.Index], asset.Index, false);
        await UntilAsync(() => PreviewImage.Source is BitmapSource { PixelWidth: 928, PixelHeight: 647 } &&
            MetadataText.Text.Contains("72 dpi", StringComparison.Ordinal), "检查器显示实际画布和 DPI");
        InspectorPhotoshopLayers.ShowPicker();
        await UntilAsync(() => InspectorPhotoshopLayers.Entries?.Count == 130, "展开原生 CLIP 图层目录");
        var layers = InspectorPhotoshopLayers.Entries!;
        Check(layers.Any(layer => layer is { Name: "Folder 1", Kind: "group", Depth: 0 }) &&
              layers.Any(layer => layer is { Name: "mas|rel|invis Copy", Visible: false, Depth: 1 }),
              "保留分组层级和隐藏状态");
        var adjustment = layers.Single(layer => layer.Name == "Level Correction 1");
        Check(!adjustment.Previewable, "调整图层标记为仅信息");
        var layer = layers.Single(item => item.Name == "Layer 2 opacity");
        await InspectorPhotoshopLayers.OpenAsync(layer.Id);
        Check(PreviewImage.Source is BitmapSource { PixelWidth: 1024, PixelHeight: 768 }, "检查器显示独立像素图层");
        await InspectorPhotoshopLayers.OpenAsync(-1);
        Check(PreviewImage.Source is BitmapSource { PixelWidth: 928, PixelHeight: 647 }, "可返回 CLIP 合成图");

        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.StillImageSize == (928, 647), "快速预览显示 CLIP 合成图");
        quick.PhotoshopLayers.ShowPicker();
        await UntilAsync(() => quick.PhotoshopLayers.Entries?.Count == 130, "快速预览复用图层目录");
        await quick.PhotoshopLayers.OpenAsync(layer.Id);
        Check(quick.StillImageSize == (1024, 768), "快速预览显示 CLIP 单独图层");
        quick.Close();
    }

    private async Task RunXcfPreviewSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 GIMP XCF 样本目录"));
        var rows = collection!.LoadedRows.ToDictionary(row => row.Name);
        foreach (var (name, width, height, depth) in new[]
            { ("普通图层 RLE.xcf", 256, 160, 8), ("线性 16 位 Zlib.xcf", 288, 192, 16), ("复杂图层组.xcf", 300, 180, 8) })
        {
            var asset = rows[name];
            var clock = Stopwatch.StartNew();
            await SelectPositionsAsync([asset.Index], asset.Index, false);
            await UntilAsync(() => selected?.Id == asset.Id && PreviewImage.Source is BitmapSource bitmap &&
                bitmap.PixelWidth == width && bitmap.PixelHeight == height &&
                MetadataText.Text.Contains($"位深   {depth} 位", StringComparison.Ordinal), $"{name} 显示实际画布、尺寸和位深", 65000);
            smokeTimings[$"{name} 选中到合成图"] = clock.Elapsed.TotalMilliseconds;
            InspectorPhotoshopLayers.ShowPicker();
            await UntilAsync(() => InspectorPhotoshopLayers.Entries is { Count: >= 3 }, $"{name} 展开图层列表");
            var entries = InspectorPhotoshopLayers.Entries!;
            if (name.StartsWith("普通", StringComparison.Ordinal))
            {
                var hidden = entries.Single(entry => entry.Name == "隐藏绿层");
                Check(!hidden.Visible, "保留隐藏图层的可见状态");
                await InspectorPhotoshopLayers.OpenAsync(hidden.Id);
                Check(PreviewImage.Source is BitmapSource { PixelWidth: 64, PixelHeight: 64 }, "可单独打开隐藏层");
                await InspectorPhotoshopLayers.OpenAsync(-1);
                Check(PreviewImage.Source is BitmapSource { PixelWidth: 256, PixelHeight: 160 }, "可切回完整合成图");
            }
            else if (name.StartsWith("复杂", StringComparison.Ordinal))
            {
                Check(entries.Any(entry => entry.Kind == "group") &&
                    entries.Any(entry => entry.Name == "正片叠底" && entry.Depth == 1), "保留复杂工程的图层组和层级");
            }
        }
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.StillImageSize == (300, 180), "快速预览显示复杂 XCF 合成图");
        quick.PhotoshopLayers.ShowPicker();
        await UntilAsync(() => quick.PhotoshopLayers.Entries is {Count: 6}, "快速预览复用图层目录缓存");
        var child = quick.PhotoshopLayers.Entries!.Single(entry => entry.Name == "正片叠底");
        await quick.PhotoshopLayers.OpenAsync(child.Id);
        Check(quick.StillImageSize == (114, 104), "快速预览单独显示组内的图层画面");
        quick.Close();
    }

    private async Task RunAnimateScenesSmokeAsync(bool verifyFrames = false)
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 Animate 样本目录"));
        foreach (var name in new[] { "场景样片.fla", "场景样片.xfl" })
        {
            var row = collection!.LoadedRows.Single(item => item.Name == name);
            var clock = Stopwatch.StartNew();
            await SelectPositionsAsync([row.Index], row.Index, false);
            await UntilAsync(() => PreviewImage.Source is BitmapSource { PixelWidth: 160, PixelHeight: 100 } &&
                InspectorDocumentPages.CanNavigatePages, $"{name} 显示舞台、场景目录和预览入口", 12000);
            smokeTimings[$"{name} 首次显示场景"] = clock.Elapsed.TotalMilliseconds;
            if (verifyFrames)
            {
                await InspectorDocumentPages.LoadKeyframesAsync();
                Check(InspectorDocumentPages.SavedKeyframes.SequenceEqual(new[] { 0, 6, 13 }), $"{name} 检查器读取已存关键帧");
                clock.Restart();
                await InspectorDocumentPages.OpenKeyframeAsync(6);
                Check(InspectorDocumentPages.KeyframeIndex == 6 && InspectorDocumentPages.PageIndex == 0,
                    $"{name} 检查器打开第七帧并保持场景位置");
                smokeTimings[$"{name} 首次显示第七帧"] = clock.Elapsed.TotalMilliseconds;
            }
            clock.Restart();
            await InspectorDocumentPages.OpenAsync(1);
            Check(InspectorDocumentPages.PageIndex == 1 && PreviewImage.Source is BitmapSource { PixelWidth: 160 },
                $"{name} 检查器切换第二场景");
            smokeTimings[$"{name} 首次切场景"] = clock.Elapsed.TotalMilliseconds;
            if (verifyFrames)
            {
                await InspectorDocumentPages.LoadKeyframesAsync();
                Check(InspectorDocumentPages.SavedKeyframes.SequenceEqual(new[] { 0, 4 }) && InspectorDocumentPages.KeyframeIndex == -1,
                    $"{name} 切场景后加载对应关键帧目录");
            }
            await OpenQuickPreviewAsync();
            var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
            await UntilAsync(() => quick.DocumentPages.CanNavigatePages, $"{name} 快速预览识别场景目录", 12000);
            await quick.DocumentPages.OpenAsync(0);
            Check(quick.DocumentPages.PageIndex == 0 && quick.StillImageSize == (160, 100), $"{name} 快速预览读取第一个场景");
            if (verifyFrames)
            {
                await quick.DocumentPages.LoadKeyframesAsync();
                await quick.DocumentPages.OpenKeyframeAsync(13);
                Check(quick.DocumentPages.KeyframeIndex == 13 && quick.StillImageSize == (160, 100), $"{name} 快速预览打开第十四帧");
            }
            quick.Close();
        }
    }

    private async Task RunPhotoshopLayersSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 Photoshop 样本目录"));
        var rows = collection!.LoadedRows.ToDictionary(row => row.Name);
        foreach (var name in new[] { "分层稿件.psd", "分层稿件.psb" })
        {
            var row = rows[name];
            await SelectPositionsAsync([row.Index], row.Index, false);
            await UntilAsync(() => PreviewImage.Source is BitmapSource { PixelWidth: 480 } &&
                InspectorPhotoshopLayers.Visibility == Visibility.Visible, $"{name} 先显示合成图");
            var clock = Stopwatch.StartNew();
            InspectorPhotoshopLayers.ShowPicker();
            try
            {
                await UntilAsync(() => InspectorPhotoshopLayers.Entries?.Count == 5 && InspectorPhotoshopLayers.ListVisible,
                    $"{name} 显示图层列表", 6000);
            }
            catch (TimeoutException error)
            {
                throw new InvalidOperationException($"{name} 图层列表 · 展开 {InspectorPhotoshopLayers.PickerOpen} · " +
                    $"项数 {InspectorPhotoshopLayers.Entries?.Count} · {InspectorPhotoshopLayers.LayerStatus}", error);
            }
            smokeTimings[$"{name} 冷缓存打开图层列表"] = clock.Elapsed.TotalMilliseconds;
            var entries = InspectorPhotoshopLayers.Entries!;
            Check(entries[1] is { Name: "标记组", Depth: 0, Kind: "group" } &&
                entries[2] is { Name: "半透明标记", Depth: 1, Visible: false }, $"{name} 显示 Photoshop 的分组与隐藏状态");
            clock.Restart();
            await InspectorPhotoshopLayers.OpenAsync(entries[2].Id);
            smokeTimings[$"{name} 首次读取图层画面"] = clock.Elapsed.TotalMilliseconds;
            Check(PreviewImage.Source is BitmapSource { PixelWidth: 144, PixelHeight: 96 },
                $"{name} 检查器显示独立图层");
            await InspectorPhotoshopLayers.OpenAsync(-1);
            Check(PreviewImage.Source is BitmapSource { PixelWidth: 480 }, $"{name} 返回合成图");
            InspectorPhotoshopLayers.HidePicker();
            await UntilAsync(() => !InspectorPhotoshopLayers.PickerOpen, $"{name} 关闭图层菜单");
            if (name.EndsWith(".psb", StringComparison.Ordinal))
            {
                await OpenQuickPreviewAsync();
                var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
                await UntilAsync(() => quick.StillImageSize.Width == 480 && quick.PhotoshopLayers.Visibility == Visibility.Visible,
                    "快速预览显示 PSB 图层入口");
                quick.PhotoshopLayers.ShowPicker();
                await UntilAsync(() => quick.PhotoshopLayers.Entries?.Count == 5 && quick.PhotoshopLayers.ListVisible,
                    "快速预览显示 PSB 图层列表");
                await quick.PhotoshopLayers.OpenAsync(entries[2].Id);
                Check(quick.StillImageSize == (144, 96), "快速预览显示 PSB 独立图层");
                quick.Close();
            }
        }
        var reference = rows["实际工程.psd"];
        await SelectPositionsAsync([reference.Index], reference.Index, false);
        await UntilAsync(() => selected?.Id == reference.Id && InspectorPhotoshopLayers.Visibility == Visibility.Visible,
            "真实分层工程可打开图层入口");
        InspectorPhotoshopLayers.ShowPicker();
        await UntilAsync(() => InspectorPhotoshopLayers.Entries?.Any(entry => entry.Depth > 0) == true,
            "真实分层工程识别组内图层");
        if (Option("--smoke-large-psb") != null)
        {
            var large = rows["超大图层.psb"];
            var clock = Stopwatch.StartNew();
            await SelectPositionsAsync([large.Index], large.Index, false);
            await UntilAsync(() => selected?.Id == large.Id && InspectorPhotoshopLayers.Visibility == Visibility.Visible,
                "打开超过 4 GiB 的 PSB 图层入口");
            if (Option("--smoke-merged-psb") != null)
            {
                await UntilAsync(() => PreviewImage.Source is BitmapSource { PixelWidth: 480, PixelHeight: 270 },
                    "超过 4 GiB 的 PSB 无内嵌缩略图也能显示合成图");
                smokeTimings["大 PSB 首次显示合成图"] = clock.Elapsed.TotalMilliseconds;
            }
            clock.Restart();
            InspectorPhotoshopLayers.ShowPicker();
            await UntilAsync(() => InspectorPhotoshopLayers.Entries?.Count == 3 && InspectorPhotoshopLayers.ListVisible,
                "超过 4 GiB 的 PSB 显示图层列表");
            smokeTimings["大 PSB 首次读取图层列表"] = clock.Elapsed.TotalMilliseconds;
            var detail = InspectorPhotoshopLayers.Entries!.Single(entry => entry.Name == "远端图层");
            clock.Restart();
            await InspectorPhotoshopLayers.OpenAsync(detail.Id);
            smokeTimings["大 PSB 首次读取图层画面"] = clock.Elapsed.TotalMilliseconds;
            Check(PreviewImage.Source is BitmapSource { PixelWidth: 144, PixelHeight: 96 },
                "直接显示位于 4 GiB 偏移之后的图层");
            if (Option("--smoke-merged-psb") != null)
            {
                clock.Restart();
                await InspectorPhotoshopLayers.OpenAsync(-1);
                Check(PreviewImage.Source is BitmapSource { PixelWidth: 480, PixelHeight: 270 },
                    "超过 4 GiB 的 PSB 从单图层返回缓存的合成图");
                smokeTimings["大 PSB 返回合成图"] = clock.Elapsed.TotalMilliseconds;
            }
        }
    }

    private async Task RunPhotoshopCanvasSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 Photoshop 画布样本目录"));
        var rows = collection!.LoadedRows.ToDictionary(row => row.Name);
        await WaitForGridViewportAsync("首次进库直接显示巨幅 Photoshop 缩略图", 12000);
        foreach (var name in new[] { "RAW.psb", "RLE.psb", "ZIP.psd", "ZIP预测.psb" })
        {
            var row = rows[name];
            var clock = Stopwatch.StartNew();
            await SelectPositionsAsync([row.Index], row.Index, false);
            await UntilAsync(() => selected?.Id == row.Id && PreviewImage.Source is BitmapSource { PixelWidth: 1600 },
                $"{name} 从大画布生成 1600 像素的预览");
            smokeTimings[$"{name} 选中到详情预览"] = clock.Elapsed.TotalMilliseconds;
        }
        Check(rows.Values.All(row => row.Poster?.PixelWidth > 0), "四种 Photoshop 压缩均显示缩略图");
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.StillImageSize.Width == 1600, "快速预览读取缓存的巨幅 Photoshop 合成图");
        quick.Close();
    }

    private async Task RunAfterEffectsTimelineSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 After Effects 样本目录"));
        var assets = collection!.LoadedRows.ToDictionary(row => row.Name);
        foreach (var name in new[] { "实际工程.aep", "实际工程.aepx" })
        {
            var row = assets[name];
            await SelectPositionsAsync([row.Index], row.Index, false);
            await UntilAsync(() => selected?.Id == row.Id && InspectorAfterEffects.Visibility == Visibility.Visible,
                $"{name} 显示合成入口");
            var clock = Stopwatch.StartNew();
            InspectorAfterEffects.ShowTimeline();
            await UntilAsync(() => InspectorAfterEffects.Compositions?.Count == 6 && InspectorAfterEffects.TimelineLayers?.Count == 1,
                $"{name} 显示合成和图层");
            smokeTimings[$"{name} 首次打开合成浏览"] = clock.Elapsed.TotalMilliseconds;
            var parent = InspectorAfterEffects.Compositions!.Single(comp => comp.Name == "124-precomp-Pre");
            var child = InspectorAfterEffects.Compositions!.Single(comp => comp.Name == "Pre");
            clock.Restart();
            await InspectorAfterEffects.SelectCompositionAsync(parent.Id);
            smokeTimings[$"{name} 首次打开预合成所在时间线"] = clock.Elapsed.TotalMilliseconds;
            var layer = InspectorAfterEffects.TimelineLayers!.Single();
            Check(layer.SourceComposition == child.Id && layer.Caption.Contains("0–5 秒", StringComparison.Ordinal) &&
                layer.RangeVisibility == Visibility.Visible && InspectorAfterEffects.TimelineSummary.Contains("1920 × 1080", StringComparison.Ordinal),
                $"{name} 显示图层入出点、时间条、合成尺寸和预合成关系");
            await InspectorAfterEffects.FollowLayerAsync(layer);
            Check(InspectorAfterEffects.TimelineLayers?.Single().Name == "1. L", $"{name} 可进入预合成");
            await InspectorAfterEffects.BackAsync();
            Check(InspectorAfterEffects.TimelineLayers?.Single().SourceComposition == child.Id, $"{name} 可返回上一层");
        }
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.EffectTimeline.Visibility == Visibility.Visible, "快速预览显示 AEPX 合成入口");
        quick.EffectTimeline.ShowTimeline();
        await UntilAsync(() => quick.EffectTimeline.Compositions?.Count == 6 && quick.EffectTimeline.TimelineLayers?.Count == 1,
            "快速预览可读取缓存的合成时间线");
        quick.Close();
        if (Option("--smoke-after-effects-frame") is { } renderMode)
        {
            InspectorAfterEffects.SelectPreviewFrame(18);
            var clock = Stopwatch.StartNew();
            await InspectorAfterEffects.RenderFrameAsync();
            smokeTimings["合成预览接口耗时"] = clock.Elapsed.TotalMilliseconds;
            if (renderMode == "available")
            {
                Check(InspectorAfterEffects.HasFrame &&
                    PreviewImage.Source is BitmapSource { PixelWidth: 144, PixelHeight: 96 },
                    $"合成画面显示在原生预览区 · {InspectorAfterEffects.FrameMessage}");
            }
            else
            {
                Check(!InspectorAfterEffects.HasFrame &&
                    InspectorAfterEffects.FrameMessage.Contains("未找到 After Effects 渲染器", StringComparison.Ordinal),
                    $"未安装渲染器时显示原因 · {InspectorAfterEffects.FrameMessage}");
            }
        }
        if (Option("--smoke-timeline-png") is { } imagePath) await CaptureTimelineAsync(InspectorAfterEffects, imagePath);
    }

    private static async Task CaptureTimelineAsync(UIElement timeline, string imagePath)
    {
        var bitmap = new RenderTargetBitmap();
        await bitmap.RenderAsync(timeline);
        var buffer = await bitmap.GetPixelsAsync();
        using var reader = Windows.Storage.Streams.DataReader.FromBuffer(buffer);
        var pixels = new byte[buffer.Length];
        reader.ReadBytes(pixels);
        using var file = new FileStream(imagePath, FileMode.Create, FileAccess.ReadWrite);
        using var output = file.AsRandomAccessStream();
        var encoder = await Windows.Graphics.Imaging.BitmapEncoder.CreateAsync(Windows.Graphics.Imaging.BitmapEncoder.PngEncoderId, output);
        encoder.SetPixelData(Windows.Graphics.Imaging.BitmapPixelFormat.Bgra8, Windows.Graphics.Imaging.BitmapAlphaMode.Premultiplied,
            (uint)bitmap.PixelWidth, (uint)bitmap.PixelHeight, 96, 96, pixels);
        await encoder.FlushAsync();
    }

    private async Task RunAfterEffectsRenderSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 After Effects 渲染样本目录"));
        var asset = collection!.LoadedRows.Single(row => row.Name == "实测画面.aep");
        await SelectPositionsAsync([asset.Index], asset.Index, false);
        await UntilAsync(() => selected?.Id == asset.Id && InspectorAfterEffects.Visibility == Visibility.Visible,
            "打开模拟 NAS 上的 AE 工程");
        InspectorAfterEffects.ShowTimeline();
        await UntilAsync(() => InspectorAfterEffects.TimelineLayers?.Count == 2,
            "真实渲染样本显示两个图层");
        InspectorAfterEffects.SelectPreviewFrame(18);
        var clock = Stopwatch.StartNew();
        await InspectorAfterEffects.RenderFrameAsync();
        smokeTimings["Adobe 渲染并显示新画面"] = clock.Elapsed.TotalMilliseconds;
        Check(InspectorAfterEffects.HasFrame &&
            PreviewImage.Source is BitmapSource { PixelWidth: 320, PixelHeight: 180 },
            $"Adobe 渲染结果显示在原生预览区 · {InspectorAfterEffects.FrameMessage}");
    }

    private async Task RunAfterEffectsCompositionSmokeAsync()
    {
        var sample = Option("--smoke-samples") ?? throw new ArgumentException("缺少 After Effects 合成样本");
        await ConnectPathAsync(sample);
        var asset = collection!.LoadedRows.Single(row => row.Name == "实测播放.aep");
        await SelectPositionsAsync([asset.Index], asset.Index, false);
        InspectorAfterEffects.ShowTimeline();
        await UntilAsync(() => InspectorAfterEffects.TimelineLayers is { Count: >= 2 }, "右侧打开实际合成与图层");
        var watch = Stopwatch.StartNew();
        await InspectorAfterEffects.PlayCompositionAsync();
        await UntilAsync(() => player?.PlaybackSession.Position.TotalMilliseconds > 180 &&
            PlayerElement?.Visibility == Visibility.Visible, "右侧原生播放器实际播放新生成的合成");
        smokeTimings["点击播放到画面实际推进"] = watch.Elapsed.TotalMilliseconds;
        Check(Math.Abs(player!.PlaybackSession.NaturalDuration.TotalSeconds - 5) < 0.10 &&
            inspectorSource?.Path.EndsWith(".mp4", StringComparison.OrdinalIgnoreCase) == true,
            "原生播放器载入完整五秒的合成缓存");
        player.Pause();
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.EffectTimeline.Visibility == Visibility.Visible, "快速预览显示合成入口");
        quick.EffectTimeline.ShowTimeline();
        await UntilAsync(() => quick.EffectTimeline.TimelineLayers is { Count: >= 2 }, "快速预览读取合成时间线");
        watch.Restart();
        await quick.EffectTimeline.PlayCompositionAsync();
        await UntilAsync(() => quick.PlaybackPosition.TotalMilliseconds > 180, "快速预览播放已生成的合成缓存");
        smokeTimings["快速预览命中缓存到播放推进"] = watch.Elapsed.TotalMilliseconds;
        Check(Math.Abs(quick.ActivePlayer!.PlaybackSession.NaturalDuration.TotalSeconds - 5) < 0.10,
            "快速预览使用完整合成时长");
        quick.Close();
    }

    private async Task RunPremiereTimelineSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 Premiere Pro 样本目录"));
        var assets = collection!.LoadedRows.ToDictionary(row => row.Name);
        foreach (var name in new[] { "转场.prproj", "停用片段.prproj", "变速.prproj" })
        {
            var row = assets[name];
            await SelectPositionsAsync([row.Index], row.Index, false);
            await UntilAsync(() => selected?.Id == row.Id && InspectorPremiere.Visibility == Visibility.Visible,
                $"{name} 显示序列入口");
            var clock = Stopwatch.StartNew();
            InspectorPremiere.ShowTimeline();
            await UntilAsync(() => InspectorPremiere.Sequences?.Count == 2 && InspectorPremiere.TimelineClips?.Count >= 2,
                $"{name} 显示序列和轨道");
            smokeTimings[$"{name} 首次打开序列"] = clock.Elapsed.TotalMilliseconds;
            var timeline = InspectorPremiere.TimelineClips!;
            Check(InspectorPremiere.TimelineSummary.Contains("64 × 36", StringComparison.Ordinal) &&
                timeline.Any(clip => clip.Path.EndsWith("tone_440_1s.wav", StringComparison.Ordinal)) &&
                timeline.Any(clip => clip.Path.EndsWith("red_64x36.bmp", StringComparison.Ordinal)),
                $"{name} 显示尺寸、音轨和视频源路径");
            if (name == "转场.prproj")
            {
                var transition = timeline.Single(clip => clip.Timing.Contains("转场", StringComparison.Ordinal));
                Check(transition.Title.Contains("Additive Dissolve", StringComparison.Ordinal) && transition.Length.Value > 0,
                    "转场显示名称和位置");
                InspectorPremiere.SelectTrack(3);
                Check(InspectorPremiere.VisibleClips is { Count: 2 } visible &&
                    visible.All(clip => clip.Title.StartsWith("V1", StringComparison.Ordinal)),
                    "可单独浏览 V1 轨道");
                InspectorPremiere.SelectTrack(0);
                if (Option("--smoke-timeline-png") is { } imagePath)
                {
                    PreviewDetails.ChangeView(null, 0, null, true);
                    await UntilAsync(() => InspectorPremiere.ActualHeight > 220, "序列时间线已展开并完成布局");
                    await Task.Delay(450);
                    await CaptureTimelineAsync(InspectorPremiere, imagePath);
                }
            }
            if (name == "停用片段.prproj")
                Check(timeline.Any(clip => clip.Timing.Contains("已停用", StringComparison.Ordinal)), "停用片段有状态标记");
            var nestedSequence = InspectorPremiere.Sequences!.Single(item => item.Name == "Seq B");
            await InspectorPremiere.SelectSequenceAsync(nestedSequence.Id);
            var nestedClip = InspectorPremiere.TimelineClips!.First(clip => clip.Nested != null);
            if (name == "变速.prproj")
                Check(nestedClip.Timing.Contains("50", StringComparison.Ordinal), "显示片段变速比例");
            await InspectorPremiere.FollowClipAsync(nestedClip);
            Check(InspectorPremiere.TimelineClips?.Any(clip => clip.Path.EndsWith("red_64x36.bmp", StringComparison.Ordinal)) == true,
                "可进入嵌套序列");
            await InspectorPremiere.BackAsync();
            Check(InspectorPremiere.TimelineClips?.Any(clip => clip.Nested != null) == true, "可返回上一个序列");
        }
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.EditingTimeline.Visibility == Visibility.Visible, "快速预览显示序列入口");
        quick.EditingTimeline.ShowTimeline();
        await UntilAsync(() => quick.EditingTimeline.TimelineClips?.Count == 2, "快速预览显示已缓存的 Premiere 时间线");
        quick.Close();
    }

    private async Task RunPremiereFrameSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 Premiere Pro 渲染样本目录"));
        var asset = collection!.LoadedRows.Single(row => row.Kind == "project");
        await SelectPositionsAsync([asset.Index], asset.Index, false);
        await UntilAsync(() => selected?.Id == asset.Id && InspectorPremiere.Visibility == Visibility.Visible,
            "选择模拟 NAS 上的 Premiere 工程");
        InspectorPremiere.ShowTimeline();
        await UntilAsync(() => InspectorPremiere.TimelineClips?.Count == 3, "显示 Premiere 序列和轨道");
        foreach (int frame in new[] { 149, 150 })
        {
            var clock = Stopwatch.StartNew();
            InspectorPremiere.SelectFrame(frame);
            await InspectorPremiere.RenderFrameAsync();
            smokeTimings[$"Premiere 第 {frame} 帧生成并显示"] = clock.Elapsed.TotalMilliseconds;
            Check(InspectorPremiere.HasFrame && PreviewImage.Source is BitmapSource { PixelWidth: > 0, PixelHeight: > 0 } &&
                InspectorPremiere.FrameMessage.Contains("已生成序列预览", StringComparison.Ordinal),
                $"原生预览显示第 {frame} 帧 · {InspectorPremiere.FrameMessage}");
        }
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.EditingTimeline.Visibility == Visibility.Visible, "快速预览显示 Premiere 帧入口");
        quick.EditingTimeline.ShowTimeline();
        await UntilAsync(() => quick.EditingTimeline.TimelineClips?.Count == 3, "快速预览读取序列");
        quick.EditingTimeline.SelectFrame(149);
        var cached = Stopwatch.StartNew();
        await quick.EditingTimeline.RenderFrameAsync();
        smokeTimings["快速预览显示已缓存帧"] = cached.Elapsed.TotalMilliseconds;
        Check(quick.EditingTimeline.HasFrame && quick.EditingTimeline.FrameMessage.Contains("本机缓存", StringComparison.Ordinal),
            "快速预览复用已生成的画面");
        quick.Close();
    }

    private async Task RunPremiereSequenceSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 Premiere 序列样本目录"));
        var asset = collection!.LoadedRows.Single(row => row.Kind == "project");
        await SelectPositionsAsync([asset.Index], asset.Index, false);
        await UntilAsync(() => selected?.Id == asset.Id && InspectorPremiere.Visibility == Visibility.Visible,
            "选择模拟 NAS 上的 Premiere 工程");
        InspectorPremiere.ShowTimeline();
        await UntilAsync(() => InspectorPremiere.TimelineClips?.Count == 3, "显示 Premiere 序列和轨道");
        var clock = Stopwatch.StartNew();
        var opening = InspectorPremiere.PlaySequenceAsync();
        await UntilAsync(() => InspectorPremiere.FrameMessage.Contains("正在生成播放预览", StringComparison.Ordinal),
            "通过 Premiere Pro 生成播放预览");
        await InspectorPremiere.SelectSequenceAsync(1);
        await opening;
        await InspectorPremiere.SelectSequenceAsync(0);
        await InspectorPremiere.PlaySequenceAsync();
        Check(InspectorPremiere.FrameMessage.Contains("序列预览", StringComparison.Ordinal) ||
              InspectorPremiere.FrameMessage.Contains("本机缓存", StringComparison.Ordinal),
            $"切换序列后复用了后台任务 · {InspectorPremiere.FrameMessage}");
        await UntilAsync(() => inspectorPlayback is { Position.TotalMilliseconds: > 150, Duration.TotalSeconds: > 5.8 },
            "播放器打开序列并开始播放");
        smokeTimings["生成序列到开始播放"] = clock.Elapsed.TotalMilliseconds;
        await inspectorPlayback!.SeekAsync(TimeSpan.FromSeconds(5));
        Check(inspectorPlayback.Position.TotalSeconds > 4.5, "原生播放器可以在生成的序列里定位");
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.EditingTimeline.Visibility == Visibility.Visible, "快速预览显示序列播放入口");
        quick.EditingTimeline.ShowTimeline();
        await UntilAsync(() => quick.EditingTimeline.TimelineClips?.Count == 3, "快速预览读取时间线");
        clock.Restart();
        await quick.EditingTimeline.PlaySequenceAsync();
        await UntilAsync(() => quick.PlaybackPosition.TotalMilliseconds > 150, "快速预览播放已有的序列缓存");
        smokeTimings["从缓存开始序列播放"] = clock.Elapsed.TotalMilliseconds;
        Check(quick.EditingTimeline.FrameMessage.Contains("本机缓存", StringComparison.Ordinal), "复用了本机 MP4");
        quick.Close();
    }

    private async Task RunFinalCutTimelineSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 Final Cut Pro 工程样本"));
        var assets = collection!.LoadedRows.ToDictionary(row => row.Name);
        foreach (var name in new[] { "复合片段.fcpxml", "多机位.fcpxml", "时码标记.fcpxml", "次故事线.fcpxml" })
        {
            var asset = assets[name];
            await SelectPositionsAsync([asset.Index], asset.Index, false);
            await UntilAsync(() => selected?.Id == asset.Id && InspectorPremiere.Visibility == Visibility.Visible,
                $"{name} 显示 Final Cut 时间线入口");
            var clock = Stopwatch.StartNew();
            InspectorPremiere.ShowTimeline();
            await UntilAsync(() => InspectorPremiere.TimelineClips is { Count: > 0 }, $"{name} 打开故事线");
            smokeTimings[$"{name} 首次打开故事线"] = clock.Elapsed.TotalMilliseconds;
            var clips = InspectorPremiere.TimelineClips!;
            Check(!InspectorPremiere.CanRender && InspectorPremiere.TimelineSummary.Contains("1920 × 1080", StringComparison.Ordinal),
                $"{name} 以 Final Cut 故事线显示项目设置");
            if (name is "复合片段.fcpxml" or "多机位.fcpxml")
            {
                var category = name == "复合片段.fcpxml" ? "复合片段" : "机位";
                var nested = clips.First(clip => clip.Nested != null);
                var entry = InspectorPremiere.Sequences!.Single(sequence => sequence.Id == nested.Nested);
                Check(entry.Category == category, $"{name} 可区分引用的{category}");
                await InspectorPremiere.FollowClipAsync(nested);
                Check(InspectorPremiere.TimelineClips?.Any(clip => clip.Nested == null) == true,
                    $"{name} 可进入{category}查看片段");
                await InspectorPremiere.BackAsync();
                Check(InspectorPremiere.TimelineClips?.Any(clip => clip.Nested != null) == true,
                    $"{name} 可返回上一级故事线");
            }
            if (name == "时码标记.fcpxml")
                Check(InspectorPremiere.MarkerCount == 4 && clips.Single().Timing.StartsWith("0–", StringComparison.Ordinal),
                    "保留起始时码并读取待办和章节在内的四个标记");
            if (name == "次故事线.fcpxml")
                Check(clips.Any(clip => clip.Title.StartsWith("连接 +1", StringComparison.Ordinal) && clip.Path.EndsWith(".mov", StringComparison.Ordinal)) &&
                      clips.Any(clip => clip.Title.StartsWith("连接 -1", StringComparison.Ordinal) && clip.Timing.Contains("角色", StringComparison.Ordinal)),
                    "连接故事线显示源文件与音频角色");
        }
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.EditingTimeline.Visibility == Visibility.Visible, "快速预览显示 Final Cut 故事线入口");
        quick.EditingTimeline.ShowTimeline();
        await UntilAsync(() => quick.EditingTimeline.TimelineClips is { Count: > 0 }, "快速预览读取 Final Cut 故事线缓存");
        quick.Close();
    }

    private async Task RunResolveTimelineSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少达芬奇工程样本"));
        var rows = collection!.LoadedRows.ToDictionary(row => row.Name);
        var project = rows["官方合成工程.drp"];
        await SelectPositionsAsync([project.Index], project.Index, false);
        await UntilAsync(() => selected?.Id == project.Id && InspectorPremiere.Visibility == Visibility.Visible &&
            PreviewImage.Source is BitmapSource { PixelWidth: 480, PixelHeight: 270 } &&
            MetadataText.Text.Contains("时间线   3 项", StringComparison.Ordinal), "右侧显示官方网站 DRP 保存的封面和时间线数量");
        var watch = Stopwatch.StartNew();
        InspectorPremiere.ShowTimeline();
        await UntilAsync(() => InspectorPremiere.TimelineClips is { Count: 5 }, "读取第一条时间线的实际视频和音频片段");
        smokeTimings["展开到时间线与轨道"] = watch.Elapsed.TotalMilliseconds;
        Check(InspectorPremiere.TimelineSummary.Contains("3 条轨道", StringComparison.Ordinal) &&
            InspectorPremiere.TimelineSummary.Contains("24 fps", StringComparison.Ordinal) &&
            InspectorPremiere.TimelineSummary.Contains("起始时间码 3600", StringComparison.Ordinal) &&
            !InspectorPremiere.CanRender, "显示三轨道、帧率与真实起始时码");
        InspectorPremiere.SelectTrack(3);
        Check(InspectorPremiere.VisibleClips is { Count: 2 } &&
            InspectorPremiere.VisibleClips.All(clip => clip.Path.EndsWith("Take 2.mov", StringComparison.Ordinal)), "单独查看 A1 音频轨道及引用路径");
        var nested = InspectorPremiere.TimelineClips!.Single(clip => clip.Nested != null);
        await InspectorPremiere.FollowClipAsync(nested);
        Check(InspectorPremiere.TimelineClips is { Count: 2 } &&
            InspectorPremiere.Sequences!.Any(sequence => sequence.Category == "Fusion 片段"), "进入 Fusion 片段查看其内部轨道");
        await InspectorPremiere.BackAsync();
        Check(InspectorPremiere.TimelineClips is { Count: 5 }, "返回原时间线");
        await InspectorPremiere.SelectSequenceAsync(2);
        Check(InspectorPremiere.TimelineClips is { Count: 6 }, "打开含大型合成数据的 3D 时间线");
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.EditingTimeline.Visibility == Visibility.Visible && quick.StillImageSize == (480, 270), "快速预览显示达芬奇封面和时间线入口");
        quick.EditingTimeline.ShowTimeline();
        await UntilAsync(() => quick.EditingTimeline.TimelineClips is { Count: 5 }, "快速预览复用已打开的时间线");
        quick.Close();

        var current = rows["新版音轨.drp"];
        await SelectPositionsAsync([current.Index], current.Index, false);
        await UntilAsync(() => selected?.Id == current.Id && PreviewImage.Source is BitmapSource { PixelWidth: 416, PixelHeight: 234 },
            "新版 DRP 从时间线取出内嵌 JPEG");
        InspectorPremiere.ShowTimeline();
        await UntilAsync(() => InspectorPremiere.TimelineClips is { Count: 2 } &&
            InspectorPremiere.TimelineSummary.Contains("10 秒", StringComparison.Ordinal), "新版工程显示实际的两条音频片段和时长");
    }

    private async Task RunDesignFormatsSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少设计素材目录"));
        var rows = collection!.LoadedRows.ToDictionary(row => row.Name);
        var previews = new[]
        {
            ("合成稿.psd", "位深"), ("大文档.psb", "位深"), ("动画工程.aep", "Main_Comp"),
            ("分层.kra", "内嵌预览"), ("交换.ora", "内嵌预览"), ("界面.sketch", "内嵌预览"), ("片头.mogrt", "内嵌预览"),
        };
        foreach (var (name, details) in previews)
        {
            var row = rows[name];
            await SelectPositionsAsync([row.Index], row.Index, false);
            await UntilAsync(() => selected?.Name == name && PreviewImage.Source is BitmapSource { PixelWidth: > 0 } &&
                MetadataText.Text.Contains(details, StringComparison.Ordinal), $"{name} 界面显示预览和详情");
        }
        foreach (var (name, details) in new[] { ("交换工程.aepx", "XML合成"), ("剪辑.prproj", "演示序列") })
        {
            var row = rows[name];
            await SelectPositionsAsync([row.Index], row.Index, false);
            await UntilAsync(() => selected?.Name == name && MetadataText.Text.Contains(details, StringComparison.Ordinal),
                $"{name} 界面显示项目内容");
            Check(PreviewImage.Source == null && OpenOriginalButton.IsEnabled, "工程详情页保留打开原工程入口");
        }
        if (Option("--smoke-design-extended") is not null)
        {
            foreach (var (name, kind, width) in new[]
            {
                ("Adobe 封面.indd", "project", 255), ("Adobe 界面.xd", "project", 823), ("Figma 设计.fig", "project", 400),
                ("调色帧.dpx", "image", 320), ("环境光.hdr", "image", 4), ("相机图.heic", "image", 1280),
            })
            {
                var row = rows[name];
                Check(row.Kind == kind, $"{name} 正确归类为 {kind}");
                await SelectPositionsAsync([row.Index], row.Index, false);
                await UntilAsync(() => selected?.Id == row.Id && PreviewImage.Source is BitmapSource image &&
                    image.PixelWidth == width && (kind == "image" || MetadataText.Text.Contains("内嵌预览", StringComparison.Ordinal)),
                    $"{name} 显示可读画面");
                Check(OpenOriginalButton.IsEnabled, $"{name} 保留打开原文件入口");
                var cached = await ReadPosterPathAsync(row, offline: true, interactive: true);
                Check(cached != null && File.Exists(cached), $"{name} 封面保存到本机");
            }
        }
    }

    private async Task RunDocumentPagesSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少多页预览样本"));
        var rows = collection!.LoadedRows.ToDictionary(asset => asset.Name);

        async Task SelectDocumentAsync(string name)
        {
            var row = rows[name];
            await SelectPositionsAsync([row.Index], row.Index, false);
            await UntilAsync(() => selected?.Id == row.Id && PreviewImage.Source is BitmapSource { PixelWidth: > 0 }, $"{name} 显示首页");
        }

        await SelectDocumentAsync("手册.pdf");
        await UntilAsync(() => InspectorDocumentPages.Visibility == Visibility.Visible && MetadataText.Text.Contains("首页尺寸", StringComparison.Ordinal),
            "右侧显示 PDF 页码和首页尺寸");
        var first = (BitmapSource)PreviewImage.Source;
        Check(first.PixelWidth > first.PixelHeight, "PDF 首页为横向");
        var timer = Stopwatch.StartNew();
        await InspectorDocumentPages.OpenAsync(1);
        smokeTimings["PDF 冷缓存翻到第二页"] = timer.Elapsed.TotalMilliseconds;
        Check(InspectorDocumentPages.PageIndex == 1 && PreviewImage.Source is BitmapSource portrait && portrait.PixelHeight > portrait.PixelWidth,
            "右侧翻页实际显示纵向第二页");
        await InspectorDocumentPages.OpenAsync(0);
        timer.Restart();
        await InspectorDocumentPages.OpenAsync(1);
        smokeTimings["PDF 缓存翻到第二页"] = timer.Elapsed.TotalMilliseconds;
        Check(InspectorDocumentPages.PageIndex == 1, "右侧可反复翻到同一页");
        var cached = await ReadPosterPathAsync(rows["手册.pdf"], offline: true, interactive: true, documentPage: 1);
        Check(cached != null && File.Exists(cached), "离线请求命中独立的 PDF 第二页缓存");

        await SelectDocumentAsync("多画板.ai");
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.StillImageReady && quick.DocumentPages.Visibility == Visibility.Visible, "快速预览显示 AI 画板导航");
        timer.Restart();
        await quick.DocumentPages.OpenAsync(1);
        smokeTimings["AI 快速预览翻到第二画板"] = timer.Elapsed.TotalMilliseconds;
        Check(quick.DocumentPages.PageIndex == 1 && quick.StillImageSize.Height > quick.StillImageSize.Width,
            "快速预览实际显示纵向第二画板");
        await quick.DocumentPages.OpenAsync(100);
        Check(quick.DocumentPages.PageIndex == 1, "无效页码保留当前画板");
        quick.Close();
        await SelectDocumentAsync("单页.pdf");
        await UntilAsync(() => MetadataText.Text.Contains("页数", StringComparison.Ordinal), "单页文档详情已加载");
        Check(InspectorDocumentPages.Visibility == Visibility.Collapsed, "单页文档收起翻页控件");
    }

    private async Task RunCadLayoutsSmokeAsync(string extension)
    {
        var timer = Stopwatch.StartNew();
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 CAD 图纸目录"));
        var row = collection!.LoadedRows.Single(asset => asset.Name == $"装配图.{extension}");
        Check(row.Kind == "project", "图纸已归入工程素材");
        await SelectPositionsAsync([row.Index], row.Index, false);
        await UntilAsync(() => selected?.Id == row.Id && InspectorDocumentPages.CanNavigatePages &&
            PreviewImage.Source is BitmapSource drawing && drawing.PixelWidth > drawing.PixelHeight,
            "右侧显示横向模型空间和命名布局导航");
        smokeTimings["连接共享到显示模型空间"] = timer.Elapsed.TotalMilliseconds;

        timer.Restart();
        await InspectorDocumentPages.OpenAsync(1);
        smokeTimings["首次切换到纸张布局"] = timer.Elapsed.TotalMilliseconds;
        Check(InspectorDocumentPages.PageIndex == 1 &&
              PreviewImage.Source is BitmapSource sheet && sheet.PixelHeight > sheet.PixelWidth,
            "右侧按布局切换纵向图纸");

        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.StillImageReady && quick.DocumentPages.CanNavigatePages, "快速预览支持图纸布局导航");
        timer.Restart();
        await quick.DocumentPages.OpenAsync(1);
        smokeTimings["快速预览读取已缓存布局"] = timer.Elapsed.TotalMilliseconds;
        Check(quick.DocumentPages.PageIndex == 1 && quick.StillImageSize.Height > quick.StillImageSize.Width,
            "快速预览显示同一纵向图纸");
        quick.Close();
    }

    private async Task RunCorelDrawSmokeAsync()
    {
        var source = Option("--smoke-samples") ?? throw new ArgumentException("缺少 CorelDRAW 样本目录");
        var clock = Stopwatch.StartNew();
        await ConnectPathAsync(source);
        await WaitForGridViewportAsync("CorelDRAW 网格缩略图完整显示", 12000);
        var rows = collection!.LoadedRows.ToDictionary(asset => asset.Name);
        smokeTimings["连接素材库到网格缩略图完整显示"] = clock.Elapsed.TotalMilliseconds;
        Check(rows["旧版.cdr"].Poster!.PixelWidth == 96 && rows["试样.cdr"].Poster!.PixelWidth == 256,
            "读取 CorelDRAW 保存的 RIFF 位图和 ZIP 位图");

        var drawing = rows["样册.cdt"];
        clock.Restart();
        await SelectPositionsAsync([drawing.Index], drawing.Index, false);
        await UntilAsync(() => selected?.Id == drawing.Id && InspectorDocumentPages.CanNavigatePages &&
            PreviewImage.Source is BitmapSource { PixelWidth: 300, PixelHeight: 180 }, "详情显示模板首页");
        smokeTimings["从网格打开模板首页"] = clock.Elapsed.TotalMilliseconds;

        clock.Restart();
        await InspectorDocumentPages.OpenAsync(2);
        Check(InspectorDocumentPages.PageIndex == 2 &&
            PreviewImage.Source is BitmapSource { PixelWidth: 240, PixelHeight: 230 }, "详情按页码顺序跳到后页");
        smokeTimings["冷缓存翻页"] = clock.Elapsed.TotalMilliseconds;

        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.StillImageReady && quick.DocumentPages.CanNavigatePages,
            "快速预览显示模板翻页控件");
        await quick.DocumentPages.OpenAsync(1);
        Check(quick.DocumentPages.PageIndex == 1 && quick.StillImageSize.Width == 200, "快速预览展示另一页");
        quick.Close();

        var disconnected = source + "-offline";
        Directory.Move(source, disconnected);
        try
        {
            await UntilAsync(() =>
            {
                _ = CheckActiveRootAsync();
                return CurrentRoot?["available"]?.GetValue<bool>() == false && !loading;
            }, "识别 CorelDRAW 素材库已离线", 22000);
            await SelectPositionsAsync([drawing.Index], drawing.Index, false);
            await UntilAsync(() => PreviewImage.Source is BitmapSource { PixelWidth: 300 } &&
                InspectorDocumentPages.CanNavigatePages, "离线显示已查看的首页");
            clock.Restart();
            await InspectorDocumentPages.OpenAsync(2);
            Check(InspectorDocumentPages.PageIndex == 2 && PreviewImage.Source is BitmapSource { PixelWidth: 240 },
                "离线显示已查看的后页");
            smokeTimings["离线缓存翻页"] = clock.Elapsed.TotalMilliseconds;
        }
        finally
        {
            Directory.Move(disconnected, source);
        }
    }

    private async Task RunInDesignPagesSmokeAsync()
    {
        var clock = Stopwatch.StartNew();
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 InDesign 样本目录"));
        var rows = collection!.LoadedRows.ToDictionary(asset => asset.Name);
        var all = rows["全部页面.indd"];
        await SelectPositionsAsync([all.Index], all.Index, false);
        await UntilAsync(() => selected?.Id == all.Id && InspectorDocumentPages.Visibility == Visibility.Visible &&
            PreviewImage.Source is BitmapSource { PixelWidth: 1024, PixelHeight: 683 }, "全部页面的 INDD 显示首页和翻页控件");
        smokeTimings["连接模拟 NAS 到首页"] = clock.Elapsed.TotalMilliseconds;

        for (var page = 1; page < 4; page++)
        {
            clock.Restart();
            await InspectorDocumentPages.OpenAsync(page);
            smokeTimings[$"详情首次切换到第 {page + 1} 页"] = clock.Elapsed.TotalMilliseconds;
            Check(InspectorDocumentPages.PageIndex == page && PreviewImage.Source is BitmapSource { PixelWidth: 1024 },
                $"右侧显示第 {page + 1} 页");
        }
        clock.Restart();
        await InspectorDocumentPages.OpenAsync(1);
        smokeTimings["详情返回已缓存的第 2 页"] = clock.Elapsed.TotalMilliseconds;
        Check(InspectorDocumentPages.PageIndex == 1, "可返回已查看的页面");
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.StillImageReady && quick.DocumentPages.Visibility == Visibility.Visible,
            "快速预览显示 INDD 翻页控件");
        await quick.DocumentPages.OpenAsync(3);
        Check(quick.DocumentPages.PageIndex == 3, "快速预览可跳到第 4 页");
        quick.Close();

        var first = rows["只存首页.indd"];
        await SelectPositionsAsync([first.Index], first.Index, false);
        await UntilAsync(() => selected?.Id == first.Id && MetadataText.Text.Contains("内嵌预览", StringComparison.Ordinal) &&
            PreviewImage.Source is BitmapSource { PixelWidth: 1024 }, "只保存首页的 INDD 显示首页");
        Check(!InspectorDocumentPages.CanNavigatePages, "只有一张预览时收起翻页控件");
        var none = rows["关闭预览.indd"];
        await SelectPositionsAsync([none.Index], none.Index, false);
        await UntilAsync(() => selected?.Id == none.Id && MetadataText.Text.Contains("文件未保存页面预览", StringComparison.Ordinal),
            "无预览的文档解释预览不可用的原因");
        Check(!InspectorDocumentPages.CanNavigatePages, "无预览时不显示空的翻页控件");
    }

    private async Task RunInDesignRenderedSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 InDesign 渲染样本目录"));
        var rows = collection!.LoadedRows.ToDictionary(row => row.Name);
        var native = rows["无内嵌预览.indd"];
        await SelectPositionsAsync([native.Index], native.Index, false);
        await UntilAsync(() => selected?.Id == native.Id && InspectorDocumentPages.CanPrepareDocument,
            "没有内嵌预览的 INDD 提供生成入口");
        var clock = Stopwatch.StartNew();
        await InspectorDocumentPages.PreparePreviewAsync();
        smokeTimings["INDD 生成四页并显示首页"] = clock.Elapsed.TotalMilliseconds;
        Check(InspectorDocumentPages.CanNavigatePages && PreviewImage.Source is BitmapSource { PixelWidth: 1080, PixelHeight: 720 },
            "INDD 渲染后在右侧显示实际页面");
        clock.Restart();
        await InspectorDocumentPages.OpenAsync(1);
        smokeTimings["INDD 首次翻到已生成的第 2 页"] = clock.Elapsed.TotalMilliseconds;
        Check(InspectorDocumentPages.PageIndex == 1, "右侧可翻到已生成的第二页");

        var interchange = rows["交换稿.idml"];
        await SelectPositionsAsync([interchange.Index], interchange.Index, false);
        await UntilAsync(() => selected?.Id == interchange.Id && InspectorDocumentPages.CanPrepareDocument,
            "IDML 提供生成页面入口");
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.DocumentPages.CanPrepareDocument, "IDML 的快速预览可生成页面");
        clock.Restart();
        await quick.DocumentPages.PreparePreviewAsync();
        smokeTimings["IDML 生成四页并显示首页"] = clock.Elapsed.TotalMilliseconds;
        Check(quick.DocumentPages.CanNavigatePages && quick.StillImageSize == (1080, 720), "IDML 快速预览显示生成的首页");
        await quick.DocumentPages.OpenAsync(3);
        Check(quick.DocumentPages.PageIndex == 3, "IDML 快速预览可跳到第 4 页");
        quick.Close();

        var cover = rows["只存首页.indd"];
        await SelectPositionsAsync([cover.Index], cover.Index, false);
        await UntilAsync(() => selected?.Id == cover.Id && InspectorDocumentPages.CanPrepareDocument &&
            PreviewImage.Source is BitmapSource { PixelWidth: 1024 }, "只保存首页的 INDD 先显示内嵌封面");
        clock.Restart();
        await InspectorDocumentPages.PreparePreviewAsync();
        smokeTimings["只存首页的 INDD 生成完整页面"] = clock.Elapsed.TotalMilliseconds;
        Check(InspectorDocumentPages.CanNavigatePages && PreviewImage.Source is BitmapSource { PixelWidth: 1080 },
            "只存首页的原稿可升级到完整页面");
        await InspectorDocumentPages.OpenAsync(3);
        Check(InspectorDocumentPages.PageIndex == 3, "可翻到之前未内嵌的第 4 页");
    }

    private async Task RunIllustratorNativeSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 Illustrator 样本目录"));
        var rows = collection!.LoadedRows.ToDictionary(asset => asset.Name);
        foreach (var name in new[] { "关闭兼容.ai", "关闭兼容_无压缩.ai" })
        {
            var row = rows[name];
            var clock = Stopwatch.StartNew();
            await SelectPositionsAsync([row.Index], row.Index, false);
            await UntilAsync(() => selected?.Id == row.Id && PreviewImage.Source is BitmapSource { PixelWidth: 256, PixelHeight: 64 } &&
                MetadataText.Text.Contains("内嵌预览", StringComparison.Ordinal), $"{name} 显示作品缩略图");
            smokeTimings[$"{name} 选中到作品缩略图"] = clock.Elapsed.TotalMilliseconds;
            Check(!InspectorDocumentPages.CanNavigatePages, $"{name} 初始仅显示作品缩略图");
        }
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.StillImageReady && quick.StillImageSize is { Width: > 0, Height: > 0 },
            "快速预览显示 Illustrator 作品缩略图");
        Check(!quick.DocumentPages.CanNavigatePages, "快速预览在作品缩略图模式收起画板导航");
        quick.Close();
        var compatible = rows["PDF 兼容.ai"];
        await SelectPositionsAsync([compatible.Index], compatible.Index, false);
        await UntilAsync(() => selected?.Id == compatible.Id && InspectorDocumentPages.Visibility == Visibility.Visible &&
            PreviewImage.Source is BitmapSource { PixelWidth: > 256 }, "兼容工程显示完整首画板和画板导航");
        await InspectorDocumentPages.OpenAsync(1);
        Check(InspectorDocumentPages.PageIndex == 1 && PreviewImage.Source is BitmapSource box && box.PixelHeight > box.PixelWidth,
            "可以打开纵向第二画板");
        await InspectorDocumentPages.OpenAsync(2);
        Check(InspectorDocumentPages.PageIndex == 2, "可以打开第三画板");
    }

    private async Task RunIllustratorArtboardsSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少 Illustrator 画板样本目录"));
        var rows = collection!.LoadedRows.ToDictionary(row => row.Name);
        var native = rows["关闭兼容.ai"];
        await SelectPositionsAsync([native.Index], native.Index, false);
        await UntilAsync(() => selected?.Id == native.Id && InspectorDocumentPages.CanPrepareDocument,
            "右侧提供生成画板入口");
        var clock = Stopwatch.StartNew();
        await InspectorDocumentPages.PreparePreviewAsync();
        smokeTimings["右侧生成三个画板并显示首页"] = clock.Elapsed.TotalMilliseconds;
        Check(InspectorDocumentPages.CanNavigatePages && PreviewImage.Source is BitmapSource { PixelWidth: 960, PixelHeight: 540 },
            "真实 Illustrator 画板显示在右侧");
        clock.Restart();
        await InspectorDocumentPages.OpenAsync(1);
        smokeTimings["首次显示已生成的第二画板"] = clock.Elapsed.TotalMilliseconds;
        Check(InspectorDocumentPages.PageIndex == 1 && PreviewImage.Source is BitmapSource { PixelWidth: 540, PixelHeight: 750 },
            "关闭 PDF 兼容选项的工程也能打开纵向第二画板");

        var missing = rows["无内嵌缩略图.ai"];
        await SelectPositionsAsync([missing.Index], missing.Index, false);
        await UntilAsync(() => selected?.Id == missing.Id && InspectorDocumentPages.CanPrepareDocument,
            "没有内嵌缩略图时仍提供生成入口");
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.DocumentPages.CanPrepareDocument, "快速预览提供生成画板入口");
        clock.Restart();
        await quick.DocumentPages.PreparePreviewAsync();
        smokeTimings["快速预览生成画板并显示首页"] = clock.Elapsed.TotalMilliseconds;
        Check(quick.DocumentPages.CanNavigatePages && quick.StillImageSize == (960, 540), "快速预览显示已生成画板");
        await quick.DocumentPages.OpenAsync(2);
        Check(quick.DocumentPages.PageIndex == 2 && quick.StillImageSize == (1080, 600), "快速预览可跳到第三画板");
        quick.Close();
    }

    private async Task RunImageAnimationSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少动图样本目录"));
        var assets = collection!.LoadedRows.ToDictionary(row => row.Name);
        var filenames = new List<string> { "素材.gif", "素材.webp", "素材.apng", "素材.avif" };
        if (Option("--smoke-jxl") != null) filenames.Add("素材.jxl");
        foreach (var filename in filenames)
        {
            var row = assets[filename];
            await SelectPositionsAsync([row.Index], row.Index, false);
            await UntilAsync(() => selected?.Id == row.Id && InspectorAnimationButton.Visibility == Visibility.Visible &&
                PreviewImage.Source is BitmapImage { IsAnimatedBitmap: false, PixelWidth: > 0 }, $"{filename} 默认只显示封面");
            var timer = Stopwatch.StartNew();
            await InspectorAnimationButton.ToggleAsync();
            await UntilAsync(() => InspectorAnimationButton.Playing && PreviewImage.Source is BitmapImage bitmap &&
                (filename.EndsWith(".gif", StringComparison.Ordinal) ? bitmap.IsAnimatedBitmap : InspectorAnimationButton.PresentedFrameIndex >= 0),
                $"{filename} 在 WinUI 原生控件播放");
            smokeTimings[$"{filename} 首次点击到播放"] = timer.Elapsed.TotalMilliseconds;
            if (!filename.EndsWith(".gif", StringComparison.Ordinal))
                await UntilAsync(() => InspectorAnimationButton.PresentedFrameIndex == 1, $"{filename} 展示第二张全彩帧");
            await InspectorAnimationButton.ToggleAsync();
            Check(!InspectorAnimationButton.Playing, $"{filename} 可以停止播放");
            var cached = await service!.CallAsync("image-animation", new { id = row.Id, path = row.Path, root = row.Root, cached_only = true });
            Check(cached["path"]?.ToString() is { } path && File.Exists(path), $"{filename} 播放缓存保存在本机");
        }

        var webp = assets["素材.webp"];
        await SelectPositionsAsync([webp.Index], webp.Index, false);
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.AnimationButton.Visibility == Visibility.Visible, "快速预览显示动图播放入口");
        await quick.AnimationButton.ToggleAsync();
        await UntilAsync(() => quick.AnimationButton.Playing && quick.AnimationButton.PresentedFrameIndex == 1,
            "快速预览播放已缓存的 WebP 全彩帧");
        quick.Close();
        var still = assets["静态.png"];
        await SelectPositionsAsync([still.Index], still.Index, false);
        await UntilAsync(() => selected?.Id == still.Id && PreviewImage.Source is BitmapImage { PixelWidth: > 0 } &&
            MetadataText.Text.Contains("尺寸", StringComparison.Ordinal), "切换到静态图片并加载详情");
        Check(InspectorAnimationButton.Visibility == Visibility.Collapsed, "静态图片收起动图操作");
    }

    private async Task RunProfessionalStillsSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples") ?? throw new ArgumentException("缺少专业图片样本目录"));
        await service!.CallAsync("grid-cache-start");
        var elapsed = Stopwatch.StartNew();
        JsonNode? cache = null;
        while (elapsed.Elapsed < TimeSpan.FromSeconds(20))
        {
            cache = (await service.CallAsync("catalog"))["thumbnail_cache"];
            if (cache?["phase"]?.ToString() == "complete") break;
            await Task.Delay(100);
        }
        Check(cache?["ready"]?.GetValue<int>() == 7 && cache?["total"]?.GetValue<int>() == 7, "七张专业图片完成整库缩略图预热");
        smokeTimings["专业图片本机缩略图预热"] = elapsed.Elapsed.TotalMilliseconds;

        var rows = collection!.LoadedRows.ToDictionary(asset => asset.Name);
        foreach (var (name, codec, width, height, depth) in new[]
        {
            ("Rec709.exr", "exr", 610, 406, 16), ("Beachball.exr", "exr", 877, 876, 16),
            ("Bonita.exr", "exr", 550, 832, 16), ("TrafficLight.jxl", "jpegxl", 50, 80, 8),
            ("Banny.jls", "jpegls", 225, 225, 8), ("RGBA.jxr", "jpegxr", 100, 100, 8),
            ("threading-4k.jxl", "jpegxl", 3840, 2160, 8),
        })
        {
            var asset = rows[name];
            Check(asset.Kind == "image", $"{name} 归入图片素材");
            var cached = await ReadPosterPathAsync(asset, offline: true, interactive: false);
            Check(cached != null && File.Exists(cached), $"{name} 未打开也能从本机读到预热缓存");
            await SelectPositionsAsync([asset.Index], asset.Index, false);
            var scale = Math.Min(1, 1600.0 / Math.Max(width, height));
            await UntilAsync(() => selected?.Id == asset.Id && PreviewImage.Source is BitmapSource image &&
                image.PixelWidth == (int)Math.Round(width * scale) && image.PixelHeight == (int)Math.Round(height * scale) &&
                MetadataText.Text.Contains($"尺寸   {width} × {height}", StringComparison.Ordinal) &&
                MetadataText.Text.Contains($"编码   {codec}", StringComparison.Ordinal) &&
                MetadataText.Text.Contains($"位深   {depth}", StringComparison.Ordinal), $"{name} 打开时显示图片和原始位深");
            Check(OpenOriginalButton.IsEnabled && PlayerElement?.Visibility != Visibility.Visible, $"{name} 使用图片预览并可打开源文件");
        }
    }

    private async Task RunBlenderPreviewSmokeAsync()
    {
        var source = Option("--smoke-samples") ?? throw new ArgumentException("缺少 Blender 样本目录");
        await ConnectPathAsync(source);
        await NavigateAsync(new("folder", route.Source, "三维工程", Sort: "name"));
        await service!.CallAsync("grid-cache-config", new { enabled = true });
        var cases = new[]
        {
            ("Blender 2.82.blend", "2.82", "gzip"), ("Blender 3.2.blend", "3.2", "Zstandard"),
            ("Blender 5.3.blend", "5.3", "Zstandard"), ("Blender 5.3 未压缩.blend", "5.3", "无"),
        };
        foreach (var (name, version, compression) in cases)
        {
            var row = collection!.LoadedRows.Single(item => item.Name == name);
            await SelectPositionsAsync([row.Index], row.Index, false);
            await UntilAsync(() => selected?.Id == row.Id && PreviewImage.Source is BitmapSource { PixelWidth: > 0 } &&
                MetadataText.Text.Contains("Blender 文件版本   " + version, StringComparison.Ordinal) &&
                MetadataText.Text.Contains("工程压缩   " + compression, StringComparison.Ordinal), $"{name} 显示封面和文件详情");
            Check(OpenOriginalButton.IsEnabled && ProjectPreviewButton.Visibility == Visibility.Collapsed, $"{name} 可打开原工程");
            var cached = await ReadPosterPathAsync(row, offline: true, interactive: true);
            Check(cached != null && File.Exists(cached) && !cached.StartsWith(source, StringComparison.OrdinalIgnoreCase),
                $"{name} 可从本机读取缓存封面");
        }
        var covers = await service.CallAsync("folder-covers", new { folders = new[] { new { source = route.Source, folder = route.Folder } } });
        Check(covers.AsArray().Single()?.ToString() is { } path && File.Exists(path), "只含 Blender 工程的目录也有缓存封面");
    }

    private async Task RunCinema4dPreviewSmokeAsync()
    {
        var source = Option("--smoke-samples") ?? throw new ArgumentException("缺少 Cinema 4D 样本目录");
        await ConnectPathAsync(source);
        await NavigateAsync(new("folder", route.Source, "三维工程", Sort: "name"));
        var cases = new[]
        {
            ("光线投射.c4d", 500, 268), ("软体模拟.c4d", 500, 288),
            ("材质模板.c4d", 499, 259), ("粒子模拟 2025.c4d", 500, 390),
        };
        foreach (var (name, width, height) in cases)
        {
            var row = collection!.LoadedRows.Single(item => item.Name == name);
            var clock = Stopwatch.StartNew();
            await SelectPositionsAsync([row.Index], row.Index, false);
            await UntilAsync(() => selected?.Id == row.Id && PreviewImage.Source is BitmapSource image &&
                image.PixelWidth == width && image.PixelHeight == height &&
                MetadataText.Text.Contains($"内嵌预览   {width} × {height}", StringComparison.Ordinal), $"{name} 显示内嵌封面和尺寸");
            smokeTimings[$"{name} 选中到封面和尺寸"] = clock.Elapsed.TotalMilliseconds;
            Check(OpenOriginalButton.IsEnabled, $"{name} 可打开源工程");
            var cached = await ReadPosterPathAsync(row, offline: true, interactive: true);
            Check(cached != null && File.Exists(cached), $"{name} 封面保存在本机");
        }
        var covers = await service!.CallAsync("folder-covers", new { folders = new[] { new { source = route.Source, folder = route.Folder } } });
        Check(covers.AsArray().Single()?.ToString() is { } path && File.Exists(path), "只含 C4D 工程的目录也显示封面");
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.StillImageSize == (500, 390), "快速预览显示真实 Cinema 4D 2025 工程的封面");
        quick.Close();

        await NavigateAsync(new("folder", route.Source, "动态", Sort: "name"));
        var video = collection!.LoadedRows.Single(row => row.Name == "动画工程.c4d");
        await SelectPositionsAsync([video.Index], video.Index, false);
        await UntilAsync(() => selected?.Id == video.Id && PreviewImage.Source is BitmapSource { PixelWidth: 320 } &&
            ProjectPreviewButton.Visibility == Visibility.Visible, "无内嵌封面的 C4D 使用相邻 MOV 首帧");
        OnProjectPreviewClick(ProjectPreviewButton, new RoutedEventArgs());
        await UntilAsync(() => player?.PlaybackSession.Position.TotalMilliseconds > 200 &&
            PlayerElement?.Visibility == Visibility.Visible, "C4D 的相邻 MOV 从模拟 NAS 实际播放");
        player!.Pause();
    }

    private async Task RunGltfPreviewSmokeAsync()
    {
        var source = Option("--smoke-samples") ?? throw new ArgumentException("缺少 glTF 样本目录");
        await ConnectPathAsync(source);
        var target = collection!.LoadedRows.Single(row => row.Name == "鸭子.gltf");
        await SelectPositionsAsync([target.Index], target.Index, false);
        await UntilAsync(() => PreviewImage.Source is BitmapSource { PixelWidth: > 0 } &&
            MetadataText.Text.Contains("4,212", StringComparison.Ordinal) && MeshRotateButton.Visibility == Visibility.Visible,
            "同时从共享目录读取 glTF 几何和 PNG 贴图", 20000);
        var cover = await ReadPosterPathAsync(target, offline: true, interactive: true);
        Check(cover != null && await HasDuckTextureAsync(cover), "检查器封面保留外部黄色贴图");
        var clock = System.Diagnostics.Stopwatch.StartNew();
        OnMeshRotateClick(MeshRotateButton, new RoutedEventArgs());
        await UntilAsync(() => meshView == 1 && MeshRotateButton.IsEnabled, "检查器可以转动 glTF 模型", 20000);
        smokeTimings["检查器首次转动 glTF"] = clock.Elapsed.TotalMilliseconds;
        var rotated = await ReadPosterPathAsync(target, offline: true, interactive: true, meshView: 1);
        Check(rotated != null && await HasDuckTextureAsync(rotated) &&
            !File.ReadAllBytes(cover!).SequenceEqual(File.ReadAllBytes(rotated)), "旋转后重新投影并保留贴图");
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.StillImageReady && quick.CanRotateMesh, "快速预览显示模型和旋转入口", 20000);
        await quick.RotateMeshAsync();
        Check(quick.MeshView == 1, "快速预览复用检查器生成的 glTF 旋转视角");
        await quick.RotateMeshAsync();
        Check(quick.MeshView == 2, "快速预览可生成新的 glTF 视角");
        quick.Close();
        if (Option("--smoke-gltf-replacement") is not { } replacement) return;

        const string texture = "DuckCM.png";
        var previousRevision = target.ProjectPreviewRevision;
        var original = Path.Combine(source, texture);
        var modified = File.GetLastWriteTimeUtc(original);
        File.Copy(replacement, original, overwrite: true);
        File.SetLastWriteTimeUtc(original, modified.AddSeconds(2));
        var library = service ?? throw new InvalidOperationException("本机素材服务未启动");
        await library.CallAsync("source-changes", new { source, entries = new[] { new { path = texture } } });
        var page = await library.CallAsync("items", new { recursive = 1, search = target.Name, extensions = "gltf" });
        var updated = page["files"]!.AsArray().Single(item => item?["name"]?.ToString() == target.Name)!;
        var revision = updated["project_preview_revision"]?.ToString();
        Check(revision != previousRevision, "替换贴图更新模型预览版本");
        clock.Restart();
        var image = await library.CallAsync("poster", new { id = target.Id, path = target.Path, root = target.Root,
            project_preview_revision = revision, interactive = true, mesh_view = 1 });
        var newView = image["path"]?.ToString();
        Check(newView != null && newView != rotated && await HasDuckTextureAsync(newView, red: true),
            "外部贴图单独修改后重新绘制新颜色");
        smokeTimings["外部贴图更换后首次绘制"] = clock.Elapsed.TotalMilliseconds;
    }

    private async Task RunMeshPreviewSmokeAsync()
    {
        var source = Option("--smoke-samples") ?? throw new ArgumentException("缺少网格样本目录");
        await ConnectPathAsync(source);
        await NavigateAsync(new("folder", route.Source, "三维网格", Sort: "name"));
        await service!.CallAsync("grid-cache-config", new { enabled = true });
        bool fbx = Option("--smoke-mesh-fbx") != null;
        bool usd = Option("--smoke-mesh-usd") != null;
        bool threeMf = Option("--smoke-mesh-3mf") != null;
        var replacement = Option("--smoke-fbx-replacement");
        string[] names = fbx ? ["文字模型.fbx", "二进制模型.fbx", "父子模型.fbx", "内嵌贴图.fbx"]
            : usd ? ["场景.usda", "零件.usdc", "通用.usd", "足球.usdz"]
            : threeMf ? ["box.3mf", "pyramid_vertexcolor.3mf", "cube_gears_prod_req.3mf", "multiprop-opaque.3mf", "sphere_logo.3mf"]
            : ["异形支架.obj", "异形支架.stl", "异形支架.ply", "Duck.glb"];
        if (fbx && replacement != null)
        {
            names = [.. names, "外链贴图.fbx"];
            sourceWatchTimer.Start();
        }
        if (threeMf) await WaitForGridViewportAsync("3MF 模型网格首屏已显示", 12000);
        foreach (var name in names)
        {
            var row = collection!.LoadedRows.Single(item => item.Name == name);
            var clock = Stopwatch.StartNew();
            await SelectPositionsAsync([row.Index], row.Index, false);
            await UntilAsync(() => selected?.Id == row.Id && PreviewImage.Source is BitmapSource { PixelWidth: > 0 } &&
                MetadataText.Text.Contains("三角面", StringComparison.Ordinal) &&
                MeshRotateButton.Visibility == Visibility.Visible, $"{name} 显示网格封面、网格详情和旋转入口");
            if (threeMf) smokeTimings[$"{name} 从选择到模型与网格详情"] = clock.Elapsed.TotalMilliseconds;
            var cached = await ReadPosterPathAsync(row, offline: true, interactive: true);
            Check(cached != null && File.Exists(cached), $"{name} 封面保存在本机");
        }
        var target = selected!;
        var initial = PreviewImage.Source;
        OnMeshRotateClick(MeshRotateButton, new RoutedEventArgs());
        await UntilAsync(() => meshView == 1 && MeshRotateButton.IsEnabled && !ReferenceEquals(PreviewImage.Source, initial),
            $"从右侧预览实际转动 {target.Name}");
        var first = await ReadPosterPathAsync(target, offline: true, interactive: true, meshView: 1);
        var next = await ReadPosterPathAsync(target, offline: false, interactive: true, meshView: 2);
        Check(first != null && next != null && File.Exists(first) && File.Exists(next) &&
            !File.ReadAllBytes(first).SequenceEqual(File.ReadAllBytes(next)), "模型角度不同且已查看视角可从本机读取");
        if (fbx || usd || threeMf)
        {
            await OpenQuickPreviewAsync();
            var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
            await UntilAsync(() => quick.StillImageReady && quick.CanRotateMesh, "快速预览显示模型和旋转入口");
            await quick.RotateMeshAsync();
            Check(quick.MeshView == 1, "快速预览可复用已生成的旋转视角");
            quick.Close();
        }
        if (Option("--smoke-mesh-color") != null && first != null && next != null)
        {
            var cover = await ReadPosterPathAsync(target, offline: true, interactive: true);
            Check(cover != null && await HasDuckTextureAsync(cover) &&
                await HasDuckTextureAsync(first) && await HasDuckTextureAsync(next),
                "GLB 封面和两个旋转视角保留黄色内嵌贴图");
        }
        var covers = await service.CallAsync("folder-covers", new { folders = new[] { new { source = route.Source, folder = route.Folder } } });
        Check(covers.AsArray().Single()?.ToString() is { } path && File.Exists(path), "仅含网格的目录显示生成的封面");
        if (fbx && replacement != null)
        {
            var before = await service.CallAsync("items", new { search = target.Name, recursive = 1, extensions = "fbx" });
            var revision = before["files"]!.AsArray().Single()?["project_preview_revision"]?.ToString();
            Check(revision?.Contains("fbx-textures:", StringComparison.Ordinal) == true, "首次预览登记 FBX 外链贴图");
            await UntilAsync(() => sourceWatch != null, "启动当前素材库监听");
            var priorImage = PreviewImage.Source;
            var texture = Path.Combine(source, "三维网格", "textures", "checkerboard_diffuse.png");
            var modified = File.GetLastWriteTimeUtc(texture);
            File.Copy(replacement, texture, overwrite: true);
            File.SetLastWriteTimeUtc(texture, modified.AddSeconds(2));
            await UntilAsync(() => selected?.Id == target.Id && selected.ProjectPreviewRevision != revision &&
                selected.ProjectPreviewRevision?.Contains("fbx-textures:", StringComparison.Ordinal) == true &&
                PreviewImage.Source is BitmapSource { PixelWidth: > 0 } && !ReferenceEquals(PreviewImage.Source, priorImage),
                "同事只修改子文件夹内贴图时自动刷新 FBX", 20000);
            var updated = await ReadPosterPathAsync(selected!, offline: true, interactive: true);
            Check(updated != null && await HasDuckTextureAsync(updated, red: true), "自动刷新的 FBX 封面显示新颜色");
            var angle = await ReadPosterPathAsync(selected!, offline: false, interactive: true, meshView: 1);
            Check(angle != null && angle != first && await HasDuckTextureAsync(angle, red: true), "旋转视角也使用更新后的贴图");
        }
    }

    private static async Task<bool> HasDuckTextureAsync(string path, bool red = false)
    {
        using var file = File.OpenRead(path);
        using var stream = file.AsRandomAccessStream();
        var decoder = await Windows.Graphics.Imaging.BitmapDecoder.CreateAsync(stream);
        var result = await decoder.GetPixelDataAsync(Windows.Graphics.Imaging.BitmapPixelFormat.Bgra8,
            Windows.Graphics.Imaging.BitmapAlphaMode.Ignore, new Windows.Graphics.Imaging.BitmapTransform(),
            Windows.Graphics.Imaging.ExifOrientationMode.IgnoreExifOrientation,
            Windows.Graphics.Imaging.ColorManagementMode.DoNotColorManage);
        var pixels = result.DetachPixelData();
        int matching = 0;
        for (int i = 0; i + 3 < pixels.Length; i += 4)
            if (pixels[i + 2] > 140 && pixels[i] < 65 && (red ? pixels[i + 1] < 70 : pixels[i + 1] > 105)) matching++;
        return matching > 500;
    }

    private async Task RunMeshAnimationSmokeAsync(string mode)
    {
        var source = Option("--smoke-samples") ?? throw new ArgumentException("缺少模型动画样本目录");
        await ConnectPathAsync(source);
        var target = mode switch
        {
            "gltf-animation" => "狐狸.glb",
            "usd-animation" => "复古机器人.usdz",
            _ => "骨骼动画.fbx",
        };
        var clips = mode == "usd-animation" ? 1 : 3;
        var row = collection!.LoadedRows.Single(item => item.Name == target);
        await SelectPositionsAsync([row.Index], row.Index, false);
        await UntilAsync(() => InspectorMeshTimeline.ClipCount == clips, "检查器显示模型动画片段", 20000);
        var watch = Stopwatch.StartNew();
        Check(await InspectorMeshTimeline.SeekAsync(0), "时间轴从片头显示骨骼姿态");
        smokeTimings["检查器首次动画姿态"] = watch.Elapsed.TotalMilliseconds;
        var start = PreviewImage.Source;
        Check(await InspectorMeshTimeline.SeekAsync(400) && !ReferenceEquals(start, PreviewImage.Source), "拖到 400 毫秒后显示新的骨骼姿态");
        OnMeshRotateClick(MeshRotateButton, new RoutedEventArgs());
        await UntilAsync(() => meshView == 1 && MeshRotateButton.IsEnabled && InspectorMeshTimeline.Offset == 400,
            "转动观察角度时保留当前动画时刻");
        if (clips > 1)
        {
            InspectorMeshTimeline.SelectClip(2);
            await UntilAsync(() => InspectorMeshTimeline.DisplayedClip == 2 && InspectorMeshTimeline.Offset == 0,
                "切换片段并回到这一片段的起点");
        }
        else
        {
            Check(await InspectorMeshTimeline.SeekAsync(0), "回到场景动画的起点");
        }
        watch.Restart();
        await InspectorMeshTimeline.ToggleAsync();
        Check(InspectorMeshTimeline.Offset == InspectorMeshTimeline.Duration, "播放推进到所选动画片段末尾");
        smokeTimings["播放完整骨骼动画片段"] = watch.Elapsed.TotalMilliseconds;
        await OpenQuickPreviewAsync();
        var quick = quickPreview ?? throw new InvalidOperationException("快速预览未打开");
        await UntilAsync(() => quick.AnimationTimeline.ClipCount == clips, "快速预览显示模型动画片段");
        Check(await quick.AnimationTimeline.SeekAsync(400) && quick.StillImageReady, "快速预览可以在指定时刻显示姿态");
        quick.Close();
    }

    private async Task RunProjectMotionSmokeAsync()
    {
        var source = Option("--smoke-samples") ?? throw new ArgumentException("缺少动态工程测试目录");
        await ConnectPathAsync(source);
        refreshTimer.Start();
        sourceWatchTimer.Start();
        await UntilAsync(() => sourceWatch != null, "监听模拟 NAS 工程目录");

        if (collection!.LoadedRows.FirstOrDefault(item => item.Name == "Firefly 示例.mogrt") is { } firefly)
        {
            await SelectPositionsAsync([firefly.Index], firefly.Index, false);
            await UntilAsync(() => selected?.Id == firefly.Id && PreviewImage.Source is BitmapSource { PixelWidth: > 0 } &&
                MetadataText.Text.Contains("内嵌预览", StringComparison.Ordinal), "真实 Firefly 模板显示内嵌 PNG");
            Check(ProjectPreviewButton.Visibility == Visibility.Collapsed, "纯静态模板显示已保存的封面");
        }

        async Task SelectProjectAsync(string name)
        {
            var row = collection!.LoadedRows.Single(item => item.Name == name);
            await SelectPositionsAsync([row.Index], row.Index, false);
            await UntilAsync(() => selected?.Id == row.Id && PreviewImage.Source is BitmapSource { PixelWidth: > 0 } &&
                ProjectPreviewButton.Visibility == Visibility.Visible, $"{name} 显示封面和播放按钮");
        }

        async Task PlayProjectAsync(string stage)
        {
            OnProjectPreviewClick(ProjectPreviewButton, new RoutedEventArgs());
            await UntilAsync(() => player?.PlaybackSession.Position.TotalMilliseconds > 200 &&
                PlayerElement?.Visibility == Visibility.Visible, stage);
            player!.Pause();
        }

        await SelectProjectAsync("动态模板.mogrt");
        await PlayProjectAsync("MOGRT 内嵌视频在原生播放器实际播放");
        Check(inspectorSource?.Path.EndsWith("design-preview.mp4", StringComparison.Ordinal) == true, "模板只提取内嵌预览视频");
        await SelectProjectAsync("动画工程.aep");
        var initial = selected!;
        Check(PreviewImage.Source is BitmapSource { PixelWidth: 192 }, "工程先读取原有相邻 PNG");
        await PlayProjectAsync("AEP 的相邻 MP4 从模拟 NAS 实际播放");
        var cover = Path.Combine(source, "动画工程.aep.preview.png");
        var replacement = Path.Combine(source, "替换封面.png");
        File.Copy(replacement, cover, overwrite: true);
        await UntilAsync(() => selected?.Id == initial.Id && selected.ProjectPreviewRevision != initial.ProjectPreviewRevision &&
            PreviewImage.Source is BitmapSource { PixelWidth: 240 } && ProjectPreviewButton.Visibility == Visibility.Visible,
            "仅替换相邻 PNG 时自动刷新选中工程及封面", 20000);
        File.Delete(cover);
        await UntilAsync(() => selected?.Id == initial.Id && PreviewImage.Source is BitmapSource { PixelWidth: 320 } &&
            ProjectPreviewButton.Visibility == Visibility.Visible, "移除相邻 PNG 后用视频首帧作封面", 20000);
        if (Option("--smoke-design-extended") is not null)
        {
            await SelectProjectAsync("调色工程.aep");
            Check(PreviewImage.Source is BitmapSource { PixelWidth: 320 }, "ProRes MOV 首帧显示为 AE 封面");
            await PlayProjectAsync("AE 的 ProRes MOV 从模拟 NAS 实际播放");
        }
    }

    private async Task RunWebParitySmokeAsync()
    {
        var samples = Option("--smoke-samples") ?? throw new ArgumentException("缺少功能对齐样本");
        refreshTimer.Start();
        await ConnectPathAsync(samples);
        var source = Roots.Single()["path"]!.ToString();
        await UntilAsync(() => AllNavCount.Text == "5" && VideoNavCount.Text == "1" &&
            ImageNavCount.Text == "1" && AudioNavCount.Text == "1", "全部素材和三种格式显示准确数量");
        double RightEdge(TextBlock text) => text.TransformToVisual(LibraryNavigation)
            .TransformPoint(new Windows.Foundation.Point(text.ActualWidth, 0)).X;
        await UntilAsync(() => AllNavCount.ActualWidth > 0 && new[] { VideoNavCount, ImageNavCount, AudioNavCount }
            .All(text => text.ActualWidth > 0 && Math.Abs(RightEdge(text) - RightEdge(AllNavCount)) < 1),
            "视频、图片、音频数量与全部素材贴右对齐");
        await NavigateAsync(new());
        Check(collection?.Count == 0 && ((FolderEntry[])DirectFolders.ItemsSource).Single().Source == source &&
            RecursiveButton.IsEnabled && AllNavCount.Text == "5", "全部素材首页与 Web 一样先显示已连接目录");
        RecursiveButton.IsChecked = true;
        await ChangeFiltersAsync();
        Check(collection?.Count == 5 && DirectFolderPanel.Visibility == Visibility.Collapsed, "打开子文件夹范围后显示全库素材");
        foreach (var kind in new[] { "video", "image", "audio" })
        {
            LibraryNavigation.SelectedItem = LibraryNavigation.Items.OfType<ListViewItem>().Single(item => Equals(item.Tag, kind));
            await UntilAsync(() => route.Mode == kind && !loading, $"进入 {kind} 快捷入口");
            Check(collection?.Count == 1 && collection.Row(0).Kind == kind, $"快捷入口只显示 {kind} 素材");
        }
        await NavigateAsync(new("folder", source, Sort: "name"));
        foreach (var kind in new[] { "project", "archive" })
        {
            KindBox.SelectedItem = KindBox.Items.OfType<ComboBoxItem>().Single(item => Equals(item.Tag, kind));
            await UntilAsync(() => route.Kind == kind && !loading, $"应用 {kind} 筛选");
            Check(collection?.Count == 1 && collection.Row(0).Kind == kind, $"可筛选 {kind} 素材");
        }
        var secondPath = Path.Combine(Path.GetDirectoryName(samples)!, "第二素材库");
        Directory.CreateDirectory(secondPath);
        await File.WriteAllTextAsync(Path.Combine(secondPath, "第二份音频.wav"), "隔离测试");
        await ConnectPathAsync(secondPath);
        var second = Roots.Single(root => root["path"]!.ToString() != source)["path"]!.ToString();
        await NavigateAsync(new("folder", source, Kind: "archive", Sort: "name"));
        await SelectPositionsAsync([0], 0, additive: false);
        var selection = selected!.Path;
        var before = CaptureRoute();
        await File.WriteAllTextAsync(Path.Combine(source, "新增文档.txt"), "隔离测试");
        await File.WriteAllTextAsync(Path.Combine(second, "第二份新增资料.txt"), "隔离测试");
        await RescanLibrariesAsync([source, second]);
        Check(CaptureRoute().SameQuery(before) && selected?.Path == selection && Roots.Sum(root => root["count"]!.GetValue<int>()) == 8,
            "重扫两个已连接目录，保留当前目录、筛选、排序和选择");
        await UntilAsync(() => AllNavCount.Text == "8" && AudioNavCount.Text == "2", "类别数量汇总所有在线库");
        var offline = second + "-离线";
        Directory.Move(second, offline);
        try
        {
            await service!.CallAsync("retry-root", new { path = second });
            await UntilAsync(() => AllNavCount.Text == "6" && AudioNavCount.Text == "1", "离线库从全部素材和类别数量同时扣除");
        }
        finally { Directory.Move(offline, second); }
        await service!.CallAsync("retry-root", new { path = second });
        await UntilAsync(() => AllNavCount.Text == "8" && AudioNavCount.Text == "2", "重连后恢复原数量");
        refreshTimer.Stop();

        await NavigateAsync(new("folder", source, Sort: "name"));
        await SelectPositionsAsync([2], 2, additive: false);
        await OpenQuickPreviewAsync();
        Check(quickPreview?.NearbyIndices.SequenceEqual(Enumerable.Range(0, 6)) == true, "快速预览显示同一查询中可点击的附近素材");
        await MoveQuickPreviewAsync(2);
        Check(quickPreview?.Asset?.Index == 4 && selected?.Index == 2, "附近素材可以直接跨项跳转并保留主窗口选择");
        var previewed = quickPreview!.Asset!;
        await quickPreview.SaveDetailsAsync(previewed, previewed.Tags, "预览中编辑", true);
        Check(quickPreview.Asset?.Tags.Contains("预览中编辑") == true && quickPreview.Asset.Favorite &&
            selected?.Index == 2 && FavoriteNavCount.Text == "1", "快速预览保存标签和收藏，并刷新主窗口");
        quickPreview?.Close();
        var audio = collection!.LoadedRows.Single(row => row.Kind == "audio");
        await SelectPositionsAsync([audio.Index], audio.Index, additive: false);
        AuditionAudio();
        await UntilAsync(() => player?.PlaybackSession.Position.TotalMilliseconds > 120, "音频试听能直接播放");
        AuditionAudio();
        await UntilAsync(() => player?.PlaybackSession.PlaybackState == MediaPlaybackState.Paused, "再次试听可暂停");
        var image = collection.LoadedRows.Single(row => row.Kind == "image");
        await SetAssetFavoriteAsync(image, true);
        Check(selected?.Path == audio.Path && collection.LoadedRows.Single(row => row.Path == image.Path).Favorite,
            "独立收藏操作不会抢走当前选择");
        AuditionAudio();
        await UntilAsync(() => auditionPlayer?.PlaybackSession.PlaybackState == MediaPlaybackState.Playing, "恢复音频试听");
        var listening = auditionPlayer!;
        await SelectPositionsAsync([image.Index], image.Index, additive: false);
        Check(auditionPlayer == listening && AuditionTray.Visibility == Visibility.Visible && selected?.Path == image.Path,
            "浏览其他素材时试听转入底栏且保留播放位置");
        var heard = listening.PlaybackSession.Position;
        await UntilAsync(() => listening.PlaybackSession.Position > heard, "切换素材后音频继续播放");
        ClearAudition();
        Check(auditionPlayer == null && AuditionTray.Visibility == Visibility.Collapsed, "底栏可关闭并释放试听");

        var recycle = collection!.LoadedRows.Where(row => row.Kind is "project" or "archive").ToArray();
        await RecycleRowsAsync(recycle);
        await NavigateAsync(new("trash", Kind: "archive"));
        Check(collection?.Count == 1 && TrashNavCount.Text == "2" && TrashActionsButton.Visibility == Visibility.Visible,
            "回收站显示筛选结果、总数和清空入口");
        var pending = ConfirmPurgeAsync(all: true);
        await UntilAsync(() => purgeDialog != null, "打开清空回收站的确认窗口");
        var confirm = purgeDialog!;
        var input = ((StackPanel)confirm.Content).Children.OfType<TextBox>().Single();
        try
        {
            await UntilAsync(() => input.IsLoaded && input.ActualWidth > 0, "确认窗口的输入框已显示");
            Check(!confirm.IsPrimaryButtonEnabled && confirm.Title.ToString()!.Contains("2 项"), "清空操作显示完整数量并要求明确确认");
            input.Text = "彻底删除";
            await UntilAsync(() => confirm.IsPrimaryButtonEnabled, "输入完整确认词后才可删除");
        }
        finally
        {
            confirm.Hide();
            await pending;
        }
        var all = ReadTrashRows(await service!.CallAsync("trash"));
        Check(all.Length == 2 && all.All(row => row.IsTrash), "取消确认保留所有素材，包括被筛选隐藏的素材");
        await PurgeRowsAsync(all);
        Check(ReadTrashRows(await service.CallAsync("trash")).Length == 0 && TrashNavCount.Text == "0",
            "确认后清空隔离回收站内所有测试素材");
    }

    private async Task RunBrowserLayoutSmokeAsync()
    {
        const int folderCount = 30;
        await ConnectPathAsync(Option("--smoke-samples")!);
        var root = route;
        var entries = (FolderEntry[])DirectFolders.ItemsSource;
        Check(entries.Length == folderCount && collection?.Count == 115, "模拟库包含 30 个直接子文件夹和 115 个素材");
        await NavigateAsync(new("folder", root.Source, entries[0].Folder));
        await UntilAsync(() => collection?.LoadedAt(0)?.Poster?.PixelWidth > 0, "样本文件夹生成本机封面缓存");
        await NavigateAsync(root);
        await UntilAsync(() => FindGalleryScroller(Gallery) is { ScrollableHeight: > 1 } &&
            DirectFolders.TryGetElement(0) is Button { Tag: FolderEntry { Cover.PixelWidth: > 0 } },
            "网格顶部文件夹显示已有缓存封面");

        static Windows.Foundation.Rect Bounds(FrameworkElement element, UIElement relativeTo) =>
            element.TransformToVisual(relativeTo).TransformBounds(new(0, 0, element.ActualWidth, element.ActualHeight));

        double VerifyFolderRows(string stage, ListViewBase view)
        {
            var scroll = FindGalleryScroller(view)!;
            var cards = Enumerable.Range(0, folderCount).Select(DirectFolders.TryGetElement).OfType<Button>()
                .Where(card => card.ActualWidth > 0 && card.Content is Grid)
                .Select(card => (Bounds: Bounds(card, DirectFolders), Content: (Grid)card.Content)).ToArray();
            Check(ReferenceEquals(view.Header, DirectFolderPanel) && FindGalleryScroller(DirectFolders) == null &&
                scroll.ScrollableWidth < 1 && cards.Length >= 2,
                stage + "的文件夹与素材共用纵向滚动视口");
            Check(cards.All(card => card.Bounds.Left >= -1 && card.Bounds.Right <= DirectFolders.ActualWidth + 1 &&
                card.Content.Children[0] is Border { Child: SquareThumbnailGrid frame } &&
                frame.ActualWidth > 0 && Math.Abs(frame.ActualWidth - frame.ActualHeight) <= 1 &&
                Bounds((Grid)card.Content.Children[1], DirectFolders).Bottom <= card.Bounds.Bottom + 1),
                stage + "的文件夹封面、名称和数量排列整齐");
            Check(Bounds(DirectFolders, DirectFolderPanel).Bottom <= Bounds(AssetSectionHeading, DirectFolderPanel).Top + 1,
                stage + "的素材分区位于最后一行文件夹之后");
            return DirectFolders.ActualHeight;
        }

        async Task SetThumbnailSizeAsync(double size, double folderWidth)
        {
            ThumbnailSlider.Value = size;
            await UntilAsync(() => DirectFolderLayout.MinItemWidth == folderWidth &&
                DirectFolders.TryGetElement(0) is Button { ActualWidth: > 0 } card &&
                Math.Abs(card.ActualWidth - folderWidth) <= 1,
                $"缩略图大小为 {size:F0} 时文件夹网格完成布局");
        }

        var gallery = FindGalleryScroller(Gallery)!;
        await SetThumbnailSizeAsync(120, 84);
        var compactRowsHeight = VerifyFolderRows("小缩略图", Gallery);
        await SetThumbnailSizeAsync(244, 115);
        var expandedRowsHeight = VerifyFolderRows("大缩略图", Gallery);
        Check(expandedRowsHeight > compactRowsHeight && ((FolderEntry[])DirectFolders.ItemsSource).Length == folderCount &&
            gallery.VerticalOffset < 1, "放大仅改变排列和行数，完整目录仍从页面顶部开始");
        await SetThumbnailSizeAsync(120, 84);

        var seen = new HashSet<int>();
        for (double offset = 0; offset <= AssetContentTop(Gallery); offset += gallery.ViewportHeight / 2)
        {
            gallery.ChangeView(null, offset, null, disableAnimation: true);
            await UntilAsync(() => Math.Abs(gallery.VerticalOffset - offset) <= 1, "滚动穿过文件夹网格");
            Gallery.UpdateLayout();
            for (var index = 0; index < folderCount; index++)
            {
                if (DirectFolders.TryGetElement(index) is not Button { ActualHeight: > 0 } card) continue;
                var bounds = Bounds(card, Gallery);
                if (bounds.Top >= -1 && bounds.Bottom <= gallery.ViewportHeight + 1) seen.Add(index);
            }
        }
        Check(seen.Count == folderCount, $"通过同一滚动区可完整看到所有 {seen.Count} 个文件夹");
        gallery.ChangeView(null, AssetContentTop(Gallery), null, disableAnimation: true);
        await UntilAsync(() => Gallery.ContainerFromIndex(0) is GridViewItem { ContentTemplateRoot: Grid content } &&
            content.Children[0] is Border { Child: SquareThumbnailGrid frame } &&
            frame.ActualWidth > 0 && Math.Abs(frame.ActualWidth - frame.ActualHeight) <= 1 &&
            Math.Abs(gallery.VerticalOffset - AssetContentTop(Gallery)) <= 1, "继续滚动后显示首张方形素材卡片");
        var assetTop = AssetContentTop(Gallery);
        var firstCard = (GridViewItem)Gallery.ContainerFromIndex(0);
        Check(Math.Abs(Bounds(firstCard, Gallery).Top) <= 2 && HitRectangle(new(2, assetTop + 2), new(30, assetTop + 30)).SequenceEqual([0]),
            "共用滚动区时首张素材和拖框选择的坐标一致");

        var size = AppWindow.Size;
        gallery.ChangeView(null, 0, null, disableAnimation: true);
        await UntilAsync(() => gallery.VerticalOffset < 1 && DirectFolders.TryGetElement(0) is Button, "同一滚动条返回第一个文件夹");
        if (AppWindow.Presenter is OverlappedPresenter presenter)
        {
            presenter.Maximize();
            await UntilAsync(() => presenter.State == OverlappedPresenterState.Maximized &&
                DirectFolders.TryGetElement(1) is Button { ActualWidth: > 0 }, "最大化完成布局");
            VerifyFolderRows("最大化窗口", Gallery);
            presenter.Restore();
        }
        var scale = RootGrid.XamlRoot.RasterizationScale;
        AppWindow.Resize(new((int)Math.Round(820 * scale), size.Height));
        await UntilAsync(() => RootGrid.ActualWidth <= 840 &&
            DirectFolders.TryGetElement(1) is Button { ActualWidth: > 0 }, "窄窗口完成布局");
        Check(VerifyFolderRows("窄窗口", Gallery) >= compactRowsHeight, "窗口收窄时增加行数");
        ListModeButton.IsChecked = true;
        ToggleView(this, new RoutedEventArgs());
        await UntilAsync(() => FindGalleryScroller(DetailsList) is { ScrollableHeight: > 1 } &&
            DirectFolders.TryGetElement(0) is Button { ActualWidth: > 0 }, "列表共享完整文件夹网格");
        VerifyFolderRows("列表模式", DetailsList);
        ListModeButton.IsChecked = false;
        ToggleView(this, new RoutedEventArgs());
        AppWindow.Resize(size);
        await UntilAsync(() => Math.Abs(RootGrid.ActualWidth * scale - size.Width) <= 24 &&
            DirectFolders.TryGetElement(0) is Button { ActualWidth: > 0 } && gallery.VerticalOffset < 1, "恢复截图宽度和顶部位置");

        var (budget, leftMinimum, rightMinimum) = PaneWidthLimits();
        var preferredInspector = inspectorWidth;
        ChangePaneWidth(true, budget);
        await UntilAsync(() => Math.Abs(BodyGrid.ColumnDefinitions[0].ActualWidth - (budget - rightMinimum)) <= 1 &&
            Math.Abs(BodyGrid.ColumnDefinitions[4].ActualWidth - rightMinimum) <= 1 &&
            BodyGrid.ColumnDefinitions[2].ActualWidth >= MinimumGalleryWidth - 1, "左栏可借用右栏余量，素材区保持可用");
        Check(inspectorWidth == preferredInspector && paneWidthPriority == "sidebar", "拖宽文件树保留原来的预览栏宽度偏好");
        await PersistAsync();
        var workspace = await service!.CallAsync("workspace");
        Check(workspace["panel_widths"]?["priority"]?.GetValue<string>() == "sidebar" &&
            workspace["panel_widths"]?["inspector"]?.GetValue<double>() == preferredInspector, "工作区保存分栏宽度和调整优先顺序");
        ResetDivider(SidebarDivider);
        await UntilAsync(() => Math.Abs(BodyGrid.ColumnDefinitions[4].ActualWidth - preferredInspector) <= 1,
            "文件树复位后预览栏恢复原来的宽度");

        var preferredSidebar = sidebarWidth;
        ChangePaneWidth(false, budget);
        await UntilAsync(() => Math.Abs(BodyGrid.ColumnDefinitions[4].ActualWidth - (budget - leftMinimum)) <= 1 &&
            Math.Abs(BodyGrid.ColumnDefinitions[0].ActualWidth - leftMinimum) <= 1 &&
            BodyGrid.ColumnDefinitions[2].ActualWidth >= MinimumGalleryWidth - 1, "右栏可借用左栏余量，素材区保持可用");
        Check(sidebarWidth == preferredSidebar && paneWidthPriority == "inspector", "拖宽预览栏保留原来的文件树宽度偏好");
        ResetDivider(InspectorDivider);

        Check(Bounds(DirectorySection, SidebarSections).Top < Bounds(SidebarCategories, SidebarSections).Top,
            "默认先显示文件夹树，分类与收藏位于下方");
        var originalLayout = CaptureWorkspaceLayout();
        var originalRoute = route;
        await SaveNamedLayoutAsync("浏览素材");
        var review = originalLayout with
        {
            SidebarWidth = 280, DirectoryRatio = 0.47, PreviewHeight = 215, ThumbnailSize = 172, List = true,
            Panels = originalLayout.Panels with { Inspector = false, Tags = false, FoldersOnTop = false }
        };
        ApplyWorkspaceLayout(null, review);
        await SaveNamedLayoutAsync("审片");
        var stored = await service.CallAsync("workspace");
        savedLayouts.Clear();
        RestoreLayoutPresets(stored);
        Check(activeLayoutName == "审片" && savedLayouts.Count == 2, "工作区可保存并读取两个独立命名的布局");

        ApplyWorkspaceLayout("浏览素材", savedLayouts["浏览素材"]);
        await UntilAsync(() => Gallery.Visibility == Visibility.Visible && InspectorPane.Visibility == Visibility.Visible &&
            SidebarTagsSection.Visibility == Visibility.Visible && Grid.GetRow(DirectorySection) == 0, "切回网格布局并显示文件夹树和预览");
        ApplyWorkspaceLayout("审片", savedLayouts["审片"]);
        await UntilAsync(() => DetailsList.Visibility == Visibility.Visible && InspectorPane.Visibility == Visibility.Collapsed &&
            SidebarTagsSection.Visibility == Visibility.Collapsed && Grid.GetRow(DirectorySection) == 2, "切换布局恢复列表、面板可见性和侧栏顺序");
        Check(route == originalRoute && collection?.Count == 115 && sidebarWidth == 280 && directoryRatio == 0.47 &&
            preferredPreviewHeight == 215 && thumbnailSize == 172,
            "布局切换保留当前素材范围并恢复缩略图与分隔尺寸");
        ApplyWorkspaceLayout(null, originalLayout);
    }

    private async Task RunInspectorLayoutSmokeAsync()
    {
        var samples = Option("--smoke-samples") ?? throw new ArgumentException("缺少预览样本");
        await ConnectPathAsync(samples);
        var video = collection!.LoadedRows.Single(row => row.Kind == "video");
        var audio = collection.LoadedRows.Single(row => row.Kind == "audio");
        ChangePaneWidth(false, 278);
        RenderSelection(video);
        await UntilAsync(() => player?.PlaybackSession.NaturalDuration.TotalSeconds > 1, "截图宽度下的原生视频");

        static IEnumerable<FrameworkElement> Elements(DependencyObject parent)
        {
            for (var index = 0; index < VisualTreeHelper.GetChildrenCount(parent); index++)
            {
                var child = VisualTreeHelper.GetChild(parent, index);
                if (child is FrameworkElement element && element.Visibility == Visibility.Collapsed) continue;
                if (child is FrameworkElement visible) yield return visible;
                foreach (var descendant in Elements(child)) yield return descendant;
            }
        }

        async Task CheckTransportAsync(int width, string stage)
        {
            await UntilAsync(() => Math.Abs(PreviewWell.ActualWidth - width) <= 1, stage + "调整宽度");
            await Task.Delay(150);
            var elements = Elements(PreviewWell).ToArray();
            var panelHeight = elements.Single(element => element.Name == "ControlPanelGrid").ActualHeight;
            var controls = elements.Where(element => element is Button or Slider && element.ActualWidth > 1)
                .Select(element => (element.Name, Bounds: element.TransformToVisual(PreviewWell).TransformBounds(
                    new Windows.Foundation.Rect(0, 0, element.ActualWidth, element.ActualHeight))))
                .OrderBy(element => element.Bounds.Left).ToArray();
            Check(panelHeight is > 0 and <= 50 &&
                controls.Any(element => element.Name == "ProgressSlider" && element.Bounds.Width >= 48) &&
                controls.Any(element => element.Name == "PlayPauseButtonOnLeft") &&
                controls.Any(element => element.Name == "VolumeMuteButton") &&
                controls.Zip(controls.Skip(1)).All(pair => pair.First.Bounds.Right <= pair.Second.Bounds.Left + 1) &&
                controls.All(element => element.Bounds.Left >= -1 && element.Bounds.Right <= PreviewWell.ActualWidth + 1),
                stage + "的播放、进度和音量完整位于单行控制条内（宽 " + PreviewWell.ActualWidth + "，控制条高 " + panelHeight + "，" +
                string.Join(", ", controls.Select(element => $"{element.Name} {element.Bounds.Left:F0}…{element.Bounds.Right:F0}")) + "）");
        }

        await CheckTransportAsync(248, "截图宽度");
        Check(Math.Abs(PreviewWell.ActualHeight - 248 * 9.0 / 16) <= 1, "预览默认按可用宽度自动调整高度");
        ChangePaneWidth(false, 214);
        await CheckTransportAsync(184, "最窄手动分栏");
        var size = AppWindow.Size;
        var scale = RootGrid.XamlRoot.RasterizationScale;
        AppWindow.Resize(new((int)Math.Round(560 * scale), size.Height));
        await UntilAsync(() => PreviewWell.ActualWidth is > 0 and < 184, "窄窗口自动收缩分栏");
        await CheckTransportAsync((int)Math.Round(PreviewWell.ActualWidth), "窄窗口自动收缩");
        TogglePlayback();
        await UntilAsync(() => player?.PlaybackSession.Position.TotalMilliseconds > 150, "最窄宽度播放推进");
        AppWindow.Resize(size);
        await UntilAsync(() => BodyGrid.ActualWidth > 1000, "恢复窗口宽度");
        PlayerElement!.IsFullWindow = true;
        await UntilAsync(() => PlayerElement?.IsFullWindow == true && !InspectorTransport.IsCompact &&
            InspectorTransport.IsPlaybackRateButtonVisible && InspectorTransport.IsZoomButtonVisible, "全窗口显示完整播放控制");
        PlayerElement!.IsFullWindow = false;
        ChangePaneWidth(false, 400);
        await CheckTransportAsync(370, "加宽后的分栏");
        Check(Math.Abs(PreviewWell.ActualHeight - 370 * 9.0 / 16) <= 1, "拖宽预览栏时自动增高");
        var originalPlayer = player;
        ChangePreviewHeight(330);
        await UntilAsync(() => Math.Abs(PreviewWell.ActualHeight - 330) <= 1, "手动放大预览");
        AppWindow.Resize(new(size.Width, (int)Math.Round(444 * scale)));
        await UntilAsync(() => PreviewWell.ActualHeight < 235 && PreviewDetails.ActualHeight >= 64, "窗口变矮时为详情保留空间");
        Check(preferredPreviewHeight == 330 && ReferenceEquals(originalPlayer, player), "自适应保留手动高度和当前播放器");
        AppWindow.Resize(size);
        await UntilAsync(() => Math.Abs(PreviewWell.ActualHeight - 330) <= 1, "恢复窗口时恢复手动高度");
        ResetDivider(PreviewDivider);
        await UntilAsync(() => preferredPreviewHeight == null && Math.Abs(PreviewWell.ActualHeight - 370 * 9.0 / 16) <= 1, "重置到自动预览高度");
        ChangePaneWidth(false, 214);
        RenderSelection(audio);
        await UntilAsync(() => player?.PlaybackSession.NaturalDuration.TotalSeconds > 1, "切换到音频");
        await CheckTransportAsync(184, "窄分栏音频");
        ChangePaneWidth(true, 2000);
        await UntilAsync(() => BodyGrid.ColumnDefinitions[0].ActualWidth > 420 &&
            BodyGrid.ColumnDefinitions[2].ActualWidth >= MinimumGalleryWidth - 1, "文件树可超过旧宽度上限且素材区仍可用");
        var savedSidebar = sidebarWidth;
        AppWindow.Resize(new((int)Math.Round(760 * scale), size.Height));
        await UntilAsync(() => BodyGrid.ColumnDefinitions[0].ActualWidth < savedSidebar - 5, "窄窗口暂时收缩自定义文件树");
        AppWindow.Resize(size);
        await UntilAsync(() => Math.Abs(BodyGrid.ColumnDefinitions[0].ActualWidth - savedSidebar) <= 1, "还原窗口时恢复自定义文件树宽度");
        ResetDivider(SidebarDivider);
        ChangePaneWidth(false, 2000);
        await UntilAsync(() => BodyGrid.ColumnDefinitions[4].ActualWidth > 520 &&
            BodyGrid.ColumnDefinitions[2].ActualWidth >= MinimumGalleryWidth - 1, "详情栏可超过旧宽度上限且素材区仍可用");
    }

    private async Task RunFolderFirstScreenSmokeAsync()
    {
        var source = route.Source;
        Check(CurrentRoot != null && route.Folder == "场景-00", "重启后恢复已索引的模拟 NAS 素材库");
        await WaitForGridViewportAsync("起始目录的首屏已显示", 12000);
        await ReloadAsync();
        Check(CurrentRoot?["available"]?.GetValue<bool>() == true, "模拟 NAS 目录已在线");
        BrowseRoute Folder(int number) => new("folder", source, $"场景-{number:00}", Sort: "name");

        var measureFrame = Option("--smoke-folder-frame") == "enabled";
        async Task<long> VerifyScreenAsync(int number)
        {
            var data = collection!;
            long displayed;
            if (measureFrame) displayed = await WaitForRenderedFolderGalleryAsync(data);
            else
            {
                await UntilAsync(() => Gallery.ItemsSource == data &&
                    Gallery.ItemsPanelRoot is ItemsWrapGrid { FirstVisibleIndex: >= 0 } panel &&
                    Gallery.ContainerFromIndex(panel.FirstVisibleIndex) is FrameworkElement { ActualWidth: > 0 },
                    $"文件夹 {number} 卡片已绑定目标索引");
                await WaitForGridViewportAsync($"文件夹 {number} 首屏缩略图齐全", 12000);
                displayed = Stopwatch.GetTimestamp();
            }
            Check(ReferenceEquals(collection, data) && route.Folder == Folder(number).Folder && data.Count == 72,
                $"文件夹 {number} 只显示当前目录的素材");
            var item = data.LoadedAt(VisibleIndex)!;
            Check(Path.GetFileName(Path.GetDirectoryName(item.Path)) == route.Folder && item.Poster is WriteableBitmap,
                $"文件夹 {number} 显示目标卡片的缓存位图");
            using var pixels = ((WriteableBitmap)item.Poster!).PixelBuffer.AsStream();
            var sample = new byte[4];
            pixels.ReadExactly(sample);
            Check(Math.Abs(sample[2] - (20 + number * 20)) <= 5, $"文件夹 {number} 的封面没有串到其他目录");
            return displayed;
        }

        MediaAsset? assetToUpdate = null;
        foreach (var number in new[] { 1, 4, 2, 5, 3, 6 })
        {
            var started = Stopwatch.GetTimestamp();
            folderStagePrefix = $"folder_{number}";
            await NavigateAsync(Folder(number));
            var committed = Stopwatch.GetTimestamp();
            folderStagePrefix = null;
            var displayed = await VerifyScreenAsync(number);
            smokeTimings[$"folder_{number}_first_screen_ms"] = Stopwatch.GetElapsedTime(started, displayed).TotalMilliseconds;
            smokeTimings[$"folder_{number}_after_commit_ms"] = Stopwatch.GetElapsedTime(committed, displayed).TotalMilliseconds;
            if (number == 3) assetToUpdate = collection!.LoadedAt(0);
        }
        if (!SmokeDisableFolderSnapshot)
            Check(smokeTimings.GetValueOrDefault("folder_snapshot_reuses") == 6, "已知目录切换使用当前索引版本的目录树");

        if (Option("--smoke-folder-switch-stress") != "enabled") return;
        await service!.CallAsync("workspace");
        var response = service.CallAsync("workspace");
        Thread.Sleep(300);
        Check(response.IsCompletedSuccessfully, "界面线程忙时，本机服务仍能完成请求");
        await response;
        var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        holdCachedPosterWorkerForSmoke = release.Task;
        try
        {
            await NavigateAsync(Folder(7));
            await UntilAsync(() => decodingCachedPosters.Count > 0 && cachedPosterReadScope != null, "上一目录有尚未返回的本机缩略图任务");
            var previous = cachedPosterReadScope!.Token;
            holdCachedPosterWorkerForSmoke = null;
            var passing = NavigateAsync(Folder(8));
            var final = NavigateAsync(Folder(9));
            await Task.WhenAll(passing, final);
            Check(previous.IsCancellationRequested, "连续切换目录时取消旧目录的解码");
            await VerifyScreenAsync(9);
            Check(!release.Task.IsCompleted, "旧解码尚未释放时最后一个目录也可以完成首屏");
        }
        finally
        {
            holdCachedPosterWorkerForSmoke = null;
            release.TrySetResult();
        }

        var asset = assetToUpdate ?? throw new InvalidOperationException("缺少目录变更测试素材");
        var retries = smokeTimings.GetValueOrDefault("folder_revision_retries");
        await service!.ActionAsync("update", new { id = asset.Id, favorite = true, tags = "切换前已更新", expected_paths = ExpectedPaths([asset]) });
        await NavigateAsync(Folder(3));
        await VerifyScreenAsync(3);
        var mutationRetries = smokeTimings.GetValueOrDefault("folder_revision_retries") - retries;
        Check(mutationRetries == 1, "索引变化后只重新读取一次目录树");
        Check(collection!.LoadedRows.Any(row => row.Id == asset.Id && row.Favorite && row.Tags.Contains("切换前已更新")),
            "切换目录后显示最新标签和收藏");

        var archive = new BrowseRoute("folder", source, "归档-000", Sort: "name");
        FolderSearch.Text = "场景-09";
        await NavigateAsync(archive);
        var withSearch = ((FolderEntry[])DirectFolders.ItemsSource).Select(entry => entry.Folder).ToArray();
        Check(withSearch.Length == 20 && withSearch.All(path => path.StartsWith("归档-000/资料-", StringComparison.Ordinal)),
            "侧栏筛选进行时，中间区域显示完整的直属子文件夹");
        FolderSearch.Text = "";
        await NavigateAsync(Folder(3));
        await NavigateAsync(archive);
        Check(withSearch.SequenceEqual(((FolderEntry[])DirectFolders.ItemsSource).Select(entry => entry.Folder)),
            "恢复完整目录树后，子文件夹卡片保持一致的名称和顺序");

        await NavigateAsync(Folder(1));
        await VerifyScreenAsync(1);
        var selectedPath = collection!.Row(45).Path;
        await SelectPositionsAsync([45], 45, additive: false);
        RestoreBrowserPosition(Gallery, 45, null);
        await UntilAsync(() => VisibleIndex >= 35, "在原目录滚动到远处并选中素材");
        var restoredTop = VisibleIndex;
        await NavigateAsync(Folder(2));
        await VerifyScreenAsync(2);
        Check(VisibleIndex == 0 && chosen.Count == 0 && selected == null, "新目录停在顶部，选择只属于当前目录");
        var back = history.Travel(-1) ?? throw new InvalidOperationException("缺少返回目录记录");
        await NavigateAsync(back, travel: true);
        await UntilAsync(() => chosen.Count == 1 && selected?.Path == selectedPath && VisibleIndex == restoredTop,
            "返回原目录恢复滚动位置与选中的原素材");
    }

    private async Task<long> WaitForRenderedFolderGalleryAsync(CatalogCollection data)
    {
        var ready = new TaskCompletionSource<long>(TaskCreationOptions.RunContinuationsAsynchronously);
        void Probe(object? sender, object args)
        {
            if (Gallery.ItemsSource != data || Gallery.ItemsPanelRoot is not ItemsWrapGrid panel ||
                panel.FirstVisibleIndex < 0 || panel.LastVisibleIndex < panel.FirstVisibleIndex) return;
            for (var index = panel.FirstVisibleIndex; index <= panel.LastVisibleIndex; index++)
            {
                if (data.LoadedAt(index) is not { CardPoster.PixelWidth: > 0 } item ||
                    Gallery.ContainerFromIndex(index) is not GridViewItem { ActualWidth: > 0, ContentTemplateRoot: Grid card } ||
                    card.Children.FirstOrDefault() is not Border { Tag: MediaAsset bound, Child: SquareThumbnailGrid cover } ||
                    !ReferenceEquals(item, bound) || !cover.Children.OfType<Microsoft.UI.Xaml.Shapes.Rectangle>().Any(shape =>
                        shape.Fill is ImageBrush brush && ReferenceEquals(brush.ImageSource, item.CardPoster))) return;
            }
            ready.TrySetResult(Stopwatch.GetTimestamp());
        }
        CompositionTarget.Rendering += Probe;
        try { return await ready.Task.WaitAsync(TimeSpan.FromSeconds(12)); }
        finally { CompositionTarget.Rendering -= Probe; }
    }

    private async Task RunColdGridSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples")!);
        var path = Roots.Single()["path"]!.ToString();
        await NavigateAsync(new("folder", path, "场景-04"));
        Check(collection?.Count == 0, "从没有直属素材的文件夹开始冷缓存测试");
        var elapsed = Stopwatch.StartNew();
        await service!.CallAsync("grid-cache-start");
        await NavigateAsync(new("folder", path, "场景-07", Sort: "name"));
        await UntilAsync(() => collection?.LoadedAt(0)?.Poster?.PixelWidth > 0, "冷缓存首次显示缩略图");
        smokeTimings["cold_first_poster_ms"] = elapsed.Elapsed.TotalMilliseconds;
        await WaitForGridViewportAsync("冷缓存整屏缩略图已显示", 15000);
        smokeTimings["cold_full_viewport_ms"] = elapsed.Elapsed.TotalMilliseconds;
        elapsed.Restart();
        await NavigateAsync(new("folder", path, "场景-05", Sort: "name"));
        await WaitForGridViewportAsync("整库仍在准备时另一个目录显示整屏", 15000);
        smokeTimings["cold_other_folder_ms"] = elapsed.Elapsed.TotalMilliseconds;
    }

    private async Task RunGridCacheSmokeAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples")!);
        var path = Roots.Single()["path"]!.ToString();
        await NavigateAsync(new("folder", path, "场景-04"));
        Check(collection?.Count == 0 && DirectFolders.ItemsSource is FolderEntry[] { Length: 1 },
            "打开只有下级目录的项目，当前列表没有待生成的素材卡片");
        var stopwatch = Stopwatch.StartNew();
        await service!.CallAsync("grid-cache-start");
        JsonNode? state = null;
        int? readyWhenCoverAppeared = null;
        while (stopwatch.Elapsed < TimeSpan.FromSeconds(70))
        {
            var snapshot = await service.CallAsync("catalog");
            state = snapshot["thumbnail_cache"];
            UpdateThumbnailCacheStatus(snapshot);
            if (readyWhenCoverAppeared == null &&
                DirectFolders.ItemsSource is FolderEntry[] { Length: 1 } children &&
                children[0].Cover?.PixelWidth > 0)
            {
                readyWhenCoverAppeared = state?["ready"]?.GetValue<int>();
                smokeTimings["focused_folder_cover_ms"] = stopwatch.Elapsed.TotalMilliseconds;
            }
            if (state?["phase"]?.ToString() == "complete") break;
            await Task.Delay(150);
        }
        Check(state?["ready"]?.GetValue<int>() == 384 && state?["total"]?.GetValue<int>() == 384,
            $"未打开文件夹时后台完成 384 个真实缩略图（{state}）");
        Check(ThumbnailCacheStatus.Text.Contains("384/384"), "状态栏显示整库缩略图进度");
        Check(readyWhenCoverAppeared is > 0 and < 64,
            "整库尚在准备时，当前项目的下级文件夹已使用深层素材封面");
        smokeTimings["grid_cache_build_ms"] = stopwatch.Elapsed.TotalMilliseconds;

        foreach (var target in new[] { 7, 2, 5, 0 })
        {
            stopwatch.Restart();
            await NavigateAsync(new("folder", path, $"场景-{target:00}", Sort: "name"));
            await UntilAsync(() => VisibleIndex < 5, $"文件夹 {target} 定位到首屏", 1000);
            await WaitForGridViewportAsync($"首次打开文件夹 {target} 的整屏缩略图");
            Check(stopwatch.ElapsedMilliseconds < 1000 && collection?.Count == 48, $"文件夹 {target} 一秒内显示完整首屏");
            smokeTimings[$"cold_folder_{target}_ms"] = stopwatch.Elapsed.TotalMilliseconds;

            stopwatch.Restart();
            ActiveView.ScrollIntoView(collection!.Row(35), ScrollIntoViewAlignment.Leading);
            await UntilAsync(() => VisibleIndex >= 30, $"跳到文件夹 {target} 的远处");
            await WaitForGridViewportAsync($"文件夹 {target} 一次跳转后的整屏缩略图");
            Check(stopwatch.ElapsedMilliseconds < 1000, $"文件夹 {target} 大幅跳转后一秒内显示整屏");
            smokeTimings[$"random_jump_{target}_ms"] = stopwatch.Elapsed.TotalMilliseconds;
        }
        await NavigateAsync(new("folder", path, Sort: "name", Recursive: true));
        foreach (var position in new[] { 291, 34, 163, 356 })
        {
            stopwatch.Restart();
            ActiveView.ScrollIntoView(collection!.Row(position), ScrollIntoViewAlignment.Leading);
            await UntilAsync(() => Math.Abs(VisibleIndex - position) <= 5, $"跨分页定位到 {position}", 1000);
            await WaitForGridViewportAsync($"跨分页跳到 {position} 后显示整屏");
            Check(stopwatch.ElapsedMilliseconds < 1000, $"随机跳到 {position} 后一秒内显示整屏");
            smokeTimings[$"global_jump_{position}_ms"] = stopwatch.Elapsed.TotalMilliseconds;
        }
        await VerifyJumpWhilePosterCacheIsBusyAsync();
        await VerifyPagePostersDuringBusyLookupsAsync(path);
        await VerifyDenseGridCacheAsync(path);
        await VerifyCachedPosterFollowsRenameAsync(path);
        await VerifyPosterScaleAndInspectorAsync(path);
        await VerifyColorFiltersAsync(path);
    }

    private async Task VerifyColorFiltersAsync(string source)
    {
        await NavigateAsync(new("folder", source, "场景-00", Sort: "name"));

        static Button? ApplyButton(DependencyObject parent)
        {
            if (parent is Button { Content: "应用筛选" } button) return button;
            for (var index = 0; index < VisualTreeHelper.GetChildrenCount(parent); index++)
                if (ApplyButton(VisualTreeHelper.GetChild(parent, index)) is { } found) return found;
            return null;
        }

        async Task ApplyVisualFilters(string colors, string shape = "", string rating = "")
        {
            OnAdvancedFilters(this, new RoutedEventArgs());
            await UntilAsync(() => advancedFiltersDialog is { IsLoaded: true } dialog && ApplyButton(dialog) != null,
                "打开带封面色系的高级筛选");
            var dialog = advancedFiltersDialog!;
            var content = (StackPanel)((ScrollViewer)((StackPanel)dialog.Content).Children[0]).Content;
            var swatches = content.Children.OfType<StackPanel>()
                .SelectMany(panel => panel.Children.OfType<StackPanel>())
                .SelectMany(panel => panel.Children.OfType<CheckBox>()).ToArray();
            Check(swatches.Length == 12, "高级筛选显示 12 个可选色系");
            var selection = colors.Split(',');
            foreach (var swatch in swatches) swatch.IsChecked = selection.Contains(swatch.Tag?.ToString());
            var stars = content.Children.OfType<ComboBox>().Single(control => Equals(control.Header, "评分"));
            stars.SelectedItem = stars.Items.OfType<ComboBoxItem>().Single(option => (string)option.Tag == rating);
            if (shape.Length > 0)
            {
                var picker = content.Children.OfType<ComboBox>().Single(control => Equals(control.Header, "画面形状"));
                picker.SelectedItem = picker.Items.OfType<ComboBoxItem>().Single(option => (string)option.Tag == shape);
                var width = content.Children.OfType<Grid>().SelectMany(grid => grid.Children.OfType<TextBox>())
                    .Single(field => Equals(field.Header, "最小宽度（像素）"));
                width.Text = "0";
                await UntilAsync(() => !dialog.IsPrimaryButtonEnabled, "等待像素输入校验");
                Check(!dialog.IsPrimaryButtonEnabled, "高级筛选拒绝 0 像素");
                width.Text = "1200";
                await UntilAsync(() => dialog.IsPrimaryButtonEnabled, "接受有效的像素值");
            }
            var peer = new Microsoft.UI.Xaml.Automation.Peers.ButtonAutomationPeer(ApplyButton(dialog)!);
            var invoke = (Microsoft.UI.Xaml.Automation.Provider.IInvokeProvider)peer.GetPattern(
                Microsoft.UI.Xaml.Automation.Peers.PatternInterface.Invoke);
            invoke.Invoke();
            await UntilAsync(() => advancedFiltersDialog == null && !loading &&
                route.Filters.Colors == colors && route.Filters.Shape == shape && route.Filters.Rating == rating,
                "将所选筛选应用到当前目录");
        }

        await ApplyVisualFilters("red");
        Check(collection?.Count == 0, "红色色系不匹配已分析的灰阶封面");
        await ApplyVisualFilters("gray,red", "portrait");
        Check(collection?.Count == 0, "竖版筛选排除横版封面");
        await ApplyVisualFilters("gray,red", "landscape", "0");
        Check(collection?.Count == 48, "多个色系按任一匹配筛选，保留当前文件夹范围");
        Check(route.Filters.MinWidth == 1200, "宽度按原始 1200 像素匹配，而非使用缩略图像素");
        var saved = new SmartFolder(Guid.NewGuid(), "灰阶素材", CurrentFilterRule());
        smartFolders.Add(saved);
        await NavigateAsync(new("folder", source));
        await NavigateAsync(saved.Rule with { SmartFolderId = saved.Id });
        Check(route.Filters.Colors == "gray,red" && route.Filters.Shape == "landscape" &&
            route.Filters.MinWidth == 1200 && route.Filters.Rating == "0" && collection?.Count == 48,
            "智能文件夹重新打开后保留色系、形状、尺寸和评分筛选");
        await UntilAsync(() => AppliedFiltersStrip.Visibility == Visibility.Visible && AppliedFilters.Children.Count == 5,
            "浏览栏直接显示四项组合筛选");
        var removeShape = AppliedFilters.Children.OfType<Button>().Single(button =>
            Microsoft.UI.Xaml.Automation.AutomationProperties.GetName(button) == "移除形状筛选");
        var shapePeer = new Microsoft.UI.Xaml.Automation.Peers.ButtonAutomationPeer(removeShape);
        ((Microsoft.UI.Xaml.Automation.Provider.IInvokeProvider)shapePeer.GetPattern(
            Microsoft.UI.Xaml.Automation.Peers.PatternInterface.Invoke)).Invoke();
        await UntilAsync(() => !loading && route.Filters.Shape == "" && AppliedFilters.Children.Count == 4,
            "直接移除一个筛选条件");
        Check(route.Filters.Colors == "gray,red" && route.Filters.MinWidth == 1200 && route.Filters.Rating == "0" &&
            collection?.Count == 48, "移除形状时保留色系、尺寸和评分");
    }

    private async Task VerifyPosterMemoryAsync()
    {
        await ConnectPathAsync(Option("--smoke-samples")!);
        var source = Roots.Single()["path"]!.ToString();
        AppWindow.Resize(new(1280, 900));
        await NavigateAsync(new("folder", source, Sort: "name", Recursive: true));
        var data = collection!;
        Check(data.Count >= 1024, $"大图样本索引已加载 {data.Count:N0} 项");
        await UntilAsync(() => ActiveView == Gallery && Gallery.ItemsPanelRoot is ItemsWrapGrid &&
            FindGalleryScroller(Gallery) is { ViewportWidth: > 0, ViewportHeight: > 0 }, "大图样本的网格布局准备完成");
        var panel = (ItemsWrapGrid)Gallery.ItemsPanelRoot!;
        thumbnailSize = ThumbnailSlider.Maximum;
        SizeGalleryPanel(panel);
        smokeTimings["poster_memory_card_width"] = panel.ItemWidth;
        smokeTimings["poster_memory_window_height"] = Gallery.ActualHeight;

        async Task<double> JumpAsync(int index)
        {
            var timer = Stopwatch.StartNew();
            ActiveView.ScrollIntoView(data.Row(index), ScrollIntoViewAlignment.Leading);
            await UntilAsync(() => Math.Abs(VisibleIndex - index) <= 4, $"高分辨率缩略图跳转到 {index}", 3000);
            await WaitForGridViewportAsync($"高分辨率缩略图完整显示 {index}", 3000);
            return timer.Elapsed.TotalMilliseconds;
        }

        await JumpAsync(0);
        await SelectPositionsAsync([0], 0, false);
        var selectedPoster = selected?.GalleryThumbnail;
        Check(selectedPoster != null, "选中素材已经准备好缩略图");
        var durations = new List<double>();
        double peakBytes = 0;
        for (var step = 1; step <= 32; step++)
        {
            durations.Add(await JumpAsync(step * 22));
            peakBytes = Math.Max(peakBytes, bitmaps.PixelBytes);
        }
        smokeTimings["poster_memory_median_jump_ms"] = durations.Order().ElementAt(durations.Count / 2);
        smokeTimings["poster_memory_peak_pixel_mib"] = peakBytes / (1024 * 1024);
        smokeTimings["poster_memory_end_count"] = bitmaps.Count;
        Check(ReferenceEquals(selected?.GalleryThumbnail, selectedPoster), "滚动时仍保留选中素材的位图");
        if (!smokeIgnorePosterByteBudget)
            Check(peakBytes <= RecentPosterByteBudget, "大图浏览时屏外位图遵循像素预算");

        var before = data.LoadedAt(32 * 22)?.GalleryThumbnail;
        Check(before != null, "最后一个视口的位图已经就绪");
        await JumpAsync(32 * 22 - 8);
        smokeTimings["poster_memory_near_return_ms"] = await JumpAsync(32 * 22);
        Check(ReferenceEquals(data.LoadedAt(32 * 22)?.GalleryThumbnail, before), "小幅来回滚动可直接复用已解码缩略图");
    }

    private async Task VerifyDenseGridCacheAsync(string path)
    {
        await NavigateAsync(new("folder", path, Sort: "name", Recursive: true));
        await UntilAsync(() => collection?.Count >= 384 && Gallery.ItemsPanelRoot is ItemsWrapGrid &&
            FindGalleryScroller(Gallery) is { ViewportWidth: > 0, ViewportHeight: > 0 },
            "大视口压力测试准备完成");
        var panel = (ItemsWrapGrid)Gallery.ItemsPanelRoot!;
        var scroll = FindGalleryScroller(Gallery)!;
        var folders = DirectFolderPanel.Visibility;
        try
        {
            // 在普通显示器上模拟高分辨率窗口里同时可见的卡片量。
            smokeTimings["dense_container_transitions"] = Gallery.ItemContainerTransitions?.Count ?? 0;
            DirectFolderPanel.Visibility = Visibility.Collapsed;
            scroll.ChangeView(null, 0, null, disableAnimation: true);
            var density = Stopwatch.StartNew();
            measureDensePosterStages = true;
            panel.ItemWidth = Math.Max(26, Math.Floor(scroll.ViewportWidth / 20) - 2);
            panel.ItemHeight = Math.Max(26, Math.Floor(scroll.ViewportHeight / 13));
            UpdateGalleryCacheLength(panel);
            try
            {
                await UntilAsync(() => panel.LastVisibleIndex - panel.FirstVisibleIndex >= 210,
                    "同一视口显示超过 210 张卡片", 2500);
            }
            catch (TimeoutException error)
            {
                throw new TimeoutException(
                    $"视口 {scroll.ViewportWidth:F0} × {scroll.ViewportHeight:F0} · " +
                    $"卡片 {panel.ItemWidth:F0} × {panel.ItemHeight:F0} · " +
                    $"当前可见 {panel.FirstVisibleIndex}–{panel.LastVisibleIndex} · 共 {collection?.Count} 项", error);
            }
            smokeTimings["dense_layout_ms"] = density.Elapsed.TotalMilliseconds;
            smokeTimings["dense_visible_assets"] = panel.LastVisibleIndex - panel.FirstVisibleIndex + 1;
            var clock = Stopwatch.StartNew();
            await WaitForGridViewportAsync("密集视口完整显示已有缩略图", 3500);
            smokeTimings["dense_viewport_ms"] = clock.Elapsed.TotalMilliseconds;
            smokeTimings["dense_total_ms"] = density.Elapsed.TotalMilliseconds;
            smokeTimings["dense_container_cache_length"] = panel.CacheLength;
            smokeTimings["dense_container_count"] = panel.Children.Count;
            Check(bitmaps.Count > RecentPosterCapacity, "超过普通缓存上限的可见缩略图同时保留");
            Check(scroll.ScrollableHeight > 36, "密集视口仍有可滚动的素材");
            clock.Restart();
            scroll.ChangeView(null, scroll.ScrollableHeight, null, disableAnimation: true);
            await UntilAsync(() => panel.LastVisibleIndex == collection!.Count - 1, "拖到密集素材网格末尾");
            smokeTimings["dense_jump_layout_ms"] = clock.Elapsed.TotalMilliseconds;
            await WaitForGridViewportAsync("拖动后密集视口仍完整显示缩略图", 3500);
            smokeTimings["dense_viewport_jump_ms"] = clock.Elapsed.TotalMilliseconds;
            smokeTimings["dense_jump_container_count"] = panel.Children.Count;
            if (Option("--smoke-rapid-scroll") == "enabled")
            {
                var pause = Option("--smoke-stalled-poster-reads") == "enabled"
                    ? new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously) : null;
                holdCachedPosterWorkerForSmoke = pause?.Task;
                try
                {
                    scroll.ChangeView(null, scroll.ScrollableHeight * .20, null, disableAnimation: true);
                    await UntilAsync(() => panel.FirstVisibleIndex is > 80 and < 260 &&
                        scheduledPosterRange.First == panel.FirstVisibleIndex &&
                        decodingCachedPosters.Count >= (pause == null ? 1 : cachedPosterLimit),
                        "第一处跳转正在解码本机缩略图");
                    holdCachedPosterWorkerForSmoke = null;
                    var old = cachedPosterReadScope!.Token;
                    var before = panel.LastVisibleIndex;
                    clock.Restart();
                    scroll.ChangeView(null, scroll.ScrollableHeight * .75, null, disableAnimation: true);
                    await UntilAsync(() => panel.FirstVisibleIndex > before, "第二处跳转已换到不重叠的视口");
                    await WaitForGridViewportAsync("连续远跳后新视口完整显示缩略图", 6000);
                    smokeTimings["rapid_jump_ms"] = clock.Elapsed.TotalMilliseconds;
                    Check(old.IsCancellationRequested != smokeKeepStalePosterReads, "远跳正确释放上一视口的解码资源");
                    if (pause != null)
                        Check(cachedPosterDecodesInFlight > decodingCachedPosters.Count,
                            "旧视口的解码仍挂起时，新视口已完整显示缩略图");
                }
                finally
                {
                    holdCachedPosterWorkerForSmoke = null;
                    pause?.TrySetResult();
                }
            }
        }
        finally
        {
            measureDensePosterStages = false;
            SizeGalleryPanel(panel);
            DirectFolderPanel.Visibility = folders;
            scroll.ChangeView(null, AssetContentTop(Gallery), null, disableAnimation: true);
        }
        await WaitForGridViewportAsync("还原网格尺寸后仍显示完整视口");
        await UntilAsync(() => bitmaps.Count <= RecentPosterCapacity, "恢复普通视口后释放多余位图");
    }

    private async Task VerifyAdjacentGridCacheAsync(string path)
    {
        await NavigateAsync(new("folder", path, Sort: "name", Recursive: true));
        await UntilAsync(() => collection?.Count >= 300 && Gallery.ItemsPanelRoot is ItemsWrapGrid &&
            FindGalleryScroller(Gallery) is { ViewportWidth: > 0, ViewportHeight: > 0 }, "相邻视口滚动测试准备完成");
        var panel = (ItemsWrapGrid)Gallery.ItemsPanelRoot!;
        var scroll = FindGalleryScroller(Gallery)!;
        DirectFolderPanel.Visibility = Visibility.Collapsed;
        scroll.ChangeView(null, 0, null, disableAnimation: true);
        panel.ItemWidth = Math.Max(36, Math.Floor(scroll.ViewportWidth / 8) - 2);
        panel.ItemHeight = Math.Max(36, Math.Floor(scroll.ViewportHeight / 7));
        await UntilAsync(() => panel.LastVisibleIndex - panel.FirstVisibleIndex >= 45, "至少 46 张卡片同屏");
        await WaitForGridViewportAsync("首屏缓存图已解码", 5000);

        var source = collection!;
        var (first, paddedLast) = PosterRange();
        var count = panel.LastVisibleIndex - first + 1;
        var width = GalleryPosterWidth();
        var pause = Stopwatch.StartNew();
        await Task.Delay(250);
        smokeTimings["scroll_cache_ready_nearby"] = Enumerable.Range(paddedLast + 1,
            Math.Min(count, source.Count - paddedLast - 1)).Count(index => PosterMatches(source.LoadedAt(index)?.GalleryThumbnail, width));
        smokeTimings["scroll_cache_ready_ms"] = pause.Elapsed.TotalMilliseconds;
        smokeTimings["scroll_cache_visible_count"] = count;

        var clock = Stopwatch.StartNew();
        Check(scroll.ChangeView(null, scroll.VerticalOffset + scroll.ViewportHeight, null, disableAnimation: true),
            "用原生滚动视图进入下一屏");
        await UntilAsync(() => panel.FirstVisibleIndex >= first + count / 2, "新视口进入下一组卡片");
        smokeTimings["scroll_cache_layout_ms"] = clock.Elapsed.TotalMilliseconds;
        await WaitForGridViewportAsync("下一屏缩略图完整显示", 5000);
        smokeTimings["scroll_cache_full_ms"] = clock.Elapsed.TotalMilliseconds;
    }

    private async Task VerifyCachedPosterFollowsRenameAsync(string source)
    {
        await NavigateAsync(new("folder", source, "场景-06", Sort: "name"));
        await WaitForGridViewportAsync("外部整理前使用本机缓存显示整屏");
        var old = collection!.LoadedAt(0)!;
        var previousBitmap = old.Poster;
        async Task<string?> CachedPath(MediaAsset row)
        {
            var paths = await service!.CallAsync("poster-cache", new
            {
                assets = new[] { new { id = row.Id, path = row.Path, size = row.Size, modified = row.Data?["modified"] } }
            });
            return paths[row.Id.ToString()]?.ToString();
        }

        var cached = await CachedPath(old);
        Check(cached != null && File.Exists(cached), "旧素材路径对应一份已生成的本机缓存");
        sourceWatchTimer.Start();
        try
        {
            await UntilAsync(() => sourceWatch != null && watchedScope?.Folder == "场景-06", "开始监听当前素材目录");
            const string newName = "外部改名.jpg";
            File.Move(old.Path, Path.Combine(source, "场景-06", newName));
            await UntilAsync(() => !loading && collection?.LoadedRows.Any(row => row.Id == old.Id && row.Name == newName) == true,
                "索引自动跟随原文件改名");
            var renamed = collection!.LoadedRows.Single(row => row.Id == old.Id);
            Check(await CachedPath(renamed) == cached, "改名后的索引仍命中同一份磁盘缩略图");
            sourceWatchTimer.Stop();
            await UntilAsync(() => !sourceWatchReading, "完成实时改名同步后测试重新扫描");
            var destination = Path.Combine(source, "场景-已整理");
            Directory.Move(Path.Combine(source, "场景-06"), destination);
            await ScanPathAsync(source, "核对退出期间的目录整理");
            await NavigateAsync(new("folder", source, "场景-已整理", Sort: "name"));
            var relocated = collection!.LoadedRows.Single(row => row.Id == old.Id);
            Check(await CachedPath(relocated) == cached, "目录改名后的重扫仍沿用同一份磁盘缓存");
            await SelectPositionsAsync([relocated.Index], relocated.Index, false);
            ActiveView.ScrollIntoView(relocated);
            await UntilAsync(() => selected?.Id == old.Id && selected.Poster?.PixelWidth > 0,
                "重新打开已整理目录后显示原素材");
            Check(ReferenceEquals(selected!.Poster, previousBitmap), "同一文件还可直接复用已解码缩略图");
        }
        finally { sourceWatchTimer.Stop(); }
    }

    private async Task VerifyPosterScaleAndInspectorAsync(string source)
    {
        var originalSize = ThumbnailSlider.Value;
        try
        {
            ThumbnailSlider.Value = ThumbnailSlider.Minimum;
            bitmaps.Clear();
            await NavigateAsync(new("folder", source, "场景-03", Sort: "name"));
            await UntilAsync(() => Gallery.ItemsPanelRoot is ItemsWrapGrid panel &&
                panel.ItemWidth == ThumbnailSlider.Minimum + 12, "小图网格完成布局");
            var row = collection!.LoadedAt(0) ?? throw new InvalidOperationException("小图网格的第一页尚未载入");
            Gallery.ScrollIntoView(row, ScrollIntoViewAlignment.Leading);
            await UntilAsync(() => Gallery.ItemsPanelRoot is ItemsWrapGrid { FirstVisibleIndex: 0 } &&
                row.Poster is { PixelWidth: > 0 }, "准备放大测试的第一张缩略图已在视口内");
            await WaitForGridViewportAsync("小图网格完整显示");
            var compact = row.Poster!;
            var compactWidth = row.GalleryThumbnail!.Width;
            Check(compactWidth == GalleryPosterWidth(), "卡片按当前显示比例解码");
            if (compact is WriteableBitmap nativePoster)
            {
                var bytes = new byte[32];
                nativePoster.PixelBuffer.CopyTo(0, bytes, 0, bytes.Length);
                Check(bytes[3] == byte.MaxValue && bytes.Where((_, index) => index % 4 != 3).Any(value => value > 0),
                    "本机缓存缩略图包含可显示的像素");
                bool UsesPoster(DependencyObject element)
                {
                    if (element is Image image && ReferenceEquals(image.Source, nativePoster)) return true;
                    if (element is Microsoft.UI.Xaml.Shapes.Rectangle { Fill: ImageBrush brush } &&
                        ReferenceEquals(brush.ImageSource, nativePoster)) return true;
                    for (var child = 0; child < VisualTreeHelper.GetChildrenCount(element); child++)
                        if (UsesPoster(VisualTreeHelper.GetChild(element, child))) return true;
                    return false;
                }
                await UntilAsync(() => Gallery.ContainerFromIndex(row.Index) is { } card && UsesPoster(card),
                    "真实素材卡片使用已解码的缩略图");
            }

            await SelectPositionsAsync([row.Index], row.Index, false);
            await UntilAsync(() => PreviewImage.Source is BitmapImage { PixelWidth: >= 1000 },
                "右侧独立显示高清预览");
            var full = PreviewImage.Source;
            Check(ReferenceEquals(row.Poster, compact) && !ReferenceEquals(full, compact),
                "打开高清预览后网格仍复用原小图");

            ThumbnailSlider.Value = ThumbnailSlider.Maximum;
            Check(ReferenceEquals(row.Poster, compact), "放大时先保留现有缩略图");
            await UntilAsync(() => Gallery.ItemsPanelRoot is ItemsWrapGrid panel &&
                panel.ItemWidth == ThumbnailSlider.Maximum + 12 &&
                row.GalleryThumbnail is { } expanded && expanded.Width > compactWidth &&
                PosterMatches(expanded, GalleryPosterWidth()), "放大后可见卡片自动补到更清晰的尺寸");
            Check(ReferenceEquals(full, PreviewImage.Source), "调整网格大小时右侧保留高清预览");
        }
        finally { ThumbnailSlider.Value = originalSize; }
    }

    private async Task VerifyJumpWhilePosterCacheIsBusyAsync()
    {
        await UntilAsync(() => !checkingPosterCache, "等待前一批缩略图查询结束");
        var source = collection!;
        const int destination = 111;
        await source.EnsureAsync(destination);
        var (first, last) = PosterRange();
        var oldRows = Enumerable.Range(first, Math.Min(last + 1, source.Count) - first)
            .Select(source.LoadedAt).OfType<MediaAsset>().ToArray();
        Check(oldRows.Length > 0, "旧视口有可用的缓存条目");
        var nextRows = Enumerable.Range(destination - 5, Math.Min(47, source.Count - destination + 5))
            .Select(source.LoadedAt).OfType<MediaAsset>().ToArray();
        foreach (var row in oldRows.Concat(nextRows))
        {
            // 模拟未附缓存标识的旧服务，继续覆盖原有的批量查询回退。
            row.Data?.Remove("poster_cache_key");
            bitmaps.Remove(row.CacheKey);
            cachedPosterMisses.Remove(row.CacheKey);
            row.ForgetCachedPosterHint();
            row.GalleryThumbnail = null;
        }

        var entered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var resume = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var reads = 0;
        holdPosterCacheForSmoke = () =>
        {
            reads++;
            return entered.TrySetResult() ? resume.Task : Task.CompletedTask;
        };
        var older = FillVisiblePostersAsync();
        try
        {
            await entered.Task.WaitAsync(TimeSpan.FromSeconds(1));
            var clock = Stopwatch.StartNew();
            ActiveView.ScrollIntoView(source.Row(destination), ScrollIntoViewAlignment.Leading);
            await UntilAsync(() => Math.Abs(VisibleIndex - destination) <= 5, "旧批次未完成时跳到其他索引页", 1000);
            await WaitForGridViewportAsync("旧批次未完成时显示新视口的整屏缩略图");
            Check(reads >= 2 && !older.IsCompleted && !resume.Task.IsCompleted,
                "清除目标视口内存缓存后，新视口仍无需等待旧缩略图查询");
            smokeTimings["jump_while_old_cache_waits_ms"] = clock.Elapsed.TotalMilliseconds;
        }
        finally
        {
            resume.TrySetResult();
            holdPosterCacheForSmoke = null;
            await older;
        }
    }

    private async Task VerifyPagePostersDuringBusyLookupsAsync(string path)
    {
        await NavigateAsync(new("folder", path, Sort: "name", Recursive: true));
        await UntilAsync(() => !checkingPosterCache && VisibleIndex < 5, "准备两次连续跳转的测试");
        var source = collection!;
        bitmaps.Clear();
        cachedPosterMisses.Clear();
        foreach (var row in source.LoadedRows)
        {
            if (row.Index < 118) row.Data?.Remove("poster_cache_key");
            row.ForgetCachedPosterHint();
            row.GalleryThumbnail = null;
        }
        var resume = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        holdPosterCacheForSmoke = () => resume.Task;
        try
        {
            _ = FillVisiblePostersAsync();
            await UntilAsync(() => posterCacheReads.Count == 1, "第一批旧视口缓存查询挂起");
            ActiveView.ScrollIntoView(source.Row(81), ScrollIntoViewAlignment.Leading);
            await UntilAsync(() => Math.Abs(VisibleIndex - 81) <= 5 && posterCacheReads.Count == 2,
                "第二批旧视口缓存查询挂起");
            const int samePage = 126;
            Check(source.LoadedAt(samePage) != null, "同页目标已有索引，内存缩略图已清空");
            var clock = Stopwatch.StartNew();
            ActiveView.ScrollIntoView(source.Row(samePage), ScrollIntoViewAlignment.Leading);
            await UntilAsync(() => Math.Abs(VisibleIndex - samePage) <= 5, "两批查询挂起时跳到同一页深处", 1000);
            await WaitForGridViewportAsync("两批查询挂起时，同页目标优先显示整屏缓存缩略图");
            Check(!resume.Task.IsCompleted && posterCacheReads.Count == 2, "同页目标也能在两个旧查询返回前显示");
            smokeTimings["same_page_jump_while_two_cache_reads_wait_ms"] = clock.Elapsed.TotalMilliseconds;

            // 同页深处会预取相邻页，冷跳转选到再下一页。
            const int target = 327;
            Check(source.LoadedAt(target) == null, "目标视口的索引页尚未读取");
            clock.Restart();
            _ = source.EnsureAsync(target - 5);
            ActiveView.ScrollIntoView(source.Row(target), ScrollIntoViewAlignment.Leading);
            await UntilAsync(() => Math.Abs(VisibleIndex - target) <= 5, "连续跳转到没有加载过的索引页", 1000);
            await WaitForGridViewportAsync("两次旧查询挂起时，新索引页直接显示整屏缓存缩略图");
            Check(!resume.Task.IsCompleted && posterCacheReads.Count == 2,
                "新视口按索引页附带的标识读取本机缓存，两个旧查询仍挂起");
            smokeTimings["jump_while_two_cache_reads_wait_ms"] = clock.Elapsed.TotalMilliseconds;
        }
        finally
        {
            resume.TrySetResult();
            holdPosterCacheForSmoke = null;
        }
    }

    private async Task WaitForGridViewportAsync(string stage, int timeout = 1000)
    {
        try
        {
            await UntilAsync(() =>
            {
                var (first, padded) = PosterRange();
                return collection is { } current && first >= 0 && first < current.Count && padded >= first + 4 &&
                    Enumerable.Range(first, Math.Min(padded - 3, current.Count) - first)
                        .All(index => current.LoadedAt(index)?.Poster?.PixelWidth > 0);
            }, stage, timeout);
        }
        catch (TimeoutException error)
        {
            var (first, padded) = PosterRange();
            var rows = collection?.LoadedRows.Where(row => row.Index >= first && row.Index <= padded)
                .Select(row => $"{row.Index}={row.Poster?.PixelWidth ?? -1}").ToArray() ?? [];
            throw new TimeoutException(
                $"{stage} · 目录 {route.Folder} · 共 {collection?.Count} 项 · 视口 {first}–{padded - 4} · " +
                $"已调度 {scheduledPosterRange} · 集合匹配 {scheduledPosterCollection == collection} · " +
                $"载入中 {loading} · 缓存查询 {posterCacheReads.Count} · 资源查询 {posterJobs.Count} · " +
                $"本机队列 {cachedPosterQueue.Count} · 正在解码 {decodingCachedPosters.Count} · " +
                $"缩略图像素 {string.Join(", ", rows)} · 最近解码错误 {lastPosterDecodeFailure ?? "无"}", error);
        }
    }

    private async Task VerifyRestoredGridCacheAsync()
    {
        var path = Roots.Single()["path"]!.ToString();
        await NavigateAsync(new("folder", path, "场景-01", Sort: "name"));
        Check(!Directory.Exists(path), "重启时原素材目录确实离线");
        await WaitForGridViewportAsync("重启后从磁盘缓存显示未打开过的文件夹");
        Check(collection?.Count == 48, "离线仍可从本机索引打开文件夹并显示整屏缩略图");
        await SelectPositionsAsync([0], 0, false);
        await UntilAsync(() => PreviewImage.Source is BitmapImage { PixelWidth: > 0, DecodePixelWidth: 0 },
            "离线重启后右侧预览可复用磁盘小图");
    }

    private async Task RunCoverSmokeAsync()
    {
        var samples = Option("--smoke-samples") ?? throw new ArgumentException("缺少缩略图样本目录");
        await ConnectPathAsync(samples);
        var source = Roots.Single()["path"]!.ToString();
        await NavigateAsync(new("folder", source, Sort: "name"));
        var data = collection!;
        Check(data.Count == 1800, "加载 1,800 张实际图片");

        async Task ScrollToCoverAsync(int index)
        {
            ActiveView.ScrollIntoView(data.Row(index), Microsoft.UI.Xaml.Controls.ScrollIntoViewAlignment.Leading);
            await UntilAsync(() => Math.Abs(VisibleIndex - index) <= 5 &&
                data.LoadedAt(index)?.Poster?.PixelWidth > 0, $"第 {index:N0} 张图片出现在视口");
        }

        await ScrollToCoverAsync(0);
        var first = data.LoadedAt(0)!;
        var firstCover = first.Poster;
        var nextScreen = Enumerable.Range(PosterRange().Last + 1, 8).Select(data.Row).ToArray();
        await UntilAsync(() => nextScreen.All(row => row.Poster?.PixelWidth > 0),
            "滚动前解码下一屏的 8 张缩略图", 3000);
        Check(nextScreen[0].Index > PosterRange().Last, "预读发生在下一屏进入视口之前");
        var diskPaths = await service!.CallAsync("poster-cache", new
        {
            assets = nextScreen.Select(row => new { id = row.Id, path = row.Path, size = row.Size, modified = row.Data?["modified"] })
        });
        Check(diskPaths.AsObject().Count == nextScreen.Length, "下一屏缩略图在滚动前已写入本机磁盘");
        await ScrollToCoverAsync(nextScreen[0].Index);
        Check(nextScreen.All(row => row.Poster?.PixelWidth > 0), "进入下一屏时整批缩略图已就绪");
        var window = PosterRange();
        await ScrollToCoverAsync(CatalogCollection.Chunk - (window.Last - window.First + 2));
        await UntilAsync(() => data.LoadedAt(CatalogCollection.Chunk)?.Poster?.PixelWidth > 0,
            "不进入下一索引页也能预读该页的图片", 3500);
        Check(CatalogCollection.Chunk > PosterRange().Last, "跨页缩略图仍在视口之外");
        await ScrollToCoverAsync(321);
        await UntilAsync(() => thumbnailInterest.Contains(data.Row(321).Id) &&
            !thumbnailInterest.Contains(first.Id), "远距离跳转后，已离开的缩略图不再占用当前视口请求");
        await ScrollToCoverAsync(251);
        var above = data.Row(PosterRange().First - 6);
        await UntilAsync(() => above.Poster?.PixelWidth > 0, "向上滚动改为提前加载上方图片", 3500);
        for (var index = 161; index <= 1601; index += 160)
        {
            await ScrollToCoverAsync(index);
            if (posterJobs.Count > 2) throw new InvalidOperationException("浏览区存在过多并行缩略图任务");
        }
        Check(data.LoadedAt(0) == null, "跳过十段后首屏索引已淘汰");
        smokeTimings["cover_cache_count_before_return"] = bitmaps.Count;
        smokeTimings["cover_cache_mib_before_return"] = bitmaps.PixelBytes / (1024.0 * 1024.0);
        var timer = System.Diagnostics.Stopwatch.StartNew();
        await ScrollToCoverAsync(0);
        smokeTimings["warm_thumbnail_return"] = timer.Elapsed.TotalMilliseconds;
        Check(data.LoadedAt(0) is { } returned && returned != first &&
            ReferenceEquals(returned.Poster, firstCover), "滚回首屏直接复用已解码的缩略图");
        Check(bitmaps.Count <= 192 && data.CachedCount <= 1600, "缩略图与索引缓存保持容量上限");
        var (start, end) = PosterRange();
        var screen = Enumerable.Range(start, Math.Min(16, end - start + 1))
            .Select(data.Row).ToArray();
        await UntilAsync(() => screen.All(row => row.Poster?.PixelWidth > 0), "可见缩略图写入本机缓存");
        var file = screen[0];
        var cachedPaths = await service!.CallAsync("poster-cache", new
        {
            assets = new[]
            {
                new { id = file.Id, path = file.Path, size = file.Size + 1, modified = file.Data?["modified"] }
            }
        });
        Check(cachedPaths.AsObject().Count == 0, "索引变更后不复用旧版本缩略图");
        await UntilAsync(() => !checkingPosterCache && screen.All(row => !posterJobs.Contains(row.CacheKey)),
            "等待已提交的缩略图批次完成");
        foreach (var row in screen)
        {
            bitmaps.Remove(row.CacheKey);
            row.GalleryThumbnail = null;
        }
        cachedPosterMisses.Clear();
        timer.Restart();
        await FillVisiblePostersAsync();
        await UntilAsync(() =>
        {
            if (screen.Any(row => posterJobs.Contains(row.CacheKey)))
                throw new InvalidOperationException("本机缓存命中后仍提交了原文件解码");
            return screen.All(row => row.Poster?.PixelWidth > 0);
        }, "整批磁盘缓存缩略图实际解码完成");
        Check(true, "一批恢复可见磁盘缓存，无需重新生成");
        smokeTimings["disk_thumbnail_viewport_ms"] = timer.Elapsed.TotalMilliseconds;
    }

    private async Task VerifyLargeFolderTreeAsync()
    {
        var source = route.Source;
        var root = folderNodes[(source, "")];
        var initial = "项目-00/分组-00/素材-00";
        Check(FolderTree.SelectedNode == folderNodes[(source, initial)] && collection?.Count == 1,
            "首屏选中深层目录并显示保存位置的素材");
        Check(folderNodes[(source, "项目-02/分组-00")].IsExpanded &&
            folderNodes.ContainsKey((source, "项目-02/分组-00/素材-55")),
            "重启恢复另一条已经展开的分支");
        var collapsed = folderNodes[(source, "项目-03")];
        Check(!collapsed.IsExpanded && collapsed.HasUnrealizedChildren && collapsed.Children.Count == 0,
            "已折叠分支只显示展开按钮，未创建子节点");
        FolderTree.Collapse(folderNodes[(source, "项目-00")]);
        FolderTree.Collapse(folderNodes[(source, "项目-02")]);
        await UntilAsync(() => FolderTree.ContainerFromNode(collapsed) != null, "待展开的侧栏分支已布局");
        FolderTree.Expand(collapsed);
        await UntilAsync(() => folderNodes.TryGetValue((source, "项目-03/分组-00"), out var child) && child.IsExpanded &&
            child.Children.Count == 56, "展开侧栏分支后恢复内部的展开状态");
        collapsed.IsExpanded = false;

        const string target = "项目-11/分组-14/法务素材归档";
        Check(!folderNodes.ContainsKey((source, target)), "导航前远端目录位于尚未展开的分支");
        await NavigateAsync(new("folder", source, target), fetchedSummary: catalog);
        Check(collection?.Count == 1 && ReferenceEquals(root, folderNodes[(source, "")]),
            "同一目录索引版本的直接导航复用原侧栏");
        await UntilAsync(() => folderNodes.TryGetValue((source, target), out var node) && FolderTree.SelectedNode == node,
            "直接导航按需展开并选中原先未加载的目录");
        await NavigateAsync(new("folder", source, initial));
        FolderSearch.Text = "法务素材归档";
        await UntilAsync(() => folderNodes.ContainsKey((source, target)) &&
            FolderSearchNote.Text.Contains("1 个匹配"), "搜索仍遍历尚未展开的完整目录索引");
        Check(route.Folder == initial && collection?.Count == 1, "目录搜索保持当前素材页不变");
        FolderSearch.Text = "";
        await UntilAsync(() => folderNodes.TryGetValue((source, initial), out var node) && FolderTree.SelectedNode == node &&
            FolderSearchNote.Visibility == Visibility.Collapsed, "清除搜索后恢复侧栏选择");
    }

    private async Task SaveSourceStartupSmokeAsync()
    {
        var source = Option("--smoke-samples") ?? throw new ArgumentException("缺少隔离目录");
        await File.WriteAllTextAsync(Path.Combine(source, "A", "待改名.txt"), "启动补查的原文件");
        await ConnectPathAsync(source);
        await NavigateAsync(new("folder", route.Source, "A", Recursive: true));
        Check(collection?.Count == 4, "初次连接索引当前目录与已知子目录");
        var saved = collection!.LoadedRows.Single(item => item.Name == "待改名.txt");
        var root = CurrentRoot!["id"]!.GetValue<long>();
        await service!.ActionAsync("shared-enable", new { root });
        await service.ActionAsync("update", new { id = saved.Id, favorite = true, tags = "关窗前已审核", expected_paths = ExpectedPaths([saved]) });
        await ReloadAsync();
        var current = collection!.LoadedRows.Single(item => item.Id == saved.Id);
        await SelectPositionsAsync([current.Index], current.Index, false);
        TagsBox.Text = "关窗前已审核, 待补充标签";
        await UntilAsync(() => SaveTagsButton.IsEnabled, "关闭应用前留下标签草稿");
        await PersistAsync();
    }

    private async Task VerifySourceStartupSmokeAsync()
    {
        Check(route.Mode == "folder" && route.Folder == "A" && route.Recursive &&
            collection?.Count == 4 && selected?.Name == "待改名.txt" && TagsBox.Text.Contains("待补充标签"),
            "重启先恢复目录、选中素材与未提交的标签草稿");
        var original = collection!.LoadedRows.Single(item => item.Name == "待改名.txt");
        await UntilAsync(() => !loading && collection?.Count == 5 && selected?.Id == original.Id &&
            selected.Name == "退出后改名.txt" &&
            collection.LoadedRows.Any(item => item.Name == "退出后新增.txt") &&
            collection.LoadedRows.All(item => item.Name != "待删除.txt") &&
            collection.LoadedRows.Any(item => item.Id == original.Id && item.Name == "退出后改名.txt" &&
                item.Favorite && item.Tags.Contains("关窗前已审核")),
            "重启补查带回退出期间的改动并保留改名文件的选择、收藏与标签", 15000);
        Check(TagsBox.Text.Contains("待补充标签"), "重启补查确认原素材后，标签草稿随改名迁移");

        var root = CurrentRoot!["id"]!.GetValue<long>();
        var sibling = await service!.CallAsync("items", new { root, folder = "B" });
        var nested = await service.CallAsync("items", new { root, folder = "A/已知子目录" });
        var discovered = await service.CallAsync("items", new { root, folder = "A/新目录" });
        Check(sibling["total"]?.GetValue<int>() == 1 && nested["total"]?.GetValue<int>() == 1 &&
            discovered["total"]?.GetValue<int>() == 1 && route.Recursive,
            "启动只补查当前层与新目录，同时保留含子文件夹的浏览设置");
    }

    private async Task RunSourceRecoverySmokeAsync()
    {
        var source = Option("--smoke-samples") ?? throw new ArgumentException("缺少隔离目录");
        await File.WriteAllTextAsync(Path.Combine(source, "A", "待改名.txt"), "原文件身份核对");
        await ConnectPathAsync(source);
        source = route.Source;
        refreshTimer.Start();
        await NavigateAsync(new("folder", source, "A"));
        await UntilAsync(() => sourceWatch != null && watchedScope?.Folder == "A" &&
            collection?.LoadedRows.Any(item => item.Name == "保留.txt") == true, "打开待恢复的 NAS 目录");
        var tagged = collection!.LoadedRows.Single(item => item.Name == "待改名.txt");
        var root = CurrentRoot!["id"]!.GetValue<long>();
        await service!.ActionAsync("shared-enable", new { root });
        await service.ActionAsync("update", new { id = tagged.Id, favorite = true, tags = "离线前已审核", expected_paths = ExpectedPaths([tagged]) });
        await ReloadAsync();
        var current = collection!.LoadedRows.Single(item => item.Id == tagged.Id);
        await SelectPositionsAsync([current.Index], current.Index, false);
        TagsBox.Text = "离线前已审核, 未保存的补充";
        await UntilAsync(() => drafts.GetValueOrDefault(DraftKey(current))?.Text.Contains("未保存的补充") == true,
            "断线前建立未保存的标签草稿");
        var disconnected = source + "-断线";
        Directory.Move(source, disconnected);
        try
        {
            await UntilAsync(() => CurrentRoot?["available"]?.GetValue<bool>() == false && sourceWatch == null &&
                recoveryRetryAt.Count > 0 && collection?.Count == 3 && selected?.Id == tagged.Id,
                "断线后仍能浏览旧索引并保留选中项", 24000);
            await PersistAsync();
            var workspace = await service!.CallAsync("workspace");
            recoveryRetryAt.Clear();
            RestoreSourceRecovery(workspace);
            Check(recoveryRetryAt.ContainsKey(new(source, "A", false)), "工作区可恢复断线时待补查的目录");
            File.Delete(Path.Combine(disconnected, "A", "待删除.txt"));
            File.Move(Path.Combine(disconnected, "A", "待改名.txt"), Path.Combine(disconnected, "A", "断线改名.txt"));
            await File.WriteAllTextAsync(Path.Combine(disconnected, "A", "断线新增.txt"), "补查直属新增");
            await File.WriteAllTextAsync(Path.Combine(disconnected, "A", "已知子目录", "断线时新增.txt"), "稍后递归核对");
            var addedFolder = Directory.CreateDirectory(Path.Combine(disconnected, "A", "新子目录"));
            await File.WriteAllTextAsync(Path.Combine(addedFolder.FullName, "新子目录内容.txt"), "新子目录随补查入库");
            await File.WriteAllTextAsync(Path.Combine(disconnected, "B", "未查看.txt"), "另一个分支");
        }
        finally
        {
            if (Directory.Exists(disconnected) && !Directory.Exists(source)) Directory.Move(disconnected, source);
        }

        await UntilAsync(() => CurrentRoot?["available"]?.GetValue<bool>() == true && !loading &&
            collection?.Count == 3 && selected?.Id == tagged.Id &&
            collection.LoadedRows.Any(item => item.Name == "断线新增.txt") &&
            !collection.LoadedRows.Any(item => item.Name == "待删除.txt"),
            "重连后自动补回直属新增和删除记录", 24000);
        await UntilAsync(() =>
            selected?.Id == tagged.Id && selected.Name == "断线改名.txt" &&
            selected.Favorite && selected.Tags.Contains("离线前已审核") &&
            TagsBox.Text.Contains("未保存的补充") && chosen.ContainsKey(selected.Path),
            "补查改名后保留选中素材、收藏、已存标签和未保存的草稿");
        var sibling = await service!.CallAsync("items", new { root, folder = "B" });
        var known = await service.CallAsync("items", new { root, folder = "A/已知子目录" });
        var discovered = await service.CallAsync("items", new { root, folder = "A/新子目录" });
        Check(sibling["total"]?.GetValue<int>() == 1 && known["total"]?.GetValue<int>() == 1 &&
            discovered["total"]?.GetValue<int>() == 1, "直属补查保留已有子树与邻居目录，只扫描新发现的子目录");

        await NavigateAsync(CaptureRoute() with { Recursive = true });
        await UntilAsync(() => sourceWatch != null && watchedScope?.Recursive == true, "打开递归浏览以测试通知漏报");
        sourceWatch!.MarkMissed();
        await File.WriteAllTextAsync(Path.Combine(source, "A", "已知子目录", "漏报新增.txt"), "模拟通知中断");
        await UntilAsync(() => collection?.Count == 7 && selected?.Id == tagged.Id &&
            collection.LoadedRows.Any(item => item.Name == "漏报新增.txt") &&
            collection.LoadedRows.Any(item => item.Name == "断线时新增.txt"), "漏报后自动核对当前分支的子目录");

        Directory.Move(source, disconnected);
        try
        {
            await UntilAsync(() => CurrentRoot?["available"]?.GetValue<bool>() == false &&
                recoveryRetryAt.ContainsKey(new(source, "A", true)), "离线时记录整个分支待补查", 24000);
            await NavigateAsync(CaptureRoute() with { Recursive = false });
            TagsBox.Text += ", 离线补写";
            await UntilAsync(() => !route.Recursive && selected?.Id == tagged.Id &&
                drafts.GetValueOrDefault(DraftKey(selected))?.Text.Contains("离线补写") == true,
                "离线时可切换浏览范围并继续写标签草稿");
            await File.WriteAllTextAsync(Path.Combine(disconnected, "A", "已知子目录", "切换范围时新增.txt"), "检查深层索引");
        }
        finally
        {
            if (Directory.Exists(disconnected) && !Directory.Exists(source)) Directory.Move(disconnected, source);
        }
        await UntilAsync(() => CurrentRoot?["available"]?.GetValue<bool>() == true &&
            !recoveryRetryAt.ContainsKey(new(source, "A", true)) && recoveringSource == null &&
            !loading && !route.Recursive && collection?.Count == 3 && selected?.Id == tagged.Id &&
            TagsBox.Text.Contains("离线补写") && SaveTagsButton.IsEnabled,
            "重连完成递归补查，同时保留直属视图、选择和离线草稿", 12000);
        var refreshed = await service.CallAsync("items", new { root, folder = "A/已知子目录" });
        Check(refreshed["total"]?.GetValue<int>() == 4, "切换浏览范围后仍补回深层新增素材");
        await SaveTagsAsync();
        await UntilAsync(() => selected?.Id == tagged.Id && selected.Tags.Contains("离线补写"),
            "重连后将离线草稿保存到原选中的素材");

        const string oldFolder = "A/已知子目录";
        const string movedFolder = "项目已改名/已知子目录";
        await NavigateAsync(new("folder", source, oldFolder));
        await UntilAsync(() => watchedScope?.Folder == oldFolder && sourceWatch != null &&
            collection?.LoadedRows.Any(item => item.Name == "已有素材.txt") == true, "打开待改名上级下的子目录");
        SetFolderPin(new(source, oldFolder), true);
        var retained = collection!.LoadedRows.Single(item => item.Name == "已有素材.txt");
        await SelectPositionsAsync([retained.Index], retained.Index, false);
        Directory.Move(source, disconnected);
        try
        {
            await UntilAsync(() => CurrentRoot?["available"]?.GetValue<bool>() == false && sourceWatch == null &&
                recoveryRetryAt.ContainsKey(new(source, oldFolder, false)), "重连前保留子目录索引", 24000);
            Directory.Move(Path.Combine(disconnected, "A"), Path.Combine(disconnected, "项目已改名"));
        }
        finally
        {
            if (Directory.Exists(disconnected) && !Directory.Exists(source)) Directory.Move(disconnected, source);
        }
        await UntilAsync(() => route.Folder == movedFolder && selected?.Id == retained.Id &&
            selected.Path != retained.Path && folderPins.Contains(new(source, movedFolder)),
            "上级在 NAS 断线时改名，重连后恢复原子目录、选中素材与固定入口", 24000);

        await UntilAsync(() => recoveringSource == null && watchedScope?.Folder == movedFolder && sourceWatch != null,
            "改名后的文件夹开始接收通知");
        TagsBox.Text = "待归档草稿";
        await UntilAsync(() => SaveTagsButton.IsEnabled, "移动到归档前为原素材留下标签草稿");
        const string archivedFolder = "B/已归档的项目/已知子目录";
        Directory.Move(source, disconnected);
        try
        {
            await UntilAsync(() => CurrentRoot?["available"]?.GetValue<bool>() == false && sourceWatch == null &&
                recoveryRetryAt.ContainsKey(new(source, movedFolder, false)), "断线后记录待恢复的原目录", 24000);
            Directory.Move(Path.Combine(disconnected, "项目已改名"), Path.Combine(disconnected, "B", "已归档的项目"));
        }
        finally
        {
            if (Directory.Exists(disconnected) && !Directory.Exists(source)) Directory.Move(disconnected, source);
        }
        await UntilAsync(() => route.Folder == archivedFolder && selected?.Id == retained.Id &&
            TagsBox.Text == "待归档草稿" && folderPins.Contains(new(source, archivedFolder)),
            "离线移入已有归档目录后恢复浏览位置、素材选择、草稿和固定入口", 24000);
    }

    private async Task RunSourceWatchSmokeAsync()
    {
        var source = Option("--smoke-samples") ?? throw new ArgumentException("缺少隔离目录");
        Directory.CreateDirectory(Path.Combine(source, "B", "另一个项目", "已固定"));
        await ConnectPathAsync(source);
        source = route.Source;
        refreshTimer.Start();
        var opened = new BrowseRoute("folder", route.Source, "A");
        await NavigateAsync(opened);
        await UntilAsync(() => sourceWatch != null && watchedScope is { Folder: "A", Recursive: false }, "监听当前直属目录");
        await SelectPositionsAsync([0], 0, false);
        var original = selected?.Path ?? throw new InvalidOperationException("未选中基准文件");
        var added = Path.Combine(source, "A", "新文件.txt");
        await File.WriteAllTextAsync(Path.Combine(source, "B", "未监视.txt"), "其他目录");
        await File.WriteAllTextAsync(added, "外部新增");
        await UntilAsync(() => collection?.Count == 2 && !loading && selected?.Path == original, "外部新增自动更新并保留选择");
        var renamed = Path.Combine(source, "A", "已改名.txt");
        var rootId = CurrentRoot!["id"]!.GetValue<long>();
        var target = collection!.LoadedRows.Single(item => item.Name == "新文件.txt");
        await SelectPositionsAsync([target.Index], target.Index, false);
        await service!.ActionAsync("shared-enable", new { root = rootId });
        await service.ActionAsync("update", new { id = target.Id, favorite = true, tags = "共享定位", expected_paths = ExpectedPaths([target]) });
        await ReloadAsync();
        TagsBox.Text = "共享定位, 尚未保存";
        await UntilAsync(() => selected?.Id == target.Id && drafts.GetValueOrDefault(DraftKey(selected))?.Text.Contains("尚未保存") == true,
            "重命名前保留标签草稿");
        File.Move(added, renamed);
        await UntilAsync(() => selected?.Id == target.Id && selected.Name == "已改名.txt" &&
            selected.Favorite && selected.Tags.Contains("共享定位") && TagsBox.Text.Contains("尚未保存") &&
            chosen.ContainsKey(selected.Path), "外部改名后保留本机收藏、选中状态和未保存的标签");
        await using var peer = new LibraryService(Path.Combine(Option("--data-dir")!, "peer-index"));
        await peer.Ready;
        async Task ScanPeerAsync()
        {
            var scan = await peer.ActionAsync("scan-start", new { path = source });
            while (scan["running"]?.GetValue<bool>() == true)
            {
                await Task.Delay(70);
                scan = await peer.CallAsync("scan_status", new { id = scan["id"]!.ToString() });
            }
        }
        async Task WaitForPeerTagsAsync(string name, string[] expected)
        {
            var elapsed = Stopwatch.StartNew();
            while (true)
            {
                await peer.ActionAsync("sync-tags", new { tags_only = true });
                var rows = await peer.CallAsync("items", new { recursive = 1, search = name });
                var item = rows["files"]!.AsArray().SingleOrDefault();
                if (item != null && SplitTags(item["tags"]!.ToString()).ToHashSet(StringComparer.Ordinal).SetEquals(expected)) break;
                if (elapsed.ElapsedMilliseconds > 12000) throw new TimeoutException("外部改名的共享标签到达另一份索引");
                await Task.Delay(100);
            }
        }
        await ScanPeerAsync();
        await WaitForPeerTagsAsync("已改名", ["共享定位"]);
        Check(true, "从原生文件操作跟随改名，共享标签到达另一份索引");
        var sibling = await service!.CallAsync("items", new { root = rootId, folder = "B" });
        Check(sibling["total"]?.GetValue<int>() == 1, "浏览 A 时未扫描旁边的 B");

        var stable = collection!.LoadedRows.Single(item => item.Path == original);
        await SelectPositionsAsync([stable.Index], stable.Index, false);
        await NavigateAsync(CaptureRoute() with { Recursive = true });
        await UntilAsync(() => sourceWatch != null && watchedScope is { Folder: "A", Recursive: true }, "监听已打开的子目录范围");
        var moved = Path.Combine(source, "A", "移入项目");
        Directory.Move(Path.Combine(source, "B", "待移入"), moved);
        await UntilAsync(() => collection?.Count == 3 &&
            collection.LoadedRows.Any(item => item.Name == "深层样片.txt"), "移入文件夹时只新增该子树");
        var child = collection!.LoadedRows.Single(item => item.Name == "深层样片.txt");
        await SelectPositionsAsync([child.Index], child.Index, false);
        TagsBox.Text = "共享深层";
        await UntilAsync(() => SaveTagsButton.IsEnabled, "深层素材可编辑标签");
        await SaveTagsAsync();
        await ScanPeerAsync();
        await WaitForPeerTagsAsync("深层样片", ["共享深层"]);
        var peerChildren = await peer.CallAsync("items", new { recursive = 1, search = "深层样片" });
        var peerChild = peerChildren["files"]!.AsArray().Single()!;
        var peerId = peerChild["id"]!.GetValue<long>();
        var peerPath = peerChild["path"]!.ToString();
        TagsBox.Text = "共享深层, 未保存的项目标签";
        await UntilAsync(() => SaveTagsButton.IsEnabled, "目录改名前录入未保存的标签");
        var renamedFolder = Path.Combine(source, "A", "项目改名");
        Directory.Move(moved, renamedFolder);
        var blockedStaleSave = false;
        try
        {
            await peer.ActionAsync("update", new
            {
                id = peerId, tags = "共享深层, 旧索引提交", base_tags = "共享深层",
                expected_paths = new Dictionary<long, string> { [peerId] = peerPath }
            });
        }
        catch (ServiceException error) when (error.Message.Contains("原文件已移动")) { blockedStaleSave = true; }
        Check(blockedStaleSave, "同事改名目录后旧索引保存被拦截");
        await UntilAsync(() => selected?.Id == child.Id && selected.Path.StartsWith(renamedFolder, StringComparison.OrdinalIgnoreCase) &&
            selected.Tags.Contains("共享深层") && TagsBox.Text.Contains("未保存的项目标签"),
            "子目录改名后保留同一素材、已存标签和草稿");
        await SaveTagsAsync();
        await ScanPeerAsync();
        await WaitForPeerTagsAsync("深层样片", ["共享深层", "未保存的项目标签"]);
        Check(true, "目录改名后草稿保存到新位置并同步给另一份索引");
        stable = collection!.LoadedRows.Single(item => item.Path == original);
        await SelectPositionsAsync([stable.Index], stable.Index, false);
        File.Delete(renamed);
        Directory.Move(renamedFolder, Path.Combine(source, "B", "移出项目"));
        await UntilAsync(() => collection?.Count == 1 && selected?.Path == original &&
            (DirectFolders.ItemsSource is not FolderEntry[] cards || cards.All(folder => folder.Name != "项目改名")),
            "删除和移出自动更新网格与目录树");
        await VerifyNavigationFollowsFolderRenameAsync(source);
    }

    private async Task VerifyNavigationFollowsFolderRenameAsync(string source)
    {
        const string oldFolder = "A/当前项目";
        const string newFolder = "A/新项目";
        const string nestedFolder = "/深层";
        var fixture = Path.Combine(source, "A", "当前项目", "深层");
        Directory.CreateDirectory(fixture);
        await File.WriteAllTextAsync(Path.Combine(fixture, "跟随素材.txt"), "跟随目录路径");
        await UntilAsync(() => collection?.Count == 2, "索引新建项目子目录");

        var parent = new BrowseRoute("folder", source, oldFolder);
        await NavigateAsync(parent);
        var cards = (FolderEntry[])DirectFolders.ItemsSource;
        SelectFolderCard(cards.Single(folder => folder.Folder == oldFolder + nestedFolder));
        SetFolderPin(new(source, oldFolder), true);
        expanded.Add(FolderKey(parent));
        var smart = await AddSmartFolderAsync("待审项目",
            new("folder", source, oldFolder + nestedFolder, Search: "跟随"));
        await UntilAsync(() => sourceWatch != null && watchedScope?.Folder == oldFolder + nestedFolder &&
            collection?.LoadedRows.Any(item => item.Name == "跟随素材.txt") == true, "在深层目录打开智能筛选");
        await SelectPositionsAsync([0], 0, false);
        var id = selected?.Id ?? throw new InvalidOperationException("未选中深层素材");

        Directory.Move(Path.Combine(source, "A", "当前项目"), Path.Combine(source, "A", "新项目"));
        await UntilAsync(() => route.Folder == newFolder + nestedFolder && !loading &&
            selected?.Id == id && ActiveSmartFolder?.Id == smart.Id && route.Search == "跟随",
            "上级目录改名后保留当前目录、智能筛选与选中素材");
        Check(PinnedFolders.ItemsSource is PinnedFolderRow[] pins &&
            pins.Any(pin => pin.Pin.Folder == newFolder && pin.CanOpen) &&
            expanded.Contains(FolderKey(parent with { Folder = newFolder })),
            "固定入口和展开位置跟随改名");
        await NavigateAsync(history.Travel(-1)!, travel: true);
        Check(route.Folder == newFolder && selectedFolder?.Folder == newFolder + nestedFolder, "后退恢复新路径与原子目录选择");
        await NavigateAsync(history.Travel(1)!, travel: true);
        await PersistAsync();
        var workspace = await service!.CallAsync("workspace");
        Check(route.Folder == newFolder + nestedFolder && route.SmartFolderId == smart.Id &&
            workspace["route"]!["Folder"]!.ToString() == newFolder + nestedFolder &&
            workspace["pinned_folders"]!.AsArray().Any(pin => pin?["Folder"]?.ToString() == newFolder) &&
            workspace["smart_folders"]!.AsArray().Any(folder => folder?["Rule"]?["Folder"]?.ToString() == newFolder + nestedFolder),
            "前进恢复智能筛选并把新路径写入工作区");

        await UntilAsync(() => sourceWatch != null && watchedScope?.Folder == newFolder + nestedFolder,
            "继续浏览已改名的项目");
        SetFolderPin(new(source, "B/另一个项目/已固定"), true);
        var background = new SmartFolder(Guid.NewGuid(), "另一个项目", new("folder", source, "B/另一个项目", Search: "备用"));
        smartFolders.Add(background);
        RefreshSmartFolders();
        Directory.Move(Path.Combine(source, "B", "另一个项目"), Path.Combine(source, "B", "后台改名"));
        await UntilAsync(() => PinnedFolders.ItemsSource is PinnedFolderRow[] updated &&
            updated.Any(pin => pin.Pin.Folder == "B/后台改名/已固定" && pin.CanOpen) &&
            smartFolders.Any(folder => folder.Id == background.Id && folder.Rule.Folder == "B/后台改名") &&
            route.Folder == newFolder + nestedFolder, "未打开的固定目录与智能规则也跟随改名");
    }

    private static void PressDialogButton(ContentDialog dialog, string text)
    {
        var peer = new Microsoft.UI.Xaml.Automation.Peers.ButtonAutomationPeer(FindDialogButton(dialog, text)!);
        var invoke = (Microsoft.UI.Xaml.Automation.Provider.IInvokeProvider)peer.GetPattern(
            Microsoft.UI.Xaml.Automation.Peers.PatternInterface.Invoke);
        invoke.Invoke();
    }

    private async Task VerifySettingsAsync(bool reopen)
    {
        if (reopen)
        {
            Check(route.Mode == "folder" && route.Source == Option("--smoke-samples") && route.Folder.Length == 0,
                "关闭恢复后，重启打开同一素材库根目录");
            Check(!restoreWorkspace && !backgroundThumbnails && ListModeButton.IsChecked == true &&
                cardFields["size"] && folderSort == "count-desc" && thumbnailSize == 180 && organizerCallLimit == 0 &&
                !organizerShare && organizerEndpoint == "http://127.0.0.1:9/v1/chat/completions",
                "重启恢复浏览、缓存与 AI 默认设置");
            var status = await service!.CallAsync("catalog");
            Check(status["thumbnail_cache"]?["phase"]?.ToString() == "disabled", "重启后后台缩略图维持暂停");
            return;
        }
        await ConnectPathAsync(Option("--smoke-samples")!);
        await NavigateAsync(new("folder", route.Source, "nested", Recursive: true));
        Check(route.Folder == "nested", "设置前打开测试子目录");

        async Task<ContentDialog> Open()
        {
            ShowSettings(this, new RoutedEventArgs());
            await UntilAsync(() => settingsDialog is { IsLoaded: true } opened && FindDialogButton(opened, "保存设置") != null,
                "原生设置可操作");
            return settingsDialog!;
        }

        static StackPanel Page(TabView tabs, int index)
        {
            tabs.SelectedIndex = index;
            return (StackPanel)((ScrollViewer)((TabViewItem)tabs.TabItems[index]).Content).Content;
        }

        var first = await Open();
        var tabs = (TabView)((StackPanel)first.Content).Children[0];
        Check(tabs.TabItems.Count == 6, "设置包含六个分类");
        Page(tabs, 0).Children.OfType<CheckBox>().Single().IsChecked = false;
        PressDialogButton(first, "取消");
        await UntilAsync(() => settingsDialog == null, "取消设置");
        Check(restoreWorkspace, "取消后保留原设置");

        var dialog = await Open();
        var body = (StackPanel)dialog.Content;
        tabs = (TabView)body.Children[0];
        Page(tabs, 0).Children.OfType<CheckBox>().Single().IsChecked = false;
        var browse = Page(tabs, 1);
        var choices = browse.Children.OfType<ComboBox>().ToArray();
        choices[0].SelectedIndex = 1;
        choices[1].SelectedIndex = 2;
        browse.Children.OfType<Slider>().Single().Value = 180;
        browse.Children.OfType<CheckBox>().Single(box => Equals(box.Content, "文件大小")).IsChecked = true;
        Page(tabs, 2).Children.OfType<CheckBox>().First().IsChecked = false;
        var ai = Page(tabs, 4);
        var inputs = ai.Children.OfType<TextBox>().ToArray();
        inputs[0].Text = "invalid";
        PressDialogButton(dialog, "保存设置");
        await UntilAsync(() => ((InfoBar)body.Children[1]).IsOpen, "无效 AI 地址当场提示");
        Check(restoreWorkspace && backgroundThumbnails, "校验失败后保留整页设置");
        inputs[0].Text = "http://127.0.0.1:9";
        inputs[1].Text = "fixture";
        ai.Children.OfType<NumberBox>().Single().Value = 0;
        ai.Children.OfType<CheckBox>().Single().IsChecked = false;
        PressDialogButton(dialog, "保存设置");
        await UntilAsync(() => settingsDialog == null, "成功保存设置");
        Check(route.Folder == "nested" && ListModeButton.IsChecked == true && !backgroundThumbnails,
            "设置即时生效并保留当前浏览目录");
    }

    private async Task VerifyOrganizerAsync(bool teamReuse)
    {
        await ConnectPathAsync(Option("--smoke-samples")!);
        await NavigateAsync(new("folder", route.Source, Sort: "name"));
        Check(collection?.Count == 3, "隔离素材库索引三张测试图");
        await SelectPositionsAsync([0, 1, 2], 0, false);
        foreach (var row in chosen.Values.ToArray())
            await service!.CallAsync("poster", new { id = row.Id, path = row.Path, grid = true });
        Check(OrganizeButton.Visibility == Visibility.Visible && OrganizeButton.IsEnabled, "选中图片后可打开 AI 整理");

        async Task<ContentDialog> Phase(string title, string action)
        {
            await UntilAsync(() => organizerDialog is { IsLoaded: true } dialog && Equals(dialog.Title, title) &&
                FindDialogButton(dialog, action) != null, "进入" + title);
            return organizerDialog!;
        }

        static void Press(ContentDialog dialog, string text) => PressDialogButton(dialog, text);

        var interaction = OrganizeAssetsAsync();
        var config = await Phase("AI 整理", "预估调用量");
        var fields = ((StackPanel)config.Content).Children;
        var entries = fields.OfType<TextBox>().ToArray();
        entries[0].Text = Option("--smoke-provider")!;
        entries[1].Text = "fixture";
        fields.OfType<PasswordBox>().Single().Password = teamReuse ? "" : "fixture-token";
        fields.OfType<NumberBox>().Single().Value = teamReuse ? 0 : 1;
        Check(fields.OfType<CheckBox>().Single().IsChecked == true, "可在配置中启用团队建议复用");
        await UntilAsync(() => config.IsPrimaryButtonEnabled, "填写隔离接口参数");
        Press(config, "预估调用量");
        if (teamReuse)
        {
            var peerConfirmation = await Phase("确认识别预算", "查看缓存建议");
            Check(((StackPanel)peerConfirmation.Content).Children.OfType<TextBlock>()
                .Any(item => item.Text.Contains("2 项可复用团队识别")),
                "第二份独立索引预估已识别两份重复素材");
            Press(peerConfirmation, "查看缓存建议");
            var peerReview = await Phase("审核标签建议", "关闭");
            Check(((StackPanel)peerReview.Content).Children.OfType<TextBlock>()
                .Any(item => item.Text.Contains("已调用 0 次")), "第二个 Windows 客户端零调用进入审核");
            Press(peerReview, "关闭");
            await interaction;
            return;
        }
        var confirmation = await Phase("确认识别预算", "开始识别");
        Check(((StackPanel)confirmation.Content).Children.OfType<TextBlock>().Any(item => item.Text.Contains("最多调用 1 次")),
            "原生界面确认本批模型调用上限");
        Press(confirmation, "开始识别");
        var review = await Phase("审核标签建议", "应用所选");
        var list = ((StackPanel)review.Content).Children.OfType<ListView>().Single();
        var suggestions = list.ItemsSource as TagSuggestion[];
        Check(suggestions is { Length: 4 } && !review.IsPrimaryButtonEnabled && chosen.Values.All(item => item.Tags.Length == 0),
            "识别结果先审核，重复封面复用同一份建议");
        list.SelectedItems.Add(suggestions!.Single(item => item.Id == selected!.Id && item.Tag == "风景"));
        await UntilAsync(() => review.IsPrimaryButtonEnabled, "勾选一条标签建议");
        Press(review, "应用所选");
        await interaction;
        Check(chosen.Values.Count(item => item.Tags == "风景") == 1 &&
            chosen.Values.Count(item => item.Tags.Length == 0) == 2, "只提交审核通过的单条标签");
        await PersistAsync();
        var workspace = await service!.CallAsync("workspace");
        Check(!workspace.ToJsonString().Contains("fixture-token") && workspace["organizer_model"]?.GetValue<string>() == "fixture",
            "保存模型和预算偏好，密钥不写入工作区");

        var reuse = OrganizeAssetsAsync();
        config = await Phase("AI 整理", "预估调用量");
        fields = ((StackPanel)config.Content).Children;
        Check(fields.OfType<PasswordBox>().Single().Password.Length == 0, "下一批密钥输入为空");
        fields.OfType<NumberBox>().Single().Value = 0;
        Press(config, "预估调用量");
        confirmation = await Phase("确认识别预算", "查看缓存建议");
        Press(confirmation, "查看缓存建议");
        review = await Phase("审核标签建议", "关闭");
        Check(((StackPanel)review.Content).Children.OfType<TextBlock>().Any(item => item.Text.Contains("已调用 0 次")),
            "预算为零时直接复用本机识别结果");
        Press(review, "关闭");
        await reuse;
    }

    private async Task VerifyScrollingDuringAnalysisAsync(string report)
    {
        await ConnectPathAsync(Option("--smoke-samples")!);
        await NavigateAsync(new("folder", route.Source, Sort: "name", Recursive: true));
        var original = collection!;
        await UntilAsync(() => FindGalleryScroller(Gallery) is { ScrollableHeight: > 0 }, "图库可纵向滚动");
        var scroll = FindGalleryScroller(Gallery)!;
        var ringCount = 0;
        var monitor = LoadingRing.RegisterPropertyChangedCallback(ProgressRing.IsActiveProperty,
            (_, _) => { if (LoadingRing.IsActive) ringCount++; });
        var metadataRevision = catalog!["browse_revisions"]!["visual"]!.ToString();
        try
        {
            for (var step = 0; step < 8; step++)
            {
                File.WriteAllText(report + ".request", step.ToString());
                await UntilAsync(() => File.Exists(report + ".done") && File.ReadAllText(report + ".done") == step.ToString(),
                    $"写入第 {step + 1} 批后台分析数据");
                var count = original.Count;
                var requested = count * (step < 4 ? step + 1 : 7 - step) / 5;
                var previous = VisibleIndex;
                scroll.ChangeView(null, scroll.ScrollableHeight * requested / count, null, true);
                await UntilAsync(() => VisibleIndex >= 0 && (VisibleIndex != previous ||
                    Math.Abs(scroll.VerticalOffset - scroll.ScrollableHeight * requested / count) <= 2),
                    $"上下滚动第 {step + 1} 次");
                await original.EnsureAsync(Math.Max(0, VisibleIndex));
                await CheckCatalogAsync();
                Check(ReferenceEquals(original, collection) && original.LoadedAt(Math.Max(0, VisibleIndex)) != null,
                    $"第 {step + 1} 次滚动保留列表并填充视口");
            }
            Check(ringCount == 0 && metadataRevision != catalog["browse_revisions"]!["visual"]!.ToString(),
                "收到颜色和尺寸变化，普通列表无转圈");

            var asset = original.LoadedAt(Math.Max(0, VisibleIndex))!;
            await service!.ActionAsync("rating", new { ids = new[] { asset.Id }, rating = 4 });
            lastAssetScroll = Environment.TickCount64;
            await CheckCatalogAsync();
            Check(ReferenceEquals(original, collection), "真正的目录变化在滚动时延后刷新");
            await UntilAsync(() => !loading && !ReferenceEquals(original, collection), "滚动结束后同步目录变化");
            Check(ringCount == 0 && collection!.LoadedRows.Any(row => row.Id == asset.Id && row.Rating == 4),
                "停止滚动后显示新评分且无转圈");
        }
        finally { LoadingRing.UnregisterPropertyChangedCallback(ProgressRing.IsActiveProperty, monitor); }
    }

    private static IEnumerable<T> Controls<T>(DependencyObject parent) where T : DependencyObject
    {
        if (parent is T item) yield return item;
        for (var index = 0; index < VisualTreeHelper.GetChildrenCount(parent); index++)
            foreach (var child in Controls<T>(VisualTreeHelper.GetChild(parent, index))) yield return child;
    }

    private static void PressAssistantButton(Button button)
    {
        var peer = new Microsoft.UI.Xaml.Automation.Peers.ButtonAutomationPeer(button);
        var provider = (Microsoft.UI.Xaml.Automation.Provider.IInvokeProvider)peer.GetPattern(
            Microsoft.UI.Xaml.Automation.Peers.PatternInterface.Invoke);
        provider.Invoke();
    }

    private async Task VerifyAssistantAsync(string mode)
    {
        var reopen = mode == "assistant-reopen";
        var monitor = mode == "assistant-progress";
        if (!reopen && mode != "assistant-templates-reopen") await ConnectPathAsync(Option("--smoke-samples")!);
        OnAIAssistant(this, new RoutedEventArgs());
        await UntilAsync(() => assistantWindow?.Content is FrameworkElement { IsLoaded: true }, "打开真实的 AI 助手窗口");
        var assistant = assistantWindow!;
        var root = (FrameworkElement)assistant.Content;
        static void Press(Button button) => PressAssistantButton(button);
        if (mode == "assistant-history")
        {
            var composerField = Controls<TextBox>(root).Single(field => field.AcceptsReturn);
            await UntilAsync(() => composerField.Text == "当前对话中的草稿" && FindDialogButton(root, "搜索对话") != null,
                "加载当前对话草稿和搜索入口");
            composerField.Text = "刚写的草稿";
            Press(FindDialogButton(root, "搜索对话")!);
            IEnumerable<FrameworkElement> SearchPopups() => VisualTreeHelper.GetOpenPopupsForXamlRoot(root.XamlRoot)
                .Select(popup => popup.Child).OfType<FrameworkElement>();
            TextBox? Query() => SearchPopups().SelectMany(popup => Controls<TextBox>(popup))
                .FirstOrDefault(field => Equals(field.Header, "关键词"));
            Button? OpenHit() => SearchPopups().Select(popup => FindDialogButton(popup, "打开"))
                .FirstOrDefault(button => button != null);
            await UntilAsync(() => Query() != null, "打开原生对话搜索");
            Query()!.Text = "C4080";
            await UntilAsync(() => OpenHit() != null && SearchPopups().SelectMany(popup => Controls<TextBlock>(popup))
                .Any(text => text.Text == "外拍归档 · 助手回复"), "匹配另一个对话的历史回复");
            Press(OpenHit()!);
            const string original = "最早的识别记录";
            await UntilAsync(() => Controls<TextBlock>(root).Any(text => text.Text == original), "打开包含命中项的历史消息页");
            var timeline = Controls<ScrollViewer>(root).First(view => view.Content is StackPanel panel &&
                panel.Children.OfType<Border>().Any());
            TextBlock? MatchedMessage() => Controls<TextBlock>(timeline).FirstOrDefault(text => text.Text == original);
            await UntilAsync(() =>
            {
                if (MatchedMessage() is not { IsLoaded: true } message) return false;
                var y = message.TransformToVisual(timeline).TransformPoint(new Windows.Foundation.Point(0, 0)).Y;
                return y >= 0 && y < timeline.ActualHeight;
            }, "打开后滚动到历史命中的那条消息");
            Check(composerField.Text == "外拍草稿", "打开搜索结果时恢复对应对话的草稿");
            var oldDraft = await service!.CallAsync("assistant-state", new { conversation = "default" });
            Check(oldDraft["conversation"]!["draft"]?.ToString() == "刚写的草稿", "跨对话跳转保存原先的草稿");
            await UntilAsync(() => FindDialogButton(root, "加载更新消息") != null, "历史位置可以继续阅读更新的消息");
            Press(FindDialogButton(root, "加载更新消息")!);
            await UntilAsync(() => Controls<TextBlock>(timeline).Any(text => text.Text == "后续任务 030"), "历史消息向后连续分页");
            Press(FindDialogButton(root, "回到最新")!);
            await UntilAsync(() => Controls<TextBlock>(timeline).Any(text => text.Text == "后续任务 075") && MatchedMessage() == null,
                "返回对话最近消息");
            assistant.Close();
            return;
        }
        if (mode is "assistant-templates" or "assistant-templates-reopen")
        {
            bool returning = mode == "assistant-templates-reopen";
            var input = Controls<TextBox>(root).Single(field => field.AcceptsReturn);
            var range = Controls<ComboBox>(root).Single(box => box.Items.OfType<string>().Contains("所选素材"));
            await UntilAsync(() => FindDialogButton(root, "任务模板") != null, "等待对话草稿初始化");
            if (returning)
                await UntilAsync(() => input.Text == "/查找 澄碧湖" && Equals(range.SelectedItem, "当前素材库"), "重启恢复模板载入后的草稿和范围");
            else
            {
                input.Text = "澄碧湖";
                await UntilAsync(() => FindDialogButton(root, "本机查找") != null, "输入后可以本机查找");
                Press(FindDialogButton(root, "本机查找")!);
                await UntilAsync(() => FindDialogButton(root, "存为模板") != null, "从历史消息打开模板编辑");
            }
            var open = returning ? "任务模板" : "存为模板";
            await UntilAsync(() => FindDialogButton(root, open) != null, "任务模板入口可用");
            Press(FindDialogButton(root, open)!);
            IEnumerable<FrameworkElement> Popups() => VisualTreeHelper.GetOpenPopupsForXamlRoot(root.XamlRoot)
                .Select(popup => popup.Child).OfType<FrameworkElement>();
            Button? TemplateButton(string title) =>
                Popups().Select(element => FindDialogButton(element, title)).FirstOrDefault(button => button != null);
            IEnumerable<T> Fields<T>() where T : DependencyObject => Popups().SelectMany(element => Controls<T>(element));
            await UntilAsync(() => Fields<TextBox>().Any(field => Equals(field.Header, "模板名称")), "模板编辑器加载完成");
            var titleField = Fields<TextBox>().First(field => Equals(field.Header, "模板名称"));
            var instructionField = Fields<TextBox>().First(field => Equals(field.Header, "任务指令"));
            if (returning)
            {
                var saved = Fields<ComboBox>().First(box => Equals(box.Header, "已保存模板"));
                saved.SelectedIndex = 0;
                Check(titleField.Text == "夜景检索", "重启后可选择已保存模板");
                instructionField.Text = "夜景";
            }
            else
            {
                Check(instructionField.Text == "澄碧湖" && Fields<CheckBox>().Any(box => box.IsChecked == true),
                    "历史消息带入本机任务方式和指令");
                titleField.Text = "夜景检索";
                var selectedScope = Fields<ComboBox>().First(box => Equals(box.Header, "素材范围"));
                selectedScope.SelectedIndex = selectedScope.Items.OfType<string>().ToList().IndexOf("当前素材库");
            }
            await UntilAsync(() => TemplateButton("保存模板") != null, "模板可保存");
            Press(TemplateButton("保存模板")!);
            await UntilAsync(() => Fields<TextBlock>().Any(text => text.Text == "模板已保存"), "模板保存完成");
            var use = returning ? "替换输入框内容" : "填入输入框";
            Press(TemplateButton(use)!);
            await UntilAsync(() => input.Text == (returning ? "/查找 夜景" : "/查找 澄碧湖") && Equals(range.SelectedItem, "当前素材库"),
                "模板按保存的执行方式和范围填入输入框");
            if (returning)
            {
                await UntilAsync(() => FindDialogButton(root, "发送") != null, "可发送载入的模板");
                Press(FindDialogButton(root, "发送")!);
                await UntilAsync(() => FindDialogButton(root, "查看 1 项匹配素材") != null, "模板按当前素材库查找");
                var templateState = await service!.CallAsync("assistant-state");
                var last = templateState["turns"]!.AsArray().Last()!;
                Check(last["calls"]!.GetValue<int>() == 0 && last["scope_mode"]?.ToString() == "library", "重用仍走本机执行且使用当前库");
            }
            assistant.Close();
            return;
        }
        if (mode == "assistant-duplicates")
        {
            await UntilAsync(() => FindDialogButton(root, "本机查重") != null, "无需模型配置即可本机查重");
            Press(FindDialogButton(root, "本机查重")!);
            await UntilAsync(() => FindDialogButton(root, "查看 1 组重复素材") != null, "助手显示一组完全重复的素材");
            var history = await service!.CallAsync("assistant-state");
            var recent = history["turns"]![0]!;
            Check(recent["calls"]!.GetValue<int>() == 0 && recent["results"]![0]!["count"]!.GetValue<int>() == 2,
                "查重无需模型调用且只匹配两项");
            Press(FindDialogButton(root, "查看 1 组重复素材")!);
            await UntilAsync(() => !loading && ScopeTitle.Text == "重复素材" && collection?.Count == 2,
                "在原生网格打开重复素材");
            Check(collection!.LoadedRows.All(row => row.DuplicateGroup == "重复组 1"), "素材卡片显示所属重复组");
            assistant.Close();
            return;
        }
        if (mode == "assistant-transcript")
        {
            await UntilAsync(() => FindDialogButton(root, "任务模板") != null, "对话草稿载入");
            Controls<TextBox>(root).Single(field => field.AcceptsReturn).Text = "澄碧湖";
            await UntilAsync(() => FindDialogButton(root, "查台词") != null, "可以检索当前范围的字幕");
            Press(FindDialogButton(root, "查台词")!);
            const string resultTitle = "查看 1 个台词片段";
            await UntilAsync(() => FindDialogButton(root, resultTitle) != null, "显示本机字幕结果");
            var transcriptState = await service!.CallAsync("assistant-state");
            Check(transcriptState["turns"]![0]!["calls"]!.GetValue<int>() == 0, "本机查台词无需调用模型");
            Press(FindDialogButton(root, resultTitle)!);
            IEnumerable<FrameworkElement> Popups() => VisualTreeHelper.GetOpenPopupsForXamlRoot(root.XamlRoot)
                .Select(popup => popup.Child).OfType<FrameworkElement>();
            ListView? Clips() => Popups().SelectMany(element => Controls<ListView>(element))
                .FirstOrDefault(list => list.Items.Count == 1);
            Button? PlayClip() => Popups().Select(element => FindDialogButton(element, "播放片段"))
                .FirstOrDefault(button => button != null);
            await UntilAsync(() => Clips() != null, "原生窗口列出片段");
            Clips()!.SelectedIndex = 0;
            await UntilAsync(() => PlayClip() != null, "选择片段后可播放");
            Press(PlayClip()!);
            await UntilAsync(() => quickPreview?.ActivePlayer?.PlaybackSession.Position.TotalMilliseconds >= 1900 &&
                quickPreview.ActivePlayer.PlaybackSession.PlaybackState == MediaPlaybackState.Playing, "播放器从字幕位置开始播放");
            Check(quickPreview!.Asset?.Name == "访谈.wav" && quickPreview.PlaybackPosition.TotalMilliseconds < 4500,
                "播放正确的原始音频及片段位置");
            quickPreview.Close();
            assistant.Close();
            return;
        }
        if (reopen)
        {
            await UntilAsync(() => Controls<TextBlock>(root).Any(text => text.Text == "已应用 · 已排除 1 项"), "重启后恢复已审批的方案与排除数量");
            Check(Controls<TextBlock>(root).Any(text => text.Text.Contains("输出 90 token")), "重启恢复模型回传用量");
            Check(Controls<Button>(root).Any(button => Equals(button.Content, "查看 2 项匹配素材")),
                "重启保留可点击的搜索结果");
            Check(Controls<ComboBox>(root).Single(box => box.DisplayMemberPath == "Title").Items.Count == 2 &&
                Controls<TextBox>(root).Single(input => input.AcceptsReturn).Text == "原对话草稿",
                "重启恢复对话列表、最近对话及草稿");
            var configured = await service!.CallAsync("ai-model-list");
            Check(configured["profiles"]!.AsArray().Single()!["has_key"]!.GetValue<bool>(), "重启保留命名连接及密钥状态");
            Check(configured["profiles"]![0]!["reply_mode"]?.ToString() == "buffered", "重启保留连接的回复方式");
            Controls<Expander>(root).First().IsExpanded = true;
            await UntilAsync(() => Controls<ComboBox>(root).Any(box => Equals(box.Header, "识别任务连接") && box.SelectedIndex == 1),
                "重启恢复显式选择的识别连接");
            Controls<Expander>(root).First().IsExpanded = false;
            const string undoTitle = "撤销改动（1）";
            await UntilAsync(() => FindDialogButton(root, undoTitle) != null, "重启保留实际改动的撤销入口");
            Press(FindDialogButton(root, undoTitle)!);
            IEnumerable<FrameworkElement> UndoPopups() => VisualTreeHelper.GetOpenPopupsForXamlRoot(root.XamlRoot)
                .Select(popup => popup.Child).OfType<FrameworkElement>();
            Button? ConfirmUndo() => UndoPopups().Select(popup => FindDialogButton(popup, "撤销勾选项"))
                .FirstOrDefault(button => button != null);
            await UntilAsync(() => ConfirmUndo() != null, "撤销先审核具体条目");
            Check(UndoPopups().SelectMany(popup => Controls<TextBlock>(popup)).Any(text => text.Text == "撤销后  无标签"),
                "审核明确显示恢复后的标签值");
            Press(ConfirmUndo()!);
            await UntilAsync(() => Controls<TextBlock>(root).Any(text => text.Text == "已应用 · 已排除 1 项 · 已撤销 1 项"),
                "方案历史保留撤销结果");
            var revertedPage = await service.CallAsync("items", new { recursive = "1", tag = "航拍候选" });
            Check(revertedPage["total"]!.GetValue<int>() == 0, "原生撤销已恢复索引标签");
            assistant.Close();
            return;
        }

        var options = Controls<Expander>(root).First();
        options.IsExpanded = true;
        await UntilAsync(() => Controls<TextBox>(root).Any(input => Equals(input.Header, "接口地址")), "助手显示本轮模型设置");
        var inputs = Controls<TextBox>(root).ToArray();
        inputs.Single(input => Equals(input.Header, "接口地址")).Text = Option("--smoke-provider")!;
        inputs.Single(input => Equals(input.Header, "支持工具调用的模型")).Text = "assistant-fixture";
        Controls<PasswordBox>(root).Single().Password = "fixture-token";
        Check(!Controls<NumberBox>(root).Any(), "助手设置没有固定调用次数");
        options.IsExpanded = false;
        var composer = inputs.Single(input => input.AcceptsReturn);
        if (mode == "assistant-stream")
        {
            composer.Text = "写素材整理建议";
            await UntilAsync(() => FindDialogButton(root, "发送") != null, "可发送流式模型请求");
            Press(FindDialogButton(root, "发送")!);
            const string part = "先核对素材的归档年份。";
            await UntilAsync(() => Controls<TextBlock>(root).Any(text => text.Text == part), "回复未结束就显示已收到的文字");
            assistant.Close();
            OnAIAssistant(this, new RoutedEventArgs());
            await UntilAsync(() => assistantWindow?.Content is FrameworkElement { IsLoaded: true }, "重新打开正在回复的助手");
            assistant = assistantWindow!;
            root = (FrameworkElement)assistant.Content;
            await UntilAsync(() => Controls<TextBlock>(root).Any(text => text.Text == part) &&
                FindDialogButton(root, "停止") != null, "恢复正在显示的流式文字");
            Press(FindDialogButton(root, "停止")!);
            await UntilAsync(() => FindDialogButton(root, "重试") != null &&
                Controls<TextBlock>(root).Any(text => text.Text.StartsWith(part) && text.Text.Contains("已停止本轮")),
                "停止后已收到的回复保留在历史中");
            var stoppedStream = await service!.CallAsync("assistant-state");
            Check(stoppedStream["active"] == null && stoppedStream["turns"]![0]!["status"]?.ToString() == "stopped",
                "停止已结束当前模型请求");
            assistant.Close();
            return;
        }
        if (monitor)
        {
            var scope = Controls<ComboBox>(root).Single(box => box.Items.OfType<string>().Contains("所选素材"));
            scope.SelectedIndex = scope.Items.OfType<string>().ToList().IndexOf("所选素材");
            var prompt = "查找澄碧湖并等待后续分析";
            composer.Text = prompt;
            await UntilAsync(() => Controls<TextBlock>(root).Any(text => text.Text == "先在素材库中选中素材"),
                "所选素材范围显示空选择状态");
            Check(FindDialogButton(root, "发送") == null, "空选择不会向模型发送任务");
            var shot = collection!.LoadedRows.Single(asset => asset.Name == "澄碧湖 航拍.png");
            await SelectPositionsAsync([shot.Index], shot.Index, false);
            await UntilAsync(() => FindDialogButton(root, "发送") != null, "可发送长任务");
            Press(FindDialogButton(root, "发送")!);
            await UntilAsync(() => FindDialogButton(root, "查看 1 项匹配素材") != null &&
                Controls<TextBlock>(root).Any(text => text.Text == "查找匹配素材 · 找到 1 项"), "运行中只显示所选素材里的搜索结果");
            Press(FindDialogButton(root, "查看 1 项匹配素材")!);
            await UntilAsync(() => !loading && route.Mode == "assistant" && collection?.Count == 1,
                "主网格保留所选素材范围");
            Check(collection!.LoadedRows.Single().Name == shot.Name, "主网格只列出交给助手的素材");
            assistant.Close();
            OnAIAssistant(this, new RoutedEventArgs());
            await UntilAsync(() => assistantWindow?.Content is FrameworkElement { IsLoaded: true }, "重新打开执行中的助手");
            assistant = assistantWindow!;
            root = (FrameworkElement)assistant.Content;
            await UntilAsync(() => Controls<TextBlock>(root).Any(text => text.Text == prompt) &&
                Controls<TextBlock>(root).Any(text => text.Text == "所选素材 · 1 项") &&
                FindDialogButton(root, "查看 1 项匹配素材") != null && FindDialogButton(root, "停止") != null,
                "重新打开恢复任务输入和中间结果");
            Press(FindDialogButton(root, "停止")!);
            await UntilAsync(() => FindDialogButton(root, "重试") != null &&
                Controls<Expander>(root).Any(item => Equals(item.Header, "执行步骤")), "停止后的任务仍可回看执行步骤");
            var stored = await service!.CallAsync("assistant-state");
            Check(stored["active"] == null && stored["turns"]![0]!["status"]?.ToString() == "stopped",
                "已停止并保存任务记录");
            assistant.Close();
            return;
        }
        composer.Text = "找出澄碧湖素材，准备航拍候选标签";
        await UntilAsync(() => FindDialogButton(root, "发送") != null, "助手允许发送自然语言任务");
        Press(FindDialogButton(root, "发送")!);
        await UntilAsync(() => FindDialogButton(root, "审核改动") != null, "助手生成待审核的批量方案");
        var matchedCount = await service!.CallAsync("assistant-state");
        var turn = matchedCount["turns"]!.AsArray().Single()!;
        Check(turn["calls"]!.GetValue<int>() == 2 && turn["results"]![0]!["count"]!.GetValue<int>() == 2,
            "两次模型调用完成查找与规划，直接显示结果");
        Check(Controls<TextBlock>(root).Any(text => text.Text.Contains("输出 90 token")), "助手显示模型回传用量");
        Check(Roots.Single()["count"]!.GetValue<int>() == 3 && catalog?["tags"]?.AsArray().Count == 0,
            "确认方案前没有写标签");
        Press(FindDialogButton(root, "审核改动")!);
        Button? ApplyButton() => VisualTreeHelper.GetOpenPopupsForXamlRoot(root.XamlRoot)
            .Select(popup => popup.Child).OfType<FrameworkElement>()
            .Select(element => FindDialogButton(element, "应用勾选项")).FirstOrDefault(button => button != null);
        IEnumerable<T> ReviewControls<T>() where T : DependencyObject =>
            VisualTreeHelper.GetOpenPopupsForXamlRoot(root.XamlRoot).Select(popup => popup.Child)
                .OfType<FrameworkElement>().SelectMany(element => Controls<T>(element));
        await UntilAsync(() => ApplyButton() != null &&
            ReviewControls<CheckBox>().Any(box => Equals(box.Content, "澄碧湖 夜景.png")), "审核窗口展示单项复选框");
        Check(ReviewControls<TextBlock>().Any(text => text.Text == "应用后  航拍候选"), "审核可查看改动后的标签");
        ReviewControls<CheckBox>().First(box => Equals(box.Content, "澄碧湖 夜景.png")).IsChecked = false;
        Press(ApplyButton()!);
        await UntilAsync(() => Controls<TextBlock>(root).Any(text => text.Text == "已应用 · 已排除 1 项"), "用户确认后应用勾选项");
        var page = await service.CallAsync("items", new { recursive = "1", tag = "航拍候选" });
        Check(page["total"]!.GetValue<int>() == 1 && page["files"]![0]!["name"]!.ToString() == "澄碧湖 航拍.png",
            "只为审核勾选的素材写标签");
        var origin = route;
        Press(FindDialogButton(root, "查看 2 项匹配素材")!);
        await UntilAsync(() => !loading && route.Mode == "assistant" && collection?.Count == 2,
            "匹配素材直接打开主网格");
        Check(ScopeTitle.Text == "AI 搜索结果" && DirectFolderPanel.Visibility == Visibility.Collapsed,
            "主网格标明 AI 搜索结果并显示素材");
        SearchBox.Text = "夜景";
        await ChangeFiltersAsync();
        await UntilAsync(() => !loading && collection?.Count == 1, "主网格可以在原结果内二次搜索");
        await SelectPositionsAsync([0], 0, false);
        Check(selected?.Name == "澄碧湖 夜景.png", "结果网格可使用原生选择和详情");
        await NavigateAsync(history.Travel(-1)!, travel: true);
        Check(route.Mode == "assistant" && collection?.Count == 2, "后退恢复未二次筛选的结果");
        await NavigateAsync(history.Travel(-1)!, travel: true);
        Check(route.SameView(origin) && collection?.Count == 3, "再次后退恢复原素材视图");
        Press(FindDialogButton(root, "编辑重发")!);
        Check(composer.Text == "找出澄碧湖素材，准备航拍候选标签", "编辑重发将原消息放回输入框");
        composer.Text = "澄碧湖";
        await UntilAsync(() => FindDialogButton(root, "本机查找") != null, "输入后本机查找可用");
        Press(FindDialogButton(root, "本机查找")!);
        await UntilAsync(() => Controls<TextBlock>(root).Any(text => text.Text == "本轮调用 0 次"), "本机检索无需模型额度");
        var firstChat = turn["conversation"]!.ToString();
        composer.Text = "原对话草稿";
        var newChat = Controls<Button>(root).Single(button => Equals(button.Content, "新建对话"));
        await UntilAsync(() => newChat.IsEnabled, "本机查找后可以新建对话");
        Press(newChat);
        var chats = Controls<ComboBox>(root).Single(box => box.DisplayMemberPath == "Title");
        await UntilAsync(() => chats.Items.Count == 2 && composer.Text.Length == 0 && newChat.IsEnabled, "新对话打开独立空草稿");
        Check(!Controls<Button>(root).Any(button => Equals(button.Content, "查看 2 项匹配素材")), "新对话不带入原素材结果");
        composer.Text = "检查接口恢复";
        await UntilAsync(() => FindDialogButton(root, "发送") != null, "新对话输入后可发送");
        Press(FindDialogButton(root, "发送")!);
        await UntilAsync(() => FindDialogButton(root, "重试") != null, "模型错误显示重试");
        Press(FindDialogButton(root, "重试")!);
        await UntilAsync(() => Controls<TextBlock>(root).Any(text => text.Text == "模拟接口已恢复") && newChat.IsEnabled,
            "重试原消息后收到回复");
        composer.Text = "新对话独立草稿";
        var state = await service.CallAsync("assistant-state");
        chats.SelectedIndex = state["conversations"]!.AsArray().Select(item => item!["id"]!.ToString()).ToList().IndexOf(firstChat);
        await UntilAsync(() => composer.Text == "原对话草稿" && newChat.IsEnabled, "切回原对话后恢复草稿");
        Check(Controls<Button>(root).Any(button => Equals(button.Content, "查看 2 项匹配素材")), "切回对话恢复素材结果");
        options.IsExpanded = true;
        await UntilAsync(() => FindDialogButton(root, "管理模型连接") != null, "助手可打开模型连接管理");
        Press(FindDialogButton(root, "管理模型连接")!);
        await UntilAsync(() => ModelConnectionsWindow.OpenWindow?.Content is Grid editorRoot &&
            FindDialogButton(editorRoot, "测试并获取模型") != null, "模型配置窗口完成加载");
        var modelWindow = ModelConnectionsWindow.OpenWindow!;
        var editor = (Grid)modelWindow.Content;
        Controls<TextBox>(editor).Single(field => Equals(field.Header, "连接名称")).Text = "模拟模型连接";
        Controls<TextBox>(editor).Single(field => Equals(field.Header, "兼容 API 地址")).Text = Option("--smoke-provider")!;
        Controls<PasswordBox>(editor).Single().Password = "saved-fixture-token";
        Press(FindDialogButton(editor, "测试并获取模型")!);
        await UntilAsync(() => Controls<ComboBox>(editor).Any(box => box.Items.Count == 2), "模型接口返回候选列表");
        var filter = Controls<TextBox>(editor).Single(field => field.PlaceholderText == "按模型 ID 搜索");
        filter.Text = "assistant";
        await UntilAsync(() => Controls<ComboBox>(editor).Any(box => Equals(box.SelectedItem, "assistant-fixture")), "按模型 ID 搜索助手模型");
        await UntilAsync(() => FindDialogButton(editor, "用于助手") != null, "读取模型列表后可以选填模型");
        Press(FindDialogButton(editor, "用于助手")!);
        filter.Text = "vision";
        await UntilAsync(() => Controls<ComboBox>(editor).Any(box => Equals(box.SelectedItem, "vision-fixture")), "按模型 ID 搜索视觉模型");
        Press(FindDialogButton(editor, "用于素材识别")!);
        var modeChoice = Controls<ComboBox>(editor).Single(box => Equals(box.Header, "助手回复方式"));
        modeChoice.SelectedItem = "整段";
        Press(FindDialogButton(editor, "测试工具调用")!);
        await UntilAsync(() => Controls<TextBlock>(editor).Any(text => text.Text.Contains("工具调用通过 · 整段回复")),
            "助手按设定的回复方式通过工具调用测试");
        Press(FindDialogButton(editor, "测试图片识别")!);
        await UntilAsync(() => Controls<TextBlock>(editor).Any(text => text.Text.Contains("图片识别通过")),
            "识别模型通过内置图片探针");
        foreach (var choice in Controls<CheckBox>(editor).Where(item => item.Content?.ToString()?.StartsWith("设为") == true))
            choice.IsChecked = true;
        Press(FindDialogButton(editor, "保存连接")!);
        await UntilAsync(() => Controls<TextBlock>(editor).Any(text => text.Text == "连接已保存"), "保存连接与两种默认模型");
        modelWindow.Close();
        var connections = Controls<ComboBox>(root).Single(box => Equals(box.Header, "助手模型连接"));
        var recognition = Controls<ComboBox>(root).Single(box => Equals(box.Header, "识别任务连接"));
        await UntilAsync(() => connections.SelectedIndex == 0 && connections.Items.Count == 3 && recognition.Items.Count == 2,
            "保存默认连接后助手面板立即更新");
        recognition.SelectedIndex = 1;
        options.IsExpanded = false;
        composer.Text = "验证已保存的模型连接";
        await UntilAsync(() => FindDialogButton(root, "发送") != null, "使用已保存模型可发送");
        Press(FindDialogButton(root, "发送")!);
        await UntilAsync(() => Controls<TextBlock>(root).Any(text => text.Text == "已使用保存的连接"), "已保存模型和密钥实际用于对话");
        await UntilAsync(() => collection?.LoadedRows.Any(row => row.Name == "其他.png") == true, "等待识别示例素材加载");
        var recognitionIndex = collection!.LoadedRows.Single(row => row.Name == "其他.png").Index;
        await SelectPositionsAsync([recognitionIndex], recognitionIndex, false);
        var selectedForRecognition = selected?.Name;
        var recognitionRange = Controls<ComboBox>(root).Single(box => box.Items.OfType<string>().Contains("所选素材"));
        recognitionRange.SelectedItem = "所选素材";
        composer.Text = "为选中的图片建立识别任务";
        await UntilAsync(() => FindDialogButton(root, "发送") != null, "可用所选连接发起识别任务");
        Press(FindDialogButton(root, "发送")!);
        await UntilAsync(() => FindDialogButton(root, "确认创建任务") != null, "打开识别方案审核");
        Check(Controls<TextBlock>(root).Any(text => text.Text == "识别模型  模拟模型连接 · vision-fixture"),
            "审核显示实际使用的识别连接和模型");
        Press(FindDialogButton(root, "查看识别范围")!);
        Button? CloseTargets() => VisualTreeHelper.GetOpenPopupsForXamlRoot(root.XamlRoot)
            .Select(popup => popup.Child).OfType<FrameworkElement>()
            .Select(element => FindDialogButton(element, "关闭")).FirstOrDefault(button => button != null);
        await UntilAsync(() => ReviewControls<TextBlock>().Any(text => text.Text == selectedForRecognition) &&
            CloseTargets() != null, "识别范围预览列出选中的素材");
        Press(CloseTargets()!);
        await UntilAsync(() => FindDialogButton(root, "确认创建任务") != null, "确认已查看的识别范围");
        Press(FindDialogButton(root, "确认创建任务")!);
        await UntilAsync(() => Controls<TextBlock>(root).Any(text => text.Text.StartsWith("已加入整理任务")),
            "所选识别模型创建队列任务");
        var jobs = await service!.CallAsync("ai-jobs");
        var recognitionJob = await service.CallAsync("ai-job-status", new { job = jobs["jobs"]![0]!["id"]!.ToString() });
        Check(recognitionJob["model"]?.ToString() == "vision-fixture" && recognitionJob["total"]!.GetValue<int>() == 1,
            "识别队列保存审核时选定的模型和单项素材");
        await service.CallAsync("ai-job-create", new
        {
            source = Roots.Single()["path"]!.ToString(), folder = "", endpoint = Option("--smoke-provider")!,
            model = "另一任务", budget = 0, share = false
        });
        Press(FindDialogButton(root, "打开此任务")!);
        await UntilAsync(() => organizerDialog is { IsLoaded: true } taskDialog &&
            Controls<ComboBox>(taskDialog).Any(box => box.SelectedItem is OrganizerJob item &&
                item.Id == recognitionJob["id"]!.ToString()) && FindDialogButton(taskDialog, "开始或继续") != null,
            "从助手直接打开对应任务而非队列中最新任务");
        PressDialogButton(organizerDialog!, "开始或继续");
        await UntilAsync(() => organizerDialog is { IsLoaded: true } confirm && Equals(confirm.Title, "确认任务预算") &&
            FindDialogButton(confirm, "继续整理") != null, "对应任务可直接启动");
        PressDialogButton(organizerDialog!, "继续整理");
        AppBarButton? ReviewRecognition() => organizerDialog is { IsLoaded: true, Content: StackPanel body } manager &&
            Equals(manager.Title, "AI 整理任务") ? body.Children.OfType<CommandBar>().Single().PrimaryCommands
                .OfType<AppBarButton>().FirstOrDefault(button => button.Label == "审核" && button.IsEnabled) : null;
        await UntilAsync(() => ReviewRecognition() != null, "原生队列生成所选素材的待审核结果");
        var recognitionItems = await service.CallAsync("ai-job-review", new { job = recognitionJob["id"]!.ToString() });
        Check(recognitionItems["suggestions"]!.AsArray().Single()!["name"]?.ToString() == selectedForRecognition,
            "识别结果只包含确认的素材");
        var recognitionPeer = new Microsoft.UI.Xaml.Automation.Peers.ButtonAutomationPeer(ReviewRecognition()!);
        var invokeRecognition = (Microsoft.UI.Xaml.Automation.Provider.IInvokeProvider)recognitionPeer.GetPattern(
            Microsoft.UI.Xaml.Automation.Peers.PatternInterface.Invoke);
        invokeRecognition.Invoke();
        await UntilAsync(() => organizerDialog is { IsLoaded: true } reviewDialog && Equals(reviewDialog.Title, "审核标签建议") &&
            FindDialogButton(reviewDialog, "选择全部建议") != null, "结果可在原生审核窗口处理");
        PressDialogButton(organizerDialog!, "选择全部建议");
        await UntilAsync(() => organizerDialog is { IsLoaded: true } reviewDialog && FindDialogButton(reviewDialog, "应用所选") != null,
            "可确认写入标签");
        PressDialogButton(organizerDialog!, "应用所选");
        await UntilAsync(() => organizerDialog is { IsLoaded: true } returnedQueue && Equals(returnedQueue.Title, "AI 整理任务"),
            "审核后回到对应任务");
        var reviewedJob = await service.CallAsync("ai-job-status", new { job = recognitionJob["id"]!.ToString() });
        Check(JobCount(reviewedJob, "applied") == 1 && reviewedJob["spent"]!.GetValue<int>() == 1,
            "识别和审核仅处理所选的一张素材");
        PressDialogButton(organizerDialog!, "关闭");
        await UntilAsync(() => !queueManagerActive, "回到助手对话");
        composer.Text = "原对话草稿";
        await UntilAsync(() => FindDialogButton(root, "发送") != null, "恢复用于重启验证的草稿");
        assistant.Close();
    }

    private async Task VerifyOrganizerQueueAsync(bool reopen)
    {
        if (!reopen)
        {
            await ConnectPathAsync(Option("--smoke-samples")!);
            await NavigateAsync(new("folder", route.Source, "nested", Recursive: true));
            Check(route.Folder == "nested" && collection?.Count == 3, "从当前目录创建整理任务");
            await SelectPositionsAsync([0, 1, 2], 0, false);
            foreach (var row in chosen.Values.ToArray())
                await service!.CallAsync("poster", new { id = row.Id, path = row.Path, grid = true });
        }
        async Task<ContentDialog> Phase(string title, string action)
        {
            await UntilAsync(() => organizerDialog is { IsLoaded: true } dialog && Equals(dialog.Title, title) &&
                FindDialogButton(dialog, action) != null, title + "可操作");
            return organizerDialog!;
        }

        var opened = OpenOrganizerQueueAsync();
        if (!reopen)
        {
            var manager = await Phase("AI 整理任务", "新建任务");
            PressDialogButton(manager, "新建任务");
            var create = await Phase("新建 AI 整理任务", "取消");
            var controls = ((StackPanel)create.Content).Children;
            var inputs = controls.OfType<TextBox>().ToArray();
            inputs[0].Text = Option("--smoke-provider")!;
            inputs[1].Text = "fixture";
            controls.OfType<NumberBox>().Single().Value = 1;
            controls.OfType<CheckBox>().Single().IsChecked = false;
            PressDialogButton(await Phase("新建 AI 整理任务", "创建任务"), "创建任务");
            PressDialogButton(await Phase("AI 整理任务", "开始或继续"), "开始或继续");
            var confirmation = await Phase("确认任务预算", "继续整理");
            ((StackPanel)confirmation.Content).Children.OfType<PasswordBox>().Single().Password = "fixture-token";
            PressDialogButton(confirmation, "继续整理");
        }

        var tasks = await Phase("AI 整理任务", "关闭");
        var buttons = ((StackPanel)tasks.Content).Children.OfType<CommandBar>().Single().PrimaryCommands.OfType<AppBarButton>();
        var review = buttons.Single(button => button.Label == "审核");
        await UntilAsync(() => review.IsEnabled, "队列保存待审核结果");
        var jobs = await service!.CallAsync("ai-jobs");
        var identity = jobs["jobs"]!.AsArray().Single()!["id"]!.ToString();
        var state = await service.CallAsync("ai-job-status", new { job = identity });
        Check(state["scan_complete"]!.GetValue<bool>() && state["spent"]!.GetValue<int>() == 1 && JobCount(state, "review") == 2,
            "任务调用一次，两个重复封面进入审核");
        if (reopen)
        {
            var peer = new Microsoft.UI.Xaml.Automation.Peers.ButtonAutomationPeer(review);
            var invoke = (Microsoft.UI.Xaml.Automation.Provider.IInvokeProvider)peer.GetPattern(
                Microsoft.UI.Xaml.Automation.Peers.PatternInterface.Invoke);
            invoke.Invoke();
            var dialog = await Phase("审核标签建议", "选择全部建议");
            PressDialogButton(dialog, "选择全部建议");
            PressDialogButton(await Phase("审核标签建议", "应用所选"), "应用所选");
            tasks = await Phase("AI 整理任务", "关闭");
            state = await service.CallAsync("ai-job-status", new { job = identity });
            Check(JobCount(state, "review") == 0 && JobCount(state, "applied") == 2, "重启后审核并写入两项素材");
        }
        PressDialogButton(tasks, "关闭");
        await opened;
    }

    private async Task VerifyLibraryTabSwitchingAsync()
    {
        var first = route.Source;
        var second = Roots.Select(root => root["path"]!.ToString()).Single(path => path != first);
        if (libraryTabRoutes.Any(tab => tab.Source == second)) await CloseLibraryTabAsync(second);
        var menu = new MenuFlyout();
        OpenLibraryTabsMenu(menu, new object());
        Check(menu.Items.OfType<MenuFlyoutItem>().Any(item => Equals(item.Text, RootName(second))),
            "加号菜单列出已连接但未打开的素材库");
        ListModeButton.IsChecked = true;
        ToggleView(this, new RoutedEventArgs());
        await NavigateAsync(new BrowseRoute("folder", first, "快速预览", "Asset", Sort: "name")
        {
            Filters = new AssetFilters(Extensions: "txt")
        });
        Check(collection?.Count == 159, "第一库限定在当前目录、搜索与扩展名");
        await UntilAsync(() => FindGalleryScroller(ActiveView)?.ScrollableHeight > 0, "第一库列表完成布局");
        RestoreBrowserPosition(ActiveView, 95, null);
        await UntilAsync(() => VisibleIndex >= 80 && CaptureRoute().TopAnchor != null, "第一库滚动到已加载的位置");
        var saved = CaptureRoute();
        await SelectPositionsAsync([saved.Top + 1], saved.Top + 1, false);
        var firstSelection = selected!.Path;
        await SelectLibraryTabAsync(second);
        await NavigateAsync(new("folder", second, "项目/场景", "封面", Kind: "image", Sort: "size"));
        Check(collection?.Count == 1, "第二库使用自己的目录和筛选");
        var tab = LibraryTabs.TabItems.OfType<TabViewItem>().Single(item => Equals(item.Tag, first));
        LibraryTabs.SelectedItem = tab;
        await UntilAsync(() => !loading && route.Source == first && VisibleIndex >= 80 && selected?.Path == firstSelection,
            "点击第一库标签恢复列表位置和选择");
        Check(route.Folder == "快速预览" && SearchBox.Text == "Asset" && route.Filters.Extensions == "txt",
            "标签切换恢复第一库的目录、搜索与筛选");
        Check(RatingButton.IsEnabled, "标签恢复选中素材后可直接操作评分");
        await CycleLibraryTabAsync(1);
        Check(route.Source == second && route.Folder == "项目/场景" && route.Search == "封面" && route.Kind == "image",
            "循环切换恢复第二库的浏览条件");
        await CloseLibraryTabAsync(first);
        Check(!libraryTabRoutes.Any(item => item.Source == first) && Roots.Any(root => root["path"]?.ToString() == first),
            "关闭标签页保留素材库连接");
        await NavigateAsync(saved with { SelectedPaths = [firstSelection], ActivePath = firstSelection });
        await UntilAsync(() => !loading && VisibleIndex >= 80, "重新打开第一库并恢复位置");
        await SelectLibraryTabAsync(second);
        await PersistAsync();
    }

    private async Task VerifyRestoredLibraryTabsAsync(string first)
    {
        Check(route.Source != first && route.Folder == "项目/场景" && route.Search == "封面" && route.Kind == "image" &&
            libraryTabRoutes.Count == 2 && LibraryTabs.SelectedItem is TabViewItem current && Equals(current.Tag, route.Source),
            "重启恢复两个标签页并选中上次的素材库");
        var expected = libraryTabRoutes.Single(tab => tab.Source == first);
        Check(expected.TopAnchor != null && expected.SelectedPaths.Length == 1, "工作区持久保存后台标签的滚动锚点和选择");
        await SelectLibraryTabAsync(first);
        await UntilAsync(() => !loading && VisibleIndex >= 80 && selected?.Path == expected.ActivePath,
            "重启后切回第一库恢复滚动位置和已选素材");
        Check(route.Folder == "快速预览" && route.Search == "Asset" && route.Filters.Extensions == "txt" && collection?.Count == 159,
            "重启保留各标签的独立浏览条件");
    }

    private async Task SaveResumeViewSmokeAsync()
    {
        var source = Option("--smoke-samples") ?? throw new ArgumentException("缺少隔离目录");
        await ConnectPathAsync(source);
        await NavigateAsync(new("folder", route.Source, "项目", Search: "样片", Kind: "document", Sort: "name"));
        if (Option("--smoke-layout") == "list")
        {
            ListModeButton.IsChecked = true;
            ToggleView(this, new RoutedEventArgs());
        }
        var data = collection!;
        Check(data.Count == 420, "搜索与格式筛选限定当前页面");
        await UntilAsync(() => FindGalleryScroller(ActiveView) is { ScrollableHeight: > 0 },
            "浏览视图完成首轮布局");
        RestoreBrowserPosition(ActiveView, 320, null);
        await UntilAsync(() => VisibleIndex >= 300 && CaptureRoute().TopAnchor != null, "定位到较深处并取得顶端素材");
        var top = VisibleIndex;
        await SelectPositionsAsync([top + 1, top + 2], top + 2, false);
        Check(chosen.Count == 2 && selected != null, "退出前保存多选与当前预览项");
        await PersistAsync();
    }

    private async Task OpenResumeViewSmokeAsync()
    {
        var anchor = route.TopAnchor ?? throw new InvalidOperationException("没有保存顶端素材");
        var position = route.Top + 180;
        var previous = route.SelectedPaths;
        var active = route.ActivePath;
        var list = Option("--smoke-layout") == "list";
        Check(ListModeButton.IsChecked == list && route.Mode == "folder" && route.Folder == "项目" &&
            route.Search == "样片" && route.Kind == "document" && route.Sort == "name" &&
            previous.Length == 2 && active.Length > 0,
            "重启恢复视图、搜索、格式筛选和排序");
        await UntilAsync(() => collection?.Count == 600 &&
            collection.LoadedAt(position) is { } row && row.Id == anchor.Id && row.Path == anchor.Path &&
            VisibleIndex <= position && position < VisibleIndex + (list ? 2 : GalleryColumns()),
            "跨页重新定位顶端的同一素材");
        Check(previous.All(chosen.ContainsKey) && chosen.Count == 2 && selected?.Path == active,
            "新增素材改变排序后仍还原两项选择和原预览");
    }

    private async Task RunLargeSmokeAsync()
    {
        var source = Option("--smoke-samples") ?? throw new ArgumentException("缺少大库目录");
        await NavigateAsync(new("folder", source, Sort: "name"));
        var data = collection!;
        Check(data.Count == 120_013, "原生素材网格绑定 120,013 个索引项");
        await UntilAsync(() => Gallery.ItemsPanelRoot is ItemsWrapGrid { FirstVisibleIndex: 0 } &&
            Gallery.ContainerFromIndex(0) is GridViewItem { ActualWidth: > 0 }, "大图库首屏已排列");
        foreach (var index in new[] { 0, 7999, 16001, 33001, 58001, 75001, 90001, 100001, 110001, 120000, 0 })
        {
            ActiveView.ScrollIntoView(data.Row(index), Microsoft.UI.Xaml.Controls.ScrollIntoViewAlignment.Leading);
            await UntilAsync(() => data.Row(index).Loaded && Math.Abs(VisibleIndex - index) <= 80, $"滚动到 {index:N0}");
            if (data.CachedCount > 1600) throw new InvalidOperationException($"大库读取超出缓存上限：{data.CachedCount}");
        }
        async Task MeasureZoomAsync(int target, string metric, params double[] sizes)
        {
            Gallery.ScrollIntoView(data.Row(target), ScrollIntoViewAlignment.Leading);
            await UntilAsync(() => Math.Abs(VisibleIndex - target) <= 20 && data.LoadedAt(target) != null &&
                Gallery.ContainerFromIndex(VisibleIndex) is GridViewItem { ActualWidth: > 0 },
                $"缩放前定位到 {target:N0}");
            var anchor = VisibleIndex;
            var widthBefore = ((GridViewItem)Gallery.ContainerFromIndex(anchor)).ActualWidth;
            var expectedWidth = widthBefore + sizes[^1] - ThumbnailSlider.Value;
            bool AnchorReady()
            {
                if (Gallery.ItemsPanelRoot is not ItemsWrapGrid panel ||
                    panel.ItemWidth != sizes[^1] + 12 ||
                    Gallery.ContainerFromIndex(anchor) is not GridViewItem card ||
                    Math.Abs(card.ActualWidth - expectedWidth) > 2 || data.LoadedAt(anchor) == null) return false;
                var bounds = card.TransformToVisual(Gallery).TransformBounds(new(0, 0, card.ActualWidth, card.ActualHeight));
                return bounds.Bottom > 0 && bounds.Top <= 2;
            }
            var clock = Stopwatch.StartNew();
            for (var step = 0; step < sizes.Length; step++)
            {
                ThumbnailSlider.Value = sizes[step];
                if (step + 1 < sizes.Length) await Task.Delay(16);
            }
            try { await UntilAsync(AnchorReady, $"缩放后第 {anchor + 1:N0} 项仍在首行", 5000); }
            catch (TimeoutException error)
            {
                var panel = (ItemsWrapGrid)Gallery.ItemsPanelRoot;
                var card = Gallery.ContainerFromIndex(anchor) as GridViewItem;
                var bounds = card?.TransformToVisual(Gallery).TransformBounds(new(0, 0, card.ActualWidth, card.ActualHeight));
                throw new TimeoutException(
                    $"原锚点 {anchor}，实际视口 {panel.FirstVisibleIndex}–{panel.LastVisibleIndex}，" +
                    $"列数 {GalleryColumns()}，卡片宽度 {card?.ActualWidth}/{expectedWidth}，位置 {bounds}，" +
                    $"锚点已读取 {data.LoadedAt(anchor) != null}", error);
            }
            smokeTimings[metric] = clock.Elapsed.TotalMilliseconds;
            await Task.Delay(250);
            Check(AnchorReady(), $"缩放完成后第 {anchor + 1:N0} 项保持在首行");
        }
        await MeasureZoomAsync(75_001, "deep_zoom_ms", 272);
        await SelectPositionsAsync([108_000, 108_002], 108_002, false);
        await MeasureZoomAsync(108_001, "deep_rapid_zoom_ms", 156, 204, 124, 244);
        Check(chosen.Count == 2 && selected?.Index == 108_002 &&
            Gallery.SelectedItems.OfType<MediaAsset>().Select(row => row.Index).Order().SequenceEqual([108_000, 108_002]),
            "连续缩放后保留原有多选和活动素材");
        Check(data.CachedCount <= 1600, $"缩放布局稳定后仍保留有限分页缓存（{data.CachedCount} 项）");
        await SelectRangeAsync(74_920, 76_599, false);
        Check(chosen.Count == 1680 && selected?.Index == 76_599 && chosen.Values.Min(item => item.Index) == 74_920,
            "一次选择横跨多个未载入索引分段");
        var cardPanel = (Microsoft.UI.Xaml.Controls.ItemsWrapGrid)Gallery.ItemsPanelRoot;
        var columns = GalleryColumns();
        var top = (75_700 / columns) * cardPanel.ItemHeight;
        var box = HitRectangle(new Windows.Foundation.Point(2, top + 1), new Windows.Foundation.Point(cardPanel.ItemWidth - 9, top + cardPanel.ItemHeight * 3 - 9));
        Check(box.Length == 3 && box[2] - box[0] == columns * 2, "拖框按列选中命中卡片并跳过间距");
        await SelectPositionsAsync(box, box[^1], true);
        Check(chosen.Count == 1680, "追加选择自动去重并维持完整范围");
        await SelectPositionsAsync([119_999, 120_000], 120_000, true);
        Check(chosen.Count == 1682 && selected?.Index == 120_000, "Ctrl 追加支持相隔数万项的选择");
        await SelectAllAsync();
        Check(chosen.Count == 1682, "超出全选上限时原选择保持不变");
        TagsBox.Text = "索引批量验证";
        await UntilAsync(() => SaveTagsButton.IsEnabled, "可提交千项批量草稿");
        await SaveTagsAsync();
        Check(chosen.Count == 1682 && chosen.Values.All(row => row.Tags.Contains("索引批量验证")), "超过原有请求体上限的批量标签写入并校验完整路径");
        Check(data.CachedCount <= 1600, "跨段滚动复用虚拟化容器与有限索引缓存");
        var deepAsset = selected!;
        await NavigateAsync(new("folder", source, Sort: "name"));
        await LocateSourceFolderAsync(deepAsset);
        await UntilAsync(() => selected?.Path == deepAsset.Path && selected.Index == 120_000 &&
            ActiveView.ContainerFromIndex(120_000) != null && Math.Abs(VisibleIndex - 120_000) < 80,
            "从目录开头定位并滚动至第 120,001 项");
        var searchClock = Stopwatch.StartNew();
        SearchBox.Text = "验证";
        await ChangeFiltersAsync();
        await UntilAsync(() => collection?.Count == 1682 && collection.LoadedAt(0)?.Tags.Contains("索引批量验证") == true,
            "大库可以用两个字搜索批量更新的标签");
        smokeTimings["large_short_search_ms"] = searchClock.Elapsed.TotalMilliseconds;
        var matches = collection!;
        searchClock.Restart();
        Gallery.ScrollIntoView(matches.Row(1600), ScrollIntoViewAlignment.Leading);
        await UntilAsync(() => matches.LoadedAt(1600)?.Tags.Contains("索引批量验证") == true &&
            Math.Abs(VisibleIndex - 1600) < 80, "短词筛选后能滚动到深页");
        smokeTimings["large_short_search_deep_ms"] = searchClock.Elapsed.TotalMilliseconds;
        searchClock.Restart();
        SearchBox.Text = "";
        await ChangeFiltersAsync();
        await UntilAsync(() => collection?.Count == 120_013, "清空搜索恢复完整素材库");
        smokeTimings["large_short_search_clear_ms"] = searchClock.Elapsed.TotalMilliseconds;
    }
    private async Task FinishSmokeAsync(string report)
    {
        await Task.Delay(300);
        await File.WriteAllTextAsync(report, JsonSerializer.Serialize(new { ok = true, checks = smokeChecks, timings_ms = smokeTimings, hwnd = WinRT.Interop.WindowNative.GetWindowHandle(this).ToInt64() }, new JsonSerializerOptions { WriteIndented = true }), new UTF8Encoding(false));
        if (int.TryParse(Option("--smoke-hold-ms"), out var hold)) await Task.Delay(Math.Min(hold, 15000));
        await CloseWorkspaceAsync();
    }
    private async Task SmokeFailureAsync(Exception error)
    {
        if (Option("--smoke-result") is not { } report) return;
        await File.WriteAllTextAsync(report, JsonSerializer.Serialize(new { ok = false, checks = smokeChecks, timings_ms = smokeTimings, error = error.ToString(), playback_errors = playbackSmokeErrors, notice = Notice.Message, status = StatusText.Text, selected = selected?.Data, draft = TagDraftText.Text,
            route, item_count = collection?.Count, library_count = Roots.Count(), tab = (LibraryTabs.SelectedItem as TabViewItem)?.Tag,
            hwnd = WinRT.Interop.WindowNative.GetWindowHandle(this).ToInt64() }, new JsonSerializerOptions { WriteIndented = true }), new UTF8Encoding(false));
        await Task.Delay(1200); await CloseWorkspaceAsync();
    }
}

using System.Text.Json.Nodes;
using Microsoft.UI;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Controls.Primitives;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Media.Imaging;
using Windows.ApplicationModel.DataTransfer;
using Windows.Media.Core;
using Windows.Media.Playback;
using Windows.System;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private MediaAsset? selected;
    private PreviewPlayback? inspectorPlayback;
    private CancellationTokenSource? inspectorVideoCover;
    private AfterEffectsTimeline? inspectorEffects;
    private PremiereTimeline? inspectorSequence;
    private AfterEffectsTimeline InspectorAfterEffects => inspectorEffects ??= InsertInspectorTimeline(new AfterEffectsTimeline());
    private PremiereTimeline InspectorPremiere => inspectorSequence ??= InsertInspectorTimeline(new PremiereTimeline());
    private MediaPlayer? player => inspectorPlayback?.Player;
    private PlaybackSource? inspectorSource => inspectorPlayback?.Source;
    private Func<string, int?, Task>? simulatePlaybackFailure;
    private int selectionCycle;
    private bool inspectorOffline, inspectorCompatible, inspectorAudition;
    private ContentDialog? renameAssetDialog;
    private double inspectorVolume = 1;
    private double? preferredPreviewHeight;

    private T InsertInspectorTimeline<T>(T timeline) where T : UIElement
    {
        // 时间线控件只在打开对应工程时创建，复用详情区原来的位置。
        InspectorDetailsStack.Children.Insert(InspectorDetailsStack.Children.IndexOf(InspectorMeshTimeline), timeline);
        return timeline;
    }

    private void OnPreviewSectionSizeChanged(object sender, SizeChangedEventArgs args) => ApplyPreviewHeight();

    private (double Minimum, double Maximum) PreviewHeightRange()
    {
        var available = Math.Max(0, PreviewSection.ActualHeight - PreviewSection.Padding.Top -
            PreviewSection.Padding.Bottom - PreviewHeading.DesiredSize.Height - PreviewSection.RowDefinitions[2].Height.Value);
        var minimum = Math.Min(76, available / 2);
        return (minimum, available - minimum);
    }

    private void ApplyPreviewHeight()
    {
        if (PreviewWell?.Visibility != Visibility.Visible || PreviewSection is not { ActualHeight: > 0, ActualWidth: > 0 } ||
            PreviewHeading is null || PreviewDivider is null) return;
        var (minimum, maximum) = PreviewHeightRange();
        var width = PreviewSection.ActualWidth - PreviewSection.Padding.Left - PreviewSection.Padding.Right;
        var height = Math.Clamp(preferredPreviewHeight ?? width * 9 / 16, minimum, maximum);
        var row = PreviewSection.RowDefinitions[1];
        if (Math.Abs(row.Height.Value - height) >= 0.5) row.Height = new(height);
    }

    private void ChangePreviewHeight(double height)
    {
        var (minimum, maximum) = PreviewHeightRange();
        var target = Math.Clamp(height, minimum, maximum);
        if (Math.Abs(target - PreviewSection.RowDefinitions[1].Height.Value) < 0.5) return;
        preferredPreviewHeight = target;
        ApplyPreviewHeight();
    }

    private void OnPreviewSizeCommand(object sender, RoutedEventArgs args)
    {
        if (sender is not MenuFlyoutItem item) return;
        if (item.Tag as string == "auto") ResetDivider(PreviewDivider);
        else
        {
            ChangePreviewHeight(PreviewWell.ActualHeight + (item.Tag as string == "larger" ? 48 : -48));
            QueueLayoutSave();
        }
    }

    private Dictionary<string, string> ExpectedPaths(IEnumerable<MediaAsset> rows) => rows.ToDictionary(row => row.Identifier, row => row.Path);
    private void OnAssetClick(object sender, ItemClickEventArgs args)
    {
        if (args.ClickedItem is MediaAsset { Loaded: true } row && !IsDown(VirtualKey.Shift) && chosen.ContainsKey(row.Path)) RenderSelection(row);
    }
    private void OnSelectionChanged(object sender, SelectionChangedEventArgs args)
    {
        if (updating || loading || assetPointer != null) return;
        if (selectionRead != null && IsDown(VirtualKey.Shift)) return;
        foreach (var row in args.RemovedItems.OfType<MediaAsset>()) chosen.Remove(row.Path);
        foreach (var row in args.AddedItems.OfType<MediaAsset>().Where(row => row.Loaded)) chosen[row.Path] = row;
        if (chosen.Count > 5000)
        {
            updating = true; ActiveView.SelectedItems.Clear(); chosen.Clear(); updating = false;
            ShowNotice("一次最多操作 5000 个素材，请缩小选择范围。", InfoBarSeverity.Warning);
        }
        RenderSelection(args.AddedItems.OfType<MediaAsset>().LastOrDefault(row => row.Loaded) ?? chosen.Values.FirstOrDefault());
        RefreshSelectionText();
    }
    private int meshView;

    private void RenderSelection(MediaAsset? row)
    {
        var offline = row != null && AssetIsOffline(row);
        var same = row != null && selected != null && row.CacheKey == selected.CacheKey && row.IsTrash == selected.IsTrash && offline == inspectorOffline;
        var deferMedia = selected?.Kind is "video" or "audio" && row?.Kind is "video" or "audio";
        var retainedPage = row is { IsTrash: false, TypeLabel: "IDML" } && selected is { IsTrash: false } old &&
            row.Id == old.Id && row.Path == old.Path && row.Size == old.Size &&
            row.Data?["modified"]?.ToString() == old.Data?["modified"]?.ToString()
            ? InspectorDocumentPages.PageIndex : 0;
        inspectorOffline = offline;
        selected = row;
        UpdateWatchedPreviewFiles();
        if (row != null) MarkFolderSelection(null);
        UpdateFolderOverview();
        var cycle = same ? selectionCycle : ++selectionCycle;
        if (!same)
        {
            inspectorVideoCover?.Cancel();
            inspectorAudition = false;
            StopPlayer();
            _ = FocusInspectorPlaybackAsync();
            if (retainedPage <= 0) SetInspectorPoster(null);
            MetadataText.Text = "";
            ProjectPreviewButton.Visibility = Visibility.Collapsed;
            MeshRotateButton.Visibility = Visibility.Collapsed;
            MeshRotateButton.IsEnabled = true;
            meshView = 0;
            InspectorDocumentPages.Reset();
            InspectorPhotoshopLayers.Reset();
            inspectorEffects?.Reset();
            inspectorSequence?.Reset();
            InspectorAnimationButton.Reset();
            InspectorMeshTimeline.Reset();
        }
        AssetTitle.Text = row?.Name ?? "尚未选择";
        AssetDetails.Text = row?.Information ?? "";
        PathText.Text = row?.OriginalPath ?? "";
        PathSection.Visibility = row != null || selectedFolder != null || CurrentRoot != null ? Visibility.Visible : Visibility.Collapsed;
        PathSection.Header = row == null ? "目录路径" : "文件路径";
        OpenSelectedFolderButton.Visibility = selectedFolder != null ? Visibility.Visible : Visibility.Collapsed;
        OpenOriginalButton.Visibility = RevealOriginalButton.Visibility =
            row is { IsTrash: false } ? Visibility.Visible : Visibility.Collapsed;
        OpenOriginalButton.IsEnabled = row != null && !row.IsTrash && !offline;
        RevealOriginalButton.IsEnabled = OpenOriginalButton.IsEnabled;
        RefreshTagEditor();
        var preview = row == null ? Visibility.Collapsed : Visibility.Visible;
        if (PreviewWell.Visibility != preview)
        {
            PreviewWell.Visibility = PreviewDivider.Visibility = preview;
            PreviewSection.RowDefinitions[2].Height = new(row == null ? 0 : 16);
            if (row == null) PreviewSection.RowDefinitions[1].Height = new(0);
            else ApplyPreviewHeight();
        }
        PreviewHeading.Text = row != null ? "预览与详情" : CurrentRoot != null ? "目录概览" : "浏览概览";
        if (row == null)
        {
            if (selectedFolder is { } folder)
            {
                PreviewHeading.Text = "文件夹详情";
                AssetTitle.Text = folder.Name;
                AssetDetails.Text = $"{folder.CountText} 项素材";
                PathText.Text = folder.FullPath;
                return;
            }
            AssetTitle.Text = ScopeTitle.Text;
            AssetDetails.Text = $"{collection?.Count ?? 0:N0} 项 · {MediaAsset.FormatSize(collection?.TotalSize ?? 0)}";
            if (CurrentRoot != null) PathText.Text = Path.Combine(route.Source, route.Folder.Replace('/', Path.DirectorySeparatorChar));
            return;
        }
        if (same) return;
        _ = LoadInspectorAsync(row, cycle, retainedPage, deferMedia);
    }

    private async Task LoadInspectorAsync(MediaAsset row, int cycle, int retainedPage, bool deferMedia)
    {
        if (service == null) return;
        InspectorPhotoshopLayers.Configure(row, service, inspectorOffline, quick: false,
            path => ShowInspectorStillAsync(path, cycle));
        BitmapSource? projectCover = null;
        string? projectHint = null;
        async Task<bool> ShowProjectFrame(string path, CancellationToken token)
        {
            var cover = PreviewImage.Source as BitmapSource;
            var message = PreviewHint.Text;
            if (!await ShowInspectorStillAsync(path, cycle, token)) return false;
            StopPlayer();
            if (inspectorEffects?.HasFrame != true && inspectorSequence?.HasFrame != true) (projectCover, projectHint) = (cover, message);
            return true;
        }
        void RestoreProjectCover()
        {
            if (cycle != selectionCycle || stopped) return;
            SetInspectorPoster(projectCover, animate: false);
            PreviewHint.Text = projectHint ?? "";
            PreviewHint.Visibility = projectCover == null ? Visibility.Visible : Visibility.Collapsed;
        }
        async Task<bool> PlayProjectPreviewAsync(string path, CancellationToken token)
        {
            if (cycle != selectionCycle || stopped || token.IsCancellationRequested) return false;
            if (inspectorEffects?.HasFrame != true && inspectorSequence?.HasFrame != true && inspectorPlayback == null)
                (projectCover, projectHint) = (PreviewImage.Source as BitmapSource, PreviewHint.Text);
            var opening = StartPlayerAsync(row, playNow: true, localPreview: path);
            var current = inspectorPlayback;
            await opening;
            if (token.IsCancellationRequested && current == inspectorPlayback) StopPlayer();
            return !stopped && cycle == selectionCycle && !token.IsCancellationRequested;
        }
        void StopProjectPreview() { StopPlayer(); RestoreProjectCover(); }
        if (row.SupportsAfterEffectsTimeline)
            InspectorAfterEffects.Configure(row, service, inspectorOffline, quick: false, ShowProjectFrame, RestoreProjectCover,
                PlayProjectPreviewAsync, StopProjectPreview);
        if (PremiereTimeline.MethodFor(row) != null)
            InspectorPremiere.Configure(row, service, inspectorOffline, quick: false, ShowProjectFrame, RestoreProjectCover,
                PlayProjectPreviewAsync, StopProjectPreview);
        var media = row.Kind is "video" or "audio";
        Task<JsonNode>? videoMetadata = null;
        PreviewHint.Text = inspectorOffline ? "目录离线 · 仅显示本机缓存" : media ? "正在准备播放…" : "正在准备预览…";
        PreviewHint.Visibility = Visibility.Visible;
        PreviewWell.Background = (Brush)Application.Current.Resources["LayerFillColorAltBrush"];
        PreviewHint.Foreground = (Brush)Application.Current.Resources["TextFillColorSecondaryBrush"];
        PreviewHintSurface.Background = PreviewWell.Background;
        if (media)
        {
            PreviewWell.Background = new SolidColorBrush(Windows.UI.Color.FromArgb(255, 24, 24, 24));
            PreviewHint.Foreground = new SolidColorBrush(Colors.White);
            PreviewHintSurface.Background = new SolidColorBrush(Windows.UI.Color.FromArgb(216, 24, 24, 24));
            if (!inspectorOffline && row.Kind == "video")
            {
                if (row.Poster is { PixelWidth: > 0 } cover)
                {
                    SetInspectorPoster(cover, animate: false);
                    PreviewHint.Visibility = Visibility.Collapsed;
                }
                else if (!row.IsTrash) _ = ShowCachedInspectorVideoCoverAsync(service, row, cycle);
            }
        }
        try
        {
            if (media && !inspectorOffline && auditionAsset?.CacheKey == row.CacheKey && auditionPlayback is { } audition)
            {
                HideAuditionTray();
                inspectorPlayback = audition;
                if (audition == previewLoan) PreviewHint.Text = "正在快速预览";
                else if (audition.Player != null)
                {
                    inspectorCompatible = audition.Source?.Compatible == true;
                    AttachInspectorPlayer(audition);
                    PreviewHint.Visibility = Visibility.Collapsed;
                }
            }
            else if (media && !inspectorOffline)
            {
                // 先建立可交给快速预览的会话，停留后再用同一份详情探测打开视频。
                Task<JsonNode> ReadVideoMetadata() => videoMetadata ??= row.Metadata is { } cached
                    ? Task.FromResult(cached) : ReadMetadataAsync(row, interactive: true);
                _ = StartPlayerAsync(row, readMetadata: row.Kind == "video" ? ReadVideoMetadata : null, deferMedia: deferMedia);
                if (deferMedia)
                {
                    await Task.Delay(PreviewPlayback.NavigationSettleMilliseconds);
                    if (cycle != selectionCycle || stopped) return;
                }
                if (row.Kind == "video") videoMetadata = ReadVideoMetadata();
            }
            else
            {
                if (retainedPage <= 0 && row.Poster is { PixelWidth: > 0 } thumbnail)
                {
                    SetInspectorPoster(thumbnail);
                    PreviewHint.Visibility = Visibility.Collapsed;
                }
                BitmapSource? bitmap = retainedPage > 0 ? PreviewImage.Source as BitmapSource
                    : await ReadInspectorPosterAsync(row) ?? row.Poster;
                if (cycle != selectionCycle || stopped) return;
                if (InspectorPhotoshopLayers.SelectedLayer >= 0 || inspectorEffects?.HasFrame == true || inspectorSequence?.HasFrame == true) return;
                if (!ReferenceEquals(PreviewImage.Source, bitmap)) SetInspectorPoster(bitmap);
                PreviewHint.Text = bitmap != null ? "" : inspectorOffline ? "目录离线 · 暂无本机预览"
                    : row.TypeLabel is "INDD" or "INDT" ? "可在 InDesign 的文件处理设置中启用保存页面预览"
                    : row.TypeLabel == "IDML" ? "可用 InDesign 生成页面预览"
                    : row.Kind == "project" ? "可打开原工程，或在同目录保存 工程文件名.preview.png 或 .preview.mp4"
                    : "可打开原文件查看";
                PreviewHint.Visibility = bitmap == null ? Visibility.Visible : Visibility.Collapsed;
            }
        }
        catch (Exception error)
        {
            if (cycle == selectionCycle && !stopped && (!media || player == null))
            {
                PreviewHint.Text = "暂时无法预览";
                StatusText.Text = error.Message;
            }
        }
        if (cycle != selectionCycle || stopped) return;
        try
        {
            var metadata = (row.SupportsDocumentPages || row.TypeLabel == "PROCREATE" ? null : row.Metadata) ??
                await (videoMetadata ?? ReadMetadataAsync(row, interactive: true));
            if (cycle == selectionCycle && !stopped)
            {
                MetadataText.Text = MediaAsset.DescribeMetadata(row, metadata);
                InspectorDocumentPages.Configure(row, metadata, page => ShowInspectorDocumentPageAsync(row, cycle, page),
                    PreparePreviewAsync,
                    (scene, token) => service!.CallAsync("animate-frames", new
                    {
                        id = row.Id, path = row.Path, root = row.Root, scene, cached_only = inspectorOffline
                    }, token),
                    (scene, frame) => ShowInspectorDocumentPageAsync(row, cycle, scene, frame));
                if (retainedPage > 0) await InspectorDocumentPages.OpenAsync(retainedPage);
                if (cycle != selectionCycle || stopped) return;
                if (row.SupportsImageAnimation && metadata?["animated_image"]?.GetValue<bool>() == true)
                {
                    InspectorAnimationButton.Configure(() => service.CallAsync("image-animation",
                        new { id = row.Id, path = row.Path, root = row.Root, cached_only = inspectorOffline }),
                        bitmap => SetInspectorPoster(bitmap, animate: false), message => StatusText.Text = message);
                }
                if (row is { IsTrash: false } && metadata?["mesh_triangles"] != null)
                {
                    MeshRotateButton.Visibility = Visibility.Visible;
                    InspectorMeshTimeline.Configure(metadata, (clip, offset, token) => ShowMeshPoseAsync(row, cycle, clip, offset, token));
                }
                if (row.Kind == "project" && metadata?["motion_preview"]?.GetValue<bool>() == true &&
                    (!inspectorOffline || metadata["motion_preview_cached"]?.GetValue<bool>() == true))
                {
                    var label = row.TypeLabel == "PROCREATE" ? "播放绘制过程" : "播放工程预览";
                    ToolTipService.SetToolTip(ProjectPreviewButton, label);
                    Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(ProjectPreviewButton, label);
                    ProjectPreviewButton.Visibility = Visibility.Visible;
                    PreviewHint.Visibility = Visibility.Collapsed;
                }
            }
        }
        catch (Exception error) when (error is ServiceException or IOException or TimeoutException or OperationCanceledException or ObjectDisposedException)
        {
            if (cycle == selectionCycle && !stopped) MetadataText.Text = MediaAsset.DescribeMetadata(row, null);
        }

        async Task<JsonNode> PreparePreviewAsync(CancellationToken cancellation)
        {
            var rendered = await service.PrepareDocumentPreviewAsync(row, cancellation);
            if (cycle == selectionCycle && !stopped)
            {
                row.SetMetadata(rendered);
                MetadataText.Text = MediaAsset.DescribeMetadata(row, rendered);
            }
            return rendered;
        }
    }

    private async Task<bool> ShowInspectorDocumentPageAsync(MediaAsset row, int cycle, int page, int? frame = null)
    {
        try
        {
            var path = await ReadPosterPathAsync(row, inspectorOffline, interactive: true, documentPage: page, documentFrame: frame);
            if (cycle != selectionCycle || stopped) return false;
            if (path == null)
            {
                StatusText.Text = frame.HasValue ? "无法显示这一关键帧" : "本机尚未缓存这一页";
                return false;
            }
            return await ShowInspectorStillAsync(path, cycle);
        }
        catch (Exception error) when (error is ServiceException or IOException or OperationCanceledException or TimeoutException
            or ObjectDisposedException or System.Runtime.InteropServices.COMException)
        {
            if (cycle == selectionCycle && !stopped) StatusText.Text = error.Message;
            return false;
        }
    }

    private async Task<bool> ShowInspectorStillAsync(string path, int cycle, CancellationToken token = default)
    {
        var bitmap = await DecodePosterFileAsync(path, 0);
        if (cycle != selectionCycle || stopped || token.IsCancellationRequested) return false;
        SetInspectorPoster(bitmap, animate: false);
        PreviewHint.Visibility = Visibility.Collapsed;
        return true;
    }

    private async Task FocusInspectorPlaybackAsync()
    {
        if (service == null || stopped) return;
        // 主窗口变更选中项时，留住底栏试听和快速预览仍在等的兼容解码。
        var ids = new HashSet<object>();
        if (selected is { } row && ((!inspectorOffline && row.Kind is ("video" or "audio")) || inspectorPlayback?.Matches(row) == true))
            ids.Add(row.IsTrash ? (object)row.Identifier : row.Id);
        if (auditionPlayback is { } listening) ids.Add(listening.AssetId);
        if (previewLoan is { } loan) ids.Add(loan.AssetId);
        try { await service.CallAsync("playback-focus", new { ids }); }
        catch (Exception error) when (error is ObjectDisposedException or IOException or ServiceException or TimeoutException) { }
    }
    private async void OnMeshRotateClick(object sender, RoutedEventArgs args)
    {
        if (selected is not { IsTrash: false } row || !MeshRotateButton.IsEnabled) return;
        int cycle = selectionCycle, next = (meshView + 1) % 8;
        MeshRotateButton.IsEnabled = false;
        try
        {
            if (InspectorMeshTimeline.HasPose)
            {
                var previous = meshView;
                meshView = next;
                var drawn = await InspectorMeshTimeline.SeekAsync(InspectorMeshTimeline.Offset);
                if (cycle == selectionCycle && !stopped)
                {
                    if (!drawn) meshView = previous;
                    else StatusText.Text = $"模型已转动 {meshView * 45}°";
                }
                return;
            }
            var path = await ReadPosterPathAsync(row, inspectorOffline, interactive: true, meshView: next);
            if (cycle != selectionCycle || stopped) return;
            if (path == null)
            {
                StatusText.Text = "本机尚未缓存这一视角";
                return;
            }
            var image = await DecodePosterFileAsync(path, 0);
            if (cycle != selectionCycle || stopped) return;
            meshView = next;
            SetInspectorPoster(image, animate: false);
            PreviewHint.Visibility = Visibility.Collapsed;
            StatusText.Text = $"模型已转动 {meshView * 45}°";
        }
        catch (Exception error) when (error is ServiceException or IOException or OperationCanceledException or TimeoutException or System.Runtime.InteropServices.COMException)
        {
            if (cycle == selectionCycle && !stopped) StatusText.Text = error.Message;
        }
        finally
        {
            if (cycle == selectionCycle && !stopped) MeshRotateButton.IsEnabled = true;
        }
    }

    private async Task<bool> ShowMeshPoseAsync(MediaAsset row, int cycle, int clip, int offset, CancellationToken token)
    {
        var result = await service!.CallAsync("mesh-frame", new
        {
            id = row.Id, path = row.Path, root = row.Root, project_preview_revision = row.ProjectPreviewRevision,
            clip, offset_ms = offset, mesh_view = meshView, cached_only = inspectorOffline,
        }, token);
        if (cycle != selectionCycle || stopped || token.IsCancellationRequested || result["path"]?.ToString() is not { } path)
            return false;
        var bitmap = await DecodePosterFileAsync(path, 0);
        if (cycle != selectionCycle || stopped || token.IsCancellationRequested) return false;
        SetInspectorPoster(bitmap, animate: false);
        PreviewHint.Visibility = Visibility.Collapsed;
        return true;
    }

    private async void OnProjectPreviewClick(object sender, RoutedEventArgs args)
    {
        if (selected is not { Kind: "project" } row || (inspectorOffline && row.TypeLabel != "PROCREATE")) return;
        ProjectPreviewButton.Visibility = Visibility.Collapsed;
        await StartPlayerAsync(row, playNow: true);
    }

    private async Task ShowCachedInspectorVideoCoverAsync(LibraryService backend, MediaAsset row, int cycle)
    {
        using var request = CancellationTokenSource.CreateLinkedTokenSource(closing.Token);
        inspectorVideoCover = request;
        try
        {
            var cover = await ReadCachedVideoCoverAsync(backend, row, request.Token);
            if (request.IsCancellationRequested || stopped || cycle != selectionCycle ||
                cover is not { PixelWidth: > 0 } || PreviewImage.Source != null || PlayerElement?.Visibility == Visibility.Visible) return;
            SetInspectorPoster(cover, animate: false);
            if (inspectorPlayback != null) PreviewHint.Visibility = Visibility.Collapsed;
        }
        finally
        {
            if (inspectorVideoCover == request) inspectorVideoCover = null;
        }
    }

    private Task StartPlayerAsync(MediaAsset row, bool playNow = false, Func<Task<JsonNode>>? readMetadata = null,
        string? localPreview = null, bool deferMedia = false)
    {
        if (service == null) return Task.CompletedTask;
        StopPlayer(keepAudition: false);
        var playback = new PreviewPlayback(service, row, DispatcherQueue, inspectorVolume, readable: !inspectorOffline);
        inspectorPlayback = playback;
        if (playNow)
        {
            playback.SetPlaying(true);
            _ = FocusInspectorPlaybackAsync();
        }
        if (inspectorAudition)
        {
            auditionAsset = row;
            auditionPlayback = playback;
        }
        playback.FullWindow = () => inspectorPlayback == playback && PlayerElement?.IsFullWindow == true;
        playback.Preparing += message =>
        {
            if (inspectorPlayback != playback || playback == previewLoan) return;
            PreviewHint.Text = message;
            PreviewHint.Visibility = PreviewImage.Source == null ? Visibility.Visible : Visibility.Collapsed;
            StatusText.Text = message;
        };
        playback.Opened += () =>
        {
            if (stopped || playback == previewLoan) return;
            if (inspectorPlayback == playback)
            {
                inspectorCompatible = playback.Source?.Compatible == true;
                var element = AttachInspectorPlayer(playback);
                if (playback.RestoreFullWindow) element.IsFullWindow = true;
                PreviewHint.Visibility = Visibility.Collapsed;
                StatusText.Text = inspectorCompatible ? "已切换兼容播放" : "就绪";
            }
            else if (auditionPlayback == playback && auditionAsset is { } audio) ShowAuditionTray(playback, audio);

            if (auditionPlayback == playback && startAuditionWhenReady)
            {
                startAuditionWhenReady = false;
                if (quickPreview == null) playback.SetPlaying(true);
            }
        };
        playback.Started += () =>
        {
            if (inspectorPlayback == playback && auditionPlayback != playback && playback != previewLoan)
                auditionPlayback?.SetPlaying(false);
        };
        playback.Failed += detail =>
        {
            if (playback == previewLoan) return;
            if (inspectorPlayback == playback) ShowInspectorPlaybackError(detail);
            else if (auditionPlayback == playback) ClearAudition();
        };
        if (Option("--smoke-mode") is "recovery" or "stream" or "rapid-inspector")
        {
            playback.DecoderFailed += (mode, detail) => playbackSmokeErrors.Add($"{mode} · {detail}");
            simulatePlaybackFailure = playback.SimulateFailureAsync;
        }
        if (Option("--smoke-mode") is "stream" or "hevc-start" or "rapid-inspector")
        {
            playback.StartupMeasured += (stage, milliseconds) => smokeTimings[$"{row.Name} · {stage}"] = milliseconds;
            playback.OpenMeasured += (opened, sourceMs, playerMs) =>
            {
                var label = $"{row.Name} · {opened.Offset.TotalMilliseconds:F0} ms · {opened.Mode}{(opened.Cached ? "（缓存）" : "")}";
                smokeTimings[$"{label} · 读取播放源"] = sourceMs;
                smokeTimings[$"{label} · 系统播放器打开"] = playerMs;
            };
        }
        if (row.Kind == "video" && PlayerElement == null)
        {
            playback.StreamOpening += () =>
            {
                // 等分段播放源开始打开后再准备折叠的控件。
                DispatcherQueue.TryEnqueue(Microsoft.UI.Dispatching.DispatcherQueuePriority.Low, () =>
                {
                    if (!stopped && inspectorPlayback == playback && previewLoan != playback)
                        EnsureInspectorPlayer();
                });
            };
        }
        return playback.OpenAsync(readMetadata: readMetadata, localPreview: localPreview, deferMedia: deferMedia);
    }

    private MediaPlayerElement? PlayerElement;
    private InspectorTransportControls InspectorTransport => (InspectorTransportControls)PlayerElement!.TransportControls;

    private MediaPlayerElement EnsureInspectorPlayer()
    {
        if (PlayerElement is { } existing) return existing;
        // 等媒体准备完成后再创建播放器，目录和图片预览共用原有的轻量界面。
        var element = (MediaPlayerElement)((DataTemplate)RootGrid.Resources["InspectorPlayerTemplate"]).LoadContent();
        var transport = (InspectorTransportControls)element.TransportControls;
        element.RegisterPropertyChangedCallback(MediaPlayerElement.IsFullWindowProperty,
            (_, _) => transport.SetFullWindow(element.IsFullWindow));
        InspectorPlayerHost.Children.Add(element);
        return PlayerElement = element;
    }

    private MediaPlayerElement AttachInspectorPlayer(PreviewPlayback playback)
    {
        var element = EnsureInspectorPlayer();
        element.PosterSource = selected is { Kind: "video" } asset && playback.Matches(asset)
            ? PreviewImage.Source as BitmapSource ?? element.PosterSource ?? asset.Poster : null;
        if (element.MediaPlayer != playback.Player) element.SetMediaPlayer(playback.Player);
        InspectorTransport.UseTimeline(playback);
        element.Visibility = Visibility.Visible;
        SetInspectorPoster(null);
        element.Opacity = 1;
        element.IsHitTestVisible = true;
        return element;
    }

    private void ShowInspectorPlaybackError(string detail)
    {
        StopPlayer(keepAudition: false);
        PreviewHint.Text = "暂时无法播放此素材";
        PreviewHint.Visibility = Visibility.Visible;
        if (selected is { Kind: "project" } row && (!inspectorOffline || row.TypeLabel == "PROCREATE"))
            ProjectPreviewButton.Visibility = Visibility.Visible;
        StatusText.Text = PreviewHint.Text;
        ShowNotice("无法播放：" + detail, InfoBarSeverity.Warning);
    }

    private void HideInspectorPlayer()
    {
        if (PlayerElement == null) return;
        PlayerElement.IsFullWindow = false;
        PlayerElement.Visibility = Visibility.Collapsed;
        InspectorTransport.UseTimeline(null);
        PlayerElement.SetMediaPlayer(null);
        PlayerElement.PosterSource = null;
    }

    private void StopPlayer(bool keepAudition = true)
    {
        inspectorCompatible = false;
        HideInspectorPlayer();
        if (inspectorPlayback is not { } playback) return;
        inspectorPlayback = null;
        inspectorVolume = playback.Player?.Volume ?? inspectorVolume;
        if (playback == auditionPlayback && keepAudition && !stopped && auditionAsset is { } asset && !AssetIsOffline(asset))
        {
            if (playback.Player != null) ShowAuditionTray(playback, asset);
        }
        else if (playback == auditionPlayback) ClearAudition();
        else if (playback != previewLoan) playback.Dispose();
    }

    private void TogglePlayback()
    {
        if (inspectorPlayback is not { } playback) return;
        if (playback == previewLoan) quickPreview?.Activate();
        else playback.SetPlaying(!playback.Playing);
    }

    private async void OnAssetDoubleTapped(object sender, DoubleTappedRoutedEventArgs args)
    {
        if (args.PointerDeviceType == Microsoft.UI.Input.PointerDeviceType.Mouse) return;
        if (FindParent<Button>(args.OriginalSource, ActiveView) != null) return;
        var view = ActiveView;
        if (FindParent<SelectorItem>(args.OriginalSource, view) is not { } container ||
            collection?.LoadedAt(view.IndexFromContainer(container)) is not { } row || loading || stopped) return;
        args.Handled = true;
        SelectLoadedAsset(row, additive: false);
        await OpenQuickPreviewAsync();
    }
    private async void ToggleFavorite(object sender, RoutedEventArgs args) => await SetFavoriteAsync(FavoriteButton.IsChecked == true);

    private async Task SetFavoriteAsync(bool favorite)
    {
        if (selected is not { IsTrash: false } row || chosen.Count > 1) return;
        await SetAssetFavoriteAsync(row, favorite);
    }

    private async void ToggleCardFavorite(object sender, RoutedEventArgs args)
    {
        if (sender is Button { Tag: MediaAsset { Loaded: true, IsTrash: false } row })
            await SetAssetFavoriteAsync(row, !row.Favorite);
    }

    private async Task SetAssetFavoriteAsync(MediaAsset row, bool favorite)
    {
        if (service == null) return;
        try { await service.ActionAsync("update", new { id = row.Id, favorite, expected_paths = ExpectedPaths([row]) }); await ReloadAsync(); }
        catch (Exception error) { if (selected?.Path == row.Path) FavoriteButton.IsChecked = row.Favorite; ShowNotice(error.Message, InfoBarSeverity.Error); }
    }
    private async void OpenOriginal(object sender, RoutedEventArgs args) => await OpenAssetAsync("open");
    private async void RevealOriginal(object sender, RoutedEventArgs args) => await OpenAssetAsync("reveal");
    private async Task OpenAssetAsync(string action, MediaAsset? asset = null)
    {
        var row = asset ?? selected;
        if (row == null || row.IsTrash || service == null) return;
        if (AssetIsOffline(row)) { ShowNotice("原文件暂不可访问，请检查素材库是否已连接。", InfoBarSeverity.Warning); return; }
        var measureOpen = Option("--smoke-mode") == "input" && action == "open";
        if (measureOpen && Option("--smoke-launch-original") != "enabled")
        {
            smokeOpenedOriginal = row.Path;
            smokeOriginalOpenCount++;
            return;
        }
        try
        {
            await service.ActionAsync(action, new { id = row.Id, expected_paths = ExpectedPaths([row]) });
            if (measureOpen)
            {
                smokeOpenedOriginal = row.Path;
                smokeOriginalOpenCount++;
            }
        }
        catch (Exception error) { ShowNotice(error.Message, InfoBarSeverity.Error); }
    }
    private async Task RecycleAsync()
    {
        var rows = chosen.Values.Where(row => !row.IsTrash).ToArray();
        if (rows.Length == 0) return;
        var dialog = new ContentDialog { XamlRoot = RootGrid.XamlRoot, Title = $"将 {rows.Length} 个素材移入回收站？", Content = "原文件会移入素材库的共享回收站，同事也会看到这项变更。", PrimaryButtonText = "移入回收站", CloseButtonText = "取消" };
        if (await dialog.ShowAsync() == ContentDialogResult.Primary) await RecycleRowsAsync(rows);
    }
    private async void RecycleSelection(object sender, RoutedEventArgs args) => await RecycleAsync();
    private async Task RecycleRowsAsync(MediaAsset[] rows)
    {
        if (service == null) return;
        ReleasePreviewBeforeMutation();
        try { var result = await service.ActionAsync("recycle", new { ids = rows.Select(row => row.Id).ToArray(), expected_paths = ExpectedPaths(rows) }); ReportAction(result); await ReloadAsync(); }
        catch (Exception error) { ShowNotice(error.Message, InfoBarSeverity.Error); }
    }
    private async void RestoreItems(object sender, RoutedEventArgs args) => await RestoreRowsAsync(chosen.Values.Where(row => row.IsTrash).ToArray());
    private async Task RestoreRowsAsync(MediaAsset[] rows)
    {
        if (service == null || rows.Length == 0) return;
        if (quickPreview?.Asset is { IsTrash: true } preview && rows.Any(row => row.Path == preview.Path)) quickPreview.Close();
        ReleasePreviewBeforeMutation();
        try { var result = await service.ActionAsync("restore", new { items = rows.Select(row => new { id = row.Identifier, root = row.Root }).ToArray() }); ReportAction(result); await ReloadAsync(); }
        catch (Exception error) { ShowNotice(error.Message, InfoBarSeverity.Error); }
    }
    private void ReleasePreviewBeforeMutation()
    {
        ClearAudition();
        selectionCycle++;
        selected = null;
        InspectorMeshTimeline.Reset();
        UpdateWatchedPreviewFiles();
        StopPlayer(keepAudition: false);
        SetInspectorPoster(null);
    }
    private void ReportAction(JsonNode result)
    {
        if (result["errors"] is JsonArray { Count: > 0 } errors) ShowNotice(string.Join("；", errors.Select(error => error?["error"]?.ToString())), InfoBarSeverity.Warning);
    }
    private async Task RenameSelectedAsync()
    {
        if (chosen.Count != 1 || selected is not { Loaded: true, IsTrash: false } row ||
            AssetIsOffline(row) || service == null || stopped || scanning || loading ||
            tagOperationRunning || renameAssetDialog != null) return;
        var current = service;
        var stem = Path.GetFileNameWithoutExtension(row.Name);
        var extension = Path.GetExtension(row.Name);
        var input = new TextBox { Name = "RenameAssetInput", Header = "文件名", Text = stem, MaxLength = 255 };
        var errorText = new TextBlock { TextWrapping = TextWrapping.Wrap, Visibility = Visibility.Collapsed };
        var content = new StackPanel { Spacing = 8, Children = { input } };
        if (extension.Length > 0) content.Children.Add(new TextBlock { Text = $"保留扩展名 {extension}" });
        content.Children.Add(errorText);
        var dialog = new ContentDialog
        {
            XamlRoot = RootGrid.XamlRoot, Title = "重命名素材", Content = content,
            PrimaryButtonText = "重命名", CloseButtonText = "取消",
            DefaultButton = ContentDialogButton.Primary, IsPrimaryButtonEnabled = false
        };
        input.TextChanged += (_, _) =>
        {
            dialog.IsPrimaryButtonEnabled = !string.IsNullOrWhiteSpace(input.Text) && input.Text != stem;
            errorText.Visibility = Visibility.Collapsed;
        };
        dialog.Opened += (_, _) => { input.Focus(FocusState.Programmatic); input.SelectAll(); };
        string? renamedPath = null;
        string? warning = null;
        dialog.PrimaryButtonClick += async (_, args) =>
        {
            var deferral = args.GetDeferral();
            input.IsEnabled = dialog.IsPrimaryButtonEnabled = false;
            try
            {
                if (auditionAsset?.Path == row.Path) ClearAudition();
                if (selected?.Path == row.Path) StopPlayer();
                var response = await current.ActionAsync("rename", new { id = row.Id, path = row.Path, stem = input.Text });
                renamedPath = response["path"]?.GetValue<string>();
                warning = response["warning"]?.GetValue<string>();
            }
            catch (Exception error)
            {
                args.Cancel = true;
                errorText.Text = error.Message;
                errorText.Visibility = Visibility.Visible;
                input.IsEnabled = dialog.IsPrimaryButtonEnabled = true;
            }
            finally { deferral.Complete(); }
        };
        renameAssetDialog = dialog;
        try { await dialog.ShowAsync(); }
        finally { renameAssetDialog = null; }
        if (renamedPath == null || stopped) return;
        if (drafts.Remove(DraftKey(row), out var draft)) drafts[row.Identifier + "\0" + renamedPath] = draft;
        var paths = new Dictionary<string, string>(StringComparer.Ordinal) { [row.Path] = renamedPath };
        history.RemapSelection(paths);
        var state = CaptureRoute().RemapSelection(paths) with { ActivePath = renamedPath, SelectedPaths = [renamedPath] };
        await ReloadAsync(state);
        if (warning is { Length: > 0 }) ShowNotice(warning, InfoBarSeverity.Warning);
        else if (!stopped) StatusText.Text = $"已重命名为 {Path.GetFileName(renamedPath)}";
    }

    private async void OnAssetContext(UIElement sender, ContextRequestedEventArgs args)
    {
        lastAssetClick = null;
        var revision = ++assetContextRevision;
        var view = ActiveView;
        if (sender != view || loading || stopped) return;
        var hasPosition = args.TryGetPosition(view, out var point);
        var container = hasPosition ? AssetContainerAt(view, args.OriginalSource, point)
            : FindParent<SelectorItem>(args.OriginalSource, view);
        var index = container == null ? -1 : view.IndexFromContainer(container);
        var data = collection;
        var row = data?.LoadedAt(index) ?? (hasPosition ? null : selected);
        if (index >= 0) CancelSelectionRead();
        if (row == null && data != null && index >= 0 && index < data.Count && !loading)
        {
            args.Handled = true;
            try
            {
                var result = await data.ReadPositionsAsync([index], closing.Token);
                if (stopped || loading || revision != assetContextRevision || data != collection || view != ActiveView) return;
                row = result.FirstOrDefault();
            }
            catch (OperationCanceledException) { return; }
            catch (Exception error) { ShowNotice(error.Message, InfoBarSeverity.Warning); return; }
        }
        if (Option("--smoke-mode") == "input")
        {
            var first = view.ContainerFromIndex(0) as FrameworkElement;
            var bounds = first?.TransformToVisual(view).TransformBounds(new Windows.Foundation.Rect(0, 0, first.ActualWidth, first.ActualHeight));
            smokeContextTarget = $"{point} / {bounds} / {args.OriginalSource?.GetType().Name} / {index} / {row?.Name}: {row?.Loaded}";
        }
        if (row == null || !row.Loaded)
        {
            ShowViewContext(sender, args);
            return;
        }
        if (!chosen.ContainsKey(row.Path))
        {
            rangeAnchor = row.Index;
            SelectLoadedAsset(row, additive: false);
        }
        else if (selected?.Path != row.Path) { CancelSelectionRead(); RenderSelection(row); }
        if (hasPosition) container?.Focus(FocusState.Pointer);
        var rows = chosen.Values.ToArray();
        var filesAvailable = rows.All(item => !item.IsTrash && !AssetIsOffline(item));
        var menu = new MenuFlyout();
        void Add(string text, Symbol symbol, Action action, bool enabled = true, string? shortcut = null)
        {
            var item = new MenuFlyoutItem { Text = text, Icon = new SymbolIcon(symbol), IsEnabled = enabled };
            if (shortcut != null) item.KeyboardAcceleratorTextOverride = shortcut;
            item.Click += (_, _) => action(); menu.Items.Add(item);
        }
        if (row.IsTrash)
        {
            Add("快速预览", Symbol.View, () => _ = OpenQuickPreviewAsync());
            Add("还原", Symbol.Undo, () => RestoreItems(this, new RoutedEventArgs()));
            Add("彻底删除…", Symbol.Delete, () => _ = ConfirmPurgeAsync());
        }
        else
        {
            if (rows.Length == 1)
            {
                Add("打开原文件", Symbol.OpenFile, () => _ = OpenAssetAsync("open", row), filesAvailable, "Enter");
                Add("打开方式…", Symbol.OpenWith, () => _ = OpenWithAsync(row), filesAvailable);
            }
            Add("快速预览", Symbol.View, () => _ = OpenQuickPreviewAsync());
            if (rows.Length == 1 && row.Kind == "audio")
                Add("试听音频", Symbol.Play, AuditionAudio, filesAvailable);
            menu.Items.Add(new MenuFlyoutSeparator());
            Add("复制", Symbol.Copy, () => _ = CopyOriginalFilesAsync(rows), filesAvailable, "Ctrl+C");
            Add("复制文件路径", Symbol.Copy, CopySelectedPaths);
            if (rows.Length == 1)
            {
                Add("重命名…", Symbol.Rename, () => _ = RenameSelectedAsync(), filesAvailable, "F2");
                Add("在资源管理器中显示", Symbol.Folder, () => _ = OpenAssetAsync("reveal", row), filesAvailable);
                Add("在素材库中定位", Symbol.Find, () => _ = LocateSourceFolderAsync(row));
            }
            var directories = rows.GroupBy(item => Path.GetDirectoryName(item.Path) ?? "", StringComparer.Ordinal).ToArray();
            if (directories.Length == 1)
                Add("显示更多选项", Symbol.More, () => _ = ShowWindowsFileMenuAsync(rows, revision, data), filesAvailable);
            else if (directories.Length > 1)
            {
                // Windows 的文件菜单要求同目录选择。混合目录时按目录传入完整的那组原文件。
                var more = new MenuFlyoutSubItem { Text = "按文件夹显示更多选项", Icon = new SymbolIcon(Symbol.More), IsEnabled = filesAvailable };
                foreach (var directory in directories)
                {
                    var group = directory.ToArray();
                    var groupMenu = new MenuFlyoutItem { Text = $"{directory.Key} · {group.Length:N0} 项", CommandParameter = directory.Key };
                    groupMenu.Click += async (_, _) => await ShowWindowsFileMenuAsync(group, revision, data);
                    more.Items.Add(groupMenu);
                }
                menu.Items.Add(more);
            }
            menu.Items.Add(new MenuFlyoutSeparator());
            if (chosen.Count == 1) Add(row.Favorite ? "取消收藏" : "收藏", Symbol.Favorite, ToggleSelectedFavorite);
            var tagActions = new MenuFlyoutSubItem { Text = "标签", Icon = new SymbolIcon(Symbol.Tag) };
            FillTagActions(tagActions.Items);
            menu.Items.Add(tagActions);
            var ratingActions = new MenuFlyoutSubItem { Text = "评分", Icon = new SymbolIcon(Symbol.Like) };
            FillRatingMenu(ratingActions.Items);
            menu.Items.Add(ratingActions);
            menu.Items.Add(new MenuFlyoutSeparator());
            Add("移入回收站", Symbol.Delete, () => _ = RecycleAsync(), filesAvailable);
        }
        args.Handled = true;
        if (hasPosition) menu.ShowAt(view, new FlyoutShowOptions { Position = point });
        else menu.ShowAt(container ?? view.ContainerFromIndex(row.Index) as FrameworkElement ?? (FrameworkElement)view);
    }

    private async Task OpenWithAsync(MediaAsset row)
    {
        try
        {
            var file = await Windows.Storage.StorageFile.GetFileFromPathAsync(row.Path);
            await Launcher.LaunchFileAsync(file, new LauncherOptions { DisplayApplicationPicker = true });
        }
        catch (Exception error) { ShowNotice(error.Message, InfoBarSeverity.Error); }
    }

    private async Task CopyOriginalFilesAsync(MediaAsset[] rows)
    {
        if (rows.Length == 0 || rows.Any(row => row.IsTrash || AssetIsOffline(row))) return;
        try
        {
            if (Option("--smoke-mode") == "input") smokeFileCopy = "复制已开始";
            var files = new List<Windows.Storage.IStorageItem>(rows.Length);
            foreach (var row in rows) files.Add(await Windows.Storage.StorageFile.GetFileFromPathAsync(row.Path));
            var data = new DataPackage { RequestedOperation = DataPackageOperation.Copy };
            data.SetStorageItems(files);
            Clipboard.SetContent(data);
            Clipboard.Flush();
            if (Option("--smoke-mode") == "input")
                smokeCopiedFiles = (await Clipboard.GetContent().GetStorageItemsAsync()).Count;
        }
        catch (Exception error)
        {
            if (Option("--smoke-mode") == "input") smokeFileCopy = error.Message;
            ShowNotice(error.Message, InfoBarSeverity.Error);
        }
    }

    private async Task ShowWindowsFileMenuAsync(MediaAsset[] rows, int revision, CatalogCollection? source)
    {
        bool IsCurrent() => !stopped && !loading && revision == assetContextRevision && source == collection &&
            rows.All(row => chosen.TryGetValue(row.Path, out var selectedRow) && selectedRow.CacheKey == row.CacheKey);
        try
        {
            var paths = rows.Select(row => row.Path).ToArray();
            var owner = WinRT.Interop.WindowNative.GetWindowHandle(this);
            await WindowsFileMenu.ShowAsync(owner, paths, IsCurrent, cancellation: closing.Token);
        }
        catch (OperationCanceledException) { }
        catch (Exception error) { if (IsCurrent()) ShowNotice(error.Message, InfoBarSeverity.Error); }
    }

    private void CopySelectedPaths()
    {
        if (chosen.Count == 0 || route.Mode == "trash") return;
        var data = new DataPackage();
        data.SetText(string.Join(Environment.NewLine, chosen.Keys));
        Clipboard.SetContent(data);
    }

    private void ToggleSelectedFavorite()
    {
        if (selected is not { IsTrash: false } row || chosen.Count != 1) return;
        FavoriteButton.IsChecked = !row.Favorite;
        ToggleFavorite(this, new RoutedEventArgs());
    }
}

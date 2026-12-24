using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Media.Imaging;
using Windows.Media.Playback;
using Windows.System;

namespace MaterialCenter.WinUI;

internal sealed class QuickPreviewWindow : Window
{
    private readonly LibraryService service;
    private readonly Func<int, Task> move;
    private readonly Func<int, Task> jump;
    private readonly Func<MediaAsset, Task> openOriginal;
    private readonly Func<MediaAsset, Task<JsonNode>> readMetadata;
    private readonly Func<Task> refreshLibrary;
    private readonly Func<MediaAsset, Task> restore;
    private readonly Func<MediaAsset, bool, PreviewPlayback?> borrowPlayback;
    private readonly Action<PreviewPlayback, bool, string?> returnPlayback;
    private readonly TextBlock title = new() { FontSize = 16, TextTrimming = TextTrimming.CharacterEllipsis, VerticalAlignment = VerticalAlignment.Center };
    private readonly TextBlock position = new() { VerticalAlignment = VerticalAlignment.Center };
    private readonly TextBlock hint = new() { HorizontalAlignment = HorizontalAlignment.Center, VerticalAlignment = VerticalAlignment.Center, Foreground = new SolidColorBrush(Microsoft.UI.Colors.White) };
    private readonly Image image = new() { Stretch = Stretch.Uniform };
    private readonly MediaPlayerElement media = new()
    {
        AreTransportControlsEnabled = true, Visibility = Visibility.Collapsed,
        TransportControls = new InspectorTransportControls()
    };
    private readonly Button previous = CreateButton("上一项", "\uE72B");
    private readonly Button next = CreateButton("下一项", "\uE72A");
    private readonly Button open = new() { Content = "打开原文件" };
    private readonly Button detailsButton = new() { Content = "详情" };
    private readonly Button meshRotate = CreateButton("顺时针转动模型 45 度", "\uE7AD");
    private readonly Button projectVideoButton = new() { Content = "播放绘制过程", Visibility = Visibility.Collapsed,
        HorizontalAlignment = HorizontalAlignment.Center, VerticalAlignment = VerticalAlignment.Bottom, Margin = new Thickness(12) };
    private readonly ScrollViewer imageArea;
    private readonly DocumentPageNavigation documentPages = new();
    private readonly PhotoshopLayerNavigation photoshopLayers = new();
    private readonly AfterEffectsTimeline afterEffects = new();
    private readonly PremiereTimeline premiere = new();
    private readonly MeshAnimationTimeline meshTimeline = new();
    private readonly AnimatedImageButton animationButton = new() { HorizontalAlignment = HorizontalAlignment.Right,
        VerticalAlignment = VerticalAlignment.Bottom, Margin = new Thickness(12) };
    private readonly StackPanel nearby = new() { Orientation = Orientation.Horizontal, Spacing = 6 };
    private readonly ScrollViewer nearbyScroll;
    private const double NearbyStride = 100;
    private readonly List<(MediaAsset Asset, Image Image, Button Button)> nearbyPosters = [];
    private int? nearbyCenterOrdinal;
    private int? nearbySelectedOrdinal;
    private Func<MediaAsset, bool>? nearbyOffline;
    private CancellationTokenSource? reading;
    private CancellationTokenSource? nearbyReading;
    private PreviewPlayback? playback;
    private PreviewPlayback? warmNeighbor;
    private readonly DispatcherTimer neighborDelay = new() { Interval = TimeSpan.FromMilliseconds(450) };
    private int attemptedNeighborVersion = -1;
    private int browseDirection = 1;
    private bool borrowed;
    private MediaPlayer? player => playback?.Player;
    private bool closed;
    private bool assetOffline;
    private int meshView;
    private int assetVersion;
    private ContentDialog? detailsDialog;
    private double volume = 1;
    internal MediaAsset? Asset { get; private set; }
    internal bool StillImageReady => image.Source is BitmapImage { PixelWidth: > 0 };
    internal MediaPlayer? ActivePlayer => player;
    internal MediaPlayer? PreparedNeighborPlayer => warmNeighbor is { Ready: true } state ? state.Player : null;
    internal string? PreparedNeighborLease => warmNeighbor?.Source?.Lease;
    internal string? ActivePlaybackLease => playback?.Source?.Lease;
    internal Action<MediaAsset, PreviewPlayback>? ObservePlayback { private get; set; }
    internal TimeSpan PlaybackPosition => playback?.Position ?? TimeSpan.Zero;
    internal Slider? SourceTimeline => ((InspectorTransportControls)media.TransportControls).SourceTimeline;
    internal string PreviewMessage => hint.Text;
    internal bool Compatible { get; private set; }
    internal IReadOnlyList<int> NearbyIndices { get; private set; } = [];
    internal bool NearbyImageReady => nearbyPosters.Any(item => item.Image.Source is BitmapImage { PixelWidth: > 0 });
    internal DocumentPageNavigation DocumentPages => documentPages;
    internal PhotoshopLayerNavigation PhotoshopLayers => photoshopLayers;
    internal AfterEffectsTimeline EffectTimeline => afterEffects;
    internal PremiereTimeline EditingTimeline => premiere;
    internal AnimatedImageButton AnimationButton => animationButton;
    internal bool CanPlayProjectVideo => projectVideoButton.Visibility == Visibility.Visible;
    internal bool CanRotateMesh => meshRotate.Visibility == Visibility.Visible && meshRotate.IsEnabled;
    internal int MeshView => meshView;
    internal MeshAnimationTimeline AnimationTimeline => meshTimeline;
    internal (int Width, int Height) StillImageSize => image.Source is BitmapImage bitmap ? (bitmap.PixelWidth, bitmap.PixelHeight) : default;

    public QuickPreviewWindow(LibraryService service, ElementTheme theme, Func<int, Task> move, Func<int, Task> jump,
        Func<MediaAsset, Task> openOriginal, Func<MediaAsset, Task<JsonNode>> readMetadata,
        Func<Task> refreshLibrary, Func<MediaAsset, Task> restore,
        Func<MediaAsset, bool, PreviewPlayback?> borrowPlayback, Action<PreviewPlayback, bool, string?> returnPlayback)
    {
        this.service = service;
        this.move = move;
        this.jump = jump;
        this.openOriginal = openOriginal;
        this.readMetadata = readMetadata;
        this.refreshLibrary = refreshLibrary;
        this.restore = restore;
        this.borrowPlayback = borrowPlayback;
        this.returnPlayback = returnPlayback;
        Title = "素材快速预览";
        SystemBackdrop = new MicaBackdrop();
        WindowSizing.Resize(this, new Windows.Graphics.SizeInt32(1000, 730));

        var root = new Grid { RequestedTheme = theme, Padding = new Thickness(14), RowSpacing = 10 };
        root.RowDefinitions.Add(new() { Height = new(1, GridUnitType.Star) });
        root.RowDefinitions.Add(new() { Height = GridLength.Auto });
        root.RowDefinitions.Add(new() { Height = GridLength.Auto });
        root.RowDefinitions.Add(new() { Height = GridLength.Auto });
        var stage = new Grid { Background = new SolidColorBrush(Windows.UI.Color.FromArgb(255, 24, 24, 24)), CornerRadius = new CornerRadius(8) };
        imageArea = new ScrollViewer { Content = image, ZoomMode = ZoomMode.Enabled, MinZoomFactor = 1, MaxZoomFactor = 8 };
        imageArea.SizeChanged += (_, args) => { image.Width = args.NewSize.Width; image.Height = args.NewSize.Height; };
        stage.Children.Add(imageArea);
        stage.Children.Add(media);
        stage.Children.Add(hint);
        stage.Children.Add(animationButton);
        stage.Children.Add(projectVideoButton);
        meshRotate.HorizontalAlignment = HorizontalAlignment.Right;
        meshRotate.VerticalAlignment = VerticalAlignment.Bottom;
        meshRotate.Margin = new Thickness(12);
        meshRotate.Visibility = Visibility.Collapsed;
        stage.Children.Add(meshRotate);
        root.Children.Add(stage);
        Grid.SetRow(documentPages, 1);
        root.Children.Add(documentPages);
        Grid.SetRow(photoshopLayers, 1);
        root.Children.Add(photoshopLayers);
        Grid.SetRow(afterEffects, 1);
        root.Children.Add(afterEffects);
        Grid.SetRow(premiere, 1);
        root.Children.Add(premiere);
        Grid.SetRow(meshTimeline, 1);
        root.Children.Add(meshTimeline);

        var bar = new Grid { ColumnSpacing = 8 };
        foreach (var width in new[] { GridLength.Auto, GridLength.Auto, new GridLength(1, GridUnitType.Star), GridLength.Auto, GridLength.Auto, GridLength.Auto })
            bar.ColumnDefinitions.Add(new() { Width = width });
        foreach (var element in new FrameworkElement[] { previous, next, title, position, detailsButton, open })
        {
            Grid.SetColumn(element, bar.Children.Count);
            bar.Children.Add(element);
        }
        Grid.SetRow(bar, 2);
        root.Children.Add(bar);
        nearbyScroll = new ScrollViewer
        {
            Content = nearby, HorizontalScrollBarVisibility = ScrollBarVisibility.Auto,
            HorizontalScrollMode = ScrollMode.Enabled, VerticalScrollBarVisibility = ScrollBarVisibility.Disabled,
            Visibility = Visibility.Collapsed
        };
        AutomationProperties.SetName(nearbyScroll, "附近素材");
        nearbyScroll.ViewChanged += (_, args) => { if (!args.IsIntermediate) LoadVisibleNearbyPosters(); };
        nearbyScroll.LayoutUpdated += OnNearbyLayoutUpdated;
        Grid.SetRow(nearbyScroll, 3);
        root.Children.Add(nearbyScroll);
        Content = root;

        previous.Click += async (_, _) => await this.move(-1);
        next.Click += async (_, _) => await this.move(1);
        open.Click += async (_, _) => { if (Asset is { IsTrash: false } row) await this.openOriginal(row); };
        detailsButton.Click += async (_, _) => await ShowDetailsAsync();
        projectVideoButton.Click += async (_, _) => await PlayProjectVideoAsync();
        meshRotate.Click += async (_, _) => await RotateMeshAsync();
        root.PreviewKeyDown += OnKey;
        neighborDelay.Tick += (_, _) => { neighborDelay.Stop(); WarmNeighbor(); };
        Closed += (_, _) =>
        {
            closed = true;
            StopWarmingNeighbor();
            documentPages.Reset();
            photoshopLayers.Reset();
            afterEffects.Reset();
            premiere.Reset();
            animationButton.Reset();
            meshTimeline.Reset();
            detailsDialog?.Hide();
            reading?.Cancel();
            nearbyReading?.Cancel();
            _ = FocusPostersAsync("quick-focus", []);
            _ = FocusPostersAsync("quick-nearby-focus", []);
            ReleasePlayer(closingPreview: true);
            image.Source = null;
        };
    }

    private static Button CreateButton(string name, string glyph)
    {
        var button = new Button { Content = new FontIcon { Glyph = glyph, FontSize = 16 }, Width = 36, Height = 36, Padding = new Thickness(0) };
        AutomationProperties.SetName(button, name);
        ToolTipService.SetToolTip(button, name);
        return button;
    }

    public async Task ShowAssetAsync(MediaAsset row, int length, bool offline, TimeSpan? startAt = null,
        bool retainNearby = false, bool navigating = false)
    {
        if (closed) return;
        if (!offline && playback?.Matches(row) == true && (startAt is null || playback.Ready))
        {
            Asset = row;
            SetPosition(row.Index, length);
            SelectNearby(row.Index);
            if (startAt is { } target)
            {
                await playback.SeekAsync(target);
                playback.SetPlaying(true);
            }
            return;
        }
        reading?.Cancel();
        neighborDelay.Stop();
        if (warmNeighbor is { } warming && (offline || startAt != null || !retainNearby || !warming.Matches(row)))
            StopWarmingNeighbor();
        if (navigating && Asset is { } prior && row.Index != prior.Index)
            browseDirection = Math.Sign(row.Index - prior.Index);
        else if (!navigating) browseDirection = 1;
        using var request = new CancellationTokenSource();
        reading = request;
        Asset = row;
        assetOffline = offline;
        var version = ++assetVersion;
        documentPages.Reset();
        photoshopLayers.Reset();
        afterEffects.Reset();
        premiere.Reset();
        animationButton.Reset();
        meshTimeline.Reset();
        projectVideoButton.Visibility = Visibility.Collapsed;
        meshView = 0;
        meshRotate.IsEnabled = true;
        meshRotate.Visibility = Visibility.Collapsed;
        if (retainNearby) SelectNearby(row.Index);
        else
        {
            nearbyReading?.Cancel();
            _ = FocusPostersAsync("quick-nearby-focus", []);
            nearby.Children.Clear();
            nearbyPosters.Clear();
            nearbyCenterOrdinal = nearbySelectedOrdinal = null;
            nearbyOffline = null;
            NearbyIndices = [];
            nearbyScroll.Visibility = Visibility.Collapsed;
        }
        title.Text = row.Name;
        SetPosition(row.Index, length);
        open.Visibility = row.IsTrash ? Visibility.Collapsed : Visibility.Visible;
        open.IsEnabled = !offline;
        ReleasePlayer();
        image.Source = null;
        imageArea.ChangeView(0, 0, 1, true);
        hint.Text = "正在读取预览…";
        ToolTipService.SetToolTip(hint, null);
        photoshopLayers.Configure(row, service, offline, quick: true, path => ShowStillAsync(path, version));
        ImageSource? projectCover = null;
        string? projectHint = null;
        async Task<bool> ShowProjectFrame(string path, CancellationToken token)
        {
            var cover = image.Source;
            var message = hint.Text;
            if (!await ShowStillAsync(path, version, token)) return false;
            ReleasePlayer();
            if (!afterEffects.HasFrame && !premiere.HasFrame) (projectCover, projectHint) = (cover, message);
            return true;
        }
        void RestoreProjectCover()
        {
            if (closed || version != assetVersion) return;
            image.Source = projectCover;
            hint.Text = projectHint ?? "";
        }
        async Task<bool> PlayProjectPreviewAsync(string path, CancellationToken token)
        {
            if (closed || version != assetVersion || token.IsCancellationRequested) return false;
            if (!afterEffects.HasFrame && !premiere.HasFrame && playback == null) (projectCover, projectHint) = (image.Source, hint.Text);
            ReleasePlayer();
            var current = new PreviewPlayback(service, row, DispatcherQueue, volume, quick: true);
            AttachPlayback(current, isBorrowed: false);
            current.SetPlaying(true);
            await current.OpenAsync(localPreview: path);
            if (token.IsCancellationRequested && current == playback) ReleasePlayer();
            return !closed && version == assetVersion && !token.IsCancellationRequested;
        }
        void StopProjectPreview() { ReleasePlayer(); RestoreProjectCover(); }
        afterEffects.Configure(row, service, offline, quick: true, ShowProjectFrame, RestoreProjectCover,
            PlayProjectPreviewAsync, StopProjectPreview);
        premiere.Configure(row, service, offline, quick: true, ShowProjectFrame, RestoreProjectCover,
            PlayProjectPreviewAsync, StopProjectPreview);
        try
        {
            var playable = !offline && row.Kind is "video" or "audio";
            if (playable && row.Kind == "video")
            {
                image.Source = row.Poster is { PixelWidth: > 0 } cover ? cover
                    : nearbyPosters.FirstOrDefault(item => item.Asset.CacheKey == row.CacheKey).Image?.Source;
                if (image.Source != null) hint.Text = "";
                else if (!row.IsTrash) _ = ShowCachedVideoCoverAsync(row, version, request.Token);
            }
            var borrowing = borrowPlayback(row, playable && startAt is null);
            if (navigating && playable && borrowing == null && warmNeighbor == null)
            {
                // 先切换标题和本机封面。快速连按时只为最终停留的位置启动解码。
                await Task.Delay(PreviewPlayback.NavigationSettleMilliseconds, request.Token);
            }
            if (borrowing is { } shared)
            {
                StopWarmingNeighbor();
                AttachPlayback(shared, isBorrowed: true);
                ShowPlayback();
                shared.SetPlaying(true);
            }
            object? playbackId = playable ? row.IsTrash ? (object)row.Identifier : row.Id : null;
            var focus = FocusPostersAsync("quick-focus", row.IsTrash ? [] : [row.Id], request.Token, playbackId);
            if (!playable) await focus;
            request.Token.ThrowIfCancellationRequested();
            if (playable)
            {
                if (playback == null)
                {
                    if (warmNeighbor is { } prepared && prepared.Matches(row))
                    {
                        warmNeighbor = null;
                        prepared.Failed -= OnWarmNeighborFailed;
                        AttachPlayback(prepared, isBorrowed: false);
                        ShowPlayback();
                        await prepared.PlayWarmPlayerAsync(volume);
                    }
                    else
                    {
                        var current = new PreviewPlayback(service, row, DispatcherQueue, volume, quick: true);
                        AttachPlayback(current, isBorrowed: false);
                        await current.OpenAsync(startAt, row.Kind == "video"
                            ? () => row.Metadata is { } cached ? Task.FromResult(cached) : readMetadata(row)
                            : null);
                    }
                }
                return;
            }
            var result = await service.CallAsync("poster", new
            {
                id = row.IsTrash ? (object)row.Identifier : row.Id, path = row.Path, root = row.Root,
                trash = row.IsTrash, cached_only = offline, interactive = true, quick = true
            }, request.Token);
            if (closed || request.IsCancellationRequested) return;
            if (photoshopLayers.SelectedLayer >= 0 || afterEffects.HasFrame || premiere.HasFrame) return;
            if (result["path"] is not { } responsePath)
            {
                hint.Text = assetOffline ? "目录离线 · 暂无本机预览"
                    : row.TypeLabel is "INDD" or "INDT" ? "可在 InDesign 的文件处理设置中启用保存页面预览"
                    : row.TypeLabel == "IDML" ? "可用 InDesign 生成页面预览"
                    : "暂无可用预览";
                if (!row.SupportsDocumentPages && row.TypeLabel != "PROCREATE") return;
            }
            else
            {
                var path = responsePath.ToString();
                image.Source = new BitmapImage { DecodePixelWidth = 1600, UriSource = new Uri(path) };
                hint.Text = "";
            }
            if (row.SupportsDocumentPages || row.SupportsImageAnimation || row.TypeLabel == "PROCREATE" || row.SupportsMeshPreview)
            {
                var metadata = (row.SupportsDocumentPages || row.TypeLabel == "PROCREATE" ? null : row.Metadata) ?? await readMetadata(row);
                if (!closed && !request.IsCancellationRequested && version == assetVersion)
                {
                    documentPages.Configure(row, metadata, page => ShowDocumentPageAsync(row, version, page),
                        cancellation => service.PrepareDocumentPreviewAsync(row, cancellation),
                        (scene, token) => service.CallAsync("animate-frames", new
                        {
                            id = row.Id, path = row.Path, root = row.Root, scene, cached_only = assetOffline, quick = true
                        }, token),
                        (scene, frame) => ShowDocumentPageAsync(row, version, scene, frame));
                    if (row.SupportsMeshPreview && metadata?["mesh_triangles"] != null)
                    {
                        meshRotate.Visibility = Visibility.Visible;
                        meshTimeline.Configure(metadata, async (clip, offset, token) =>
                        {
                            var frame = await service.CallAsync("mesh-frame", new
                            {
                                id = row.Id, path = row.Path, root = row.Root, project_preview_revision = row.ProjectPreviewRevision,
                                clip, offset_ms = offset, mesh_view = meshView, cached_only = assetOffline, quick = true,
                            }, token);
                            return frame["path"]?.ToString() is { } file && await ShowStillAsync(file, version, token, resetZoom: false);
                        });
                    }
                    if (row.TypeLabel == "PROCREATE" && metadata?["motion_preview"]?.GetValue<bool>() == true &&
                        (!assetOffline || metadata["motion_preview_cached"]?.GetValue<bool>() == true))
                        projectVideoButton.Visibility = Visibility.Visible;
                    if (row.SupportsImageAnimation && metadata?["animated_image"]?.GetValue<bool>() == true)
                    {
                        animationButton.Configure(() => service.CallAsync("image-animation",
                            new { id = row.Id, path = row.Path, root = row.Root, cached_only = assetOffline, quick = true }),
                            bitmap => { image.Source = bitmap; hint.Text = ""; }, message => hint.Text = message);
                    }
                }
            }
        }
        catch (OperationCanceledException) { }
        catch (Exception error) { if (!closed && !request.IsCancellationRequested) hint.Text = "无法预览 · " + error.Message; }
        finally { if (ReferenceEquals(reading, request)) reading = null; }
    }

    private async Task ShowCachedVideoCoverAsync(MediaAsset row, int version, CancellationToken cancellation)
    {
        var cover = await MainWindow.ReadCachedVideoCoverAsync(service, row, cancellation);
        if (cancellation.IsCancellationRequested || closed || version != assetVersion || media.Visibility == Visibility.Visible ||
            cover is not { PixelWidth: > 0 } || image.Source != null) return;
        image.Source = cover;
        if (hint.Text != "暂时无法播放此素材") hint.Text = "";
    }

    internal async Task RotateMeshAsync()
    {
        if (closed || !CanRotateMesh || Asset is not { } row) return;
        int version = assetVersion, target = (meshView + 1) % 8;
        meshRotate.IsEnabled = false;
        try
        {
            if (meshTimeline.HasPose)
            {
                var previous = meshView;
                meshView = target;
                var drawn = await meshTimeline.SeekAsync(meshTimeline.Offset);
                if (!drawn && version == assetVersion) meshView = previous;
                return;
            }
            var result = await service.CallAsync("poster", new
            {
                id = row.Id, path = row.Path, root = row.Root, project_preview_revision = row.ProjectPreviewRevision,
                mesh_view = target, cached_only = assetOffline, interactive = true, quick = true
            });
            if (closed || version != assetVersion) return;
            if (result["path"]?.ToString() is { } path && await ShowStillAsync(path, version))
                meshView = target;
            else
                hint.Text = assetOffline ? "本机尚未缓存这个视角" : "暂时无法显示这个视角";
        }
        catch (Exception error) when (error is ServiceException or IOException or TimeoutException or ObjectDisposedException)
        {
            if (!closed && version == assetVersion) hint.Text = error.Message;
        }
        finally
        {
            if (version == assetVersion) meshRotate.IsEnabled = true;
        }
    }

    internal async Task PlayProjectVideoAsync()
    {
        if (closed || !CanPlayProjectVideo || Asset is not { } row) return;
        projectVideoButton.Visibility = Visibility.Collapsed;
        ReleasePlayer();
        var cover = image.Source;
        var current = new PreviewPlayback(service, row, DispatcherQueue, volume, quick: true, readable: !assetOffline);
        AttachPlayback(current, isBorrowed: false);
        current.Failed += _ =>
        {
            image.Source = cover;
            projectVideoButton.Visibility = Visibility.Visible;
        };
        current.SetPlaying(true);
        await FocusPostersAsync("quick-focus", row.IsTrash ? [] : [row.Id],
            playbackId: row.IsTrash ? (object)row.Identifier : row.Id);
        if (!closed && current == playback) await current.OpenAsync();
    }

    private async Task<bool> ShowDocumentPageAsync(MediaAsset row, int version, int page, int? frame = null)
    {
        try
        {
            var result = await service.CallAsync("poster", new
            {
                id = row.Id, path = row.Path, root = row.Root, cached_only = assetOffline,
                interactive = true, quick = true, document_page = page, document_frame = frame
            });
            if (closed || version != assetVersion) return false;
            if (result["path"]?.ToString() is not { } path)
            {
                hint.Text = frame.HasValue ? "无法显示这一关键帧" : "本机尚未缓存这一页";
                return false;
            }
            return await ShowStillAsync(path, version);
        }
        catch (Exception error) when (error is ServiceException or IOException or OperationCanceledException or TimeoutException
            or ObjectDisposedException or System.Runtime.InteropServices.COMException)
        {
            if (!closed && version == assetVersion) hint.Text = "无法显示这一页 · " + error.Message;
            return false;
        }
    }

    private async Task<bool> ShowStillAsync(string path, int version, CancellationToken token = default, bool resetZoom = true)
    {
        var bitmap = new BitmapImage();
        var file = await Windows.Storage.StorageFile.GetFileFromPathAsync(path);
        using var stream = await file.OpenReadAsync();
        await bitmap.SetSourceAsync(stream);
        if (closed || version != assetVersion || token.IsCancellationRequested) return false;
        image.Source = bitmap;
        if (resetZoom) imageArea.ChangeView(0, 0, null, true);
        hint.Text = "";
        return true;
    }

    public void SetPosition(int index, int length)
    {
        previous.IsEnabled = index > 0;
        next.IsEnabled = index >= 0 && index + 1 < length;
        position.Text = $"{index + 1:N0} / {length:N0}";
    }

    private async Task ShowDetailsAsync()
    {
        if (closed || detailsDialog != null || Asset is not { } row) return;
        var baseline = row.Tags;
        var tags = new TextBox { Header = "共享标签", Text = baseline, IsEnabled = !assetOffline, MaxLength = 2000 };
        var favorite = new CheckBox { Content = "加入收藏", IsChecked = row.Favorite };
        var metadata = new TextBlock { Text = MediaAsset.DescribeMetadata(row, row.Metadata), TextWrapping = TextWrapping.Wrap };
        var status = new TextBlock { TextWrapping = TextWrapping.Wrap };
        var body = new StackPanel { Spacing = 10 };
        body.Children.Add(new TextBlock { Text = row.Information });
        body.Children.Add(metadata);
        body.Children.Add(new TextBlock { Text = row.OriginalPath, IsTextSelectionEnabled = true, TextWrapping = TextWrapping.Wrap });
        if (!row.IsTrash)
        {
            body.Children.Add(tags);
            body.Children.Add(favorite);
            var reveal = new Button { Content = "在资源管理器中显示", IsEnabled = !assetOffline };
            reveal.Click += async (_, _) =>
            {
                try { await service.ActionAsync("reveal", new { id = row.Id, expected_paths = new Dictionary<string, string> { [row.Identifier] = row.Path } }); }
                catch (Exception error) { status.Text = error.Message; }
            };
            body.Children.Add(reveal);
        }
        body.Children.Add(status);
        var dialog = new ContentDialog
        {
            XamlRoot = detailsButton.XamlRoot, Title = row.Name, Content = new ScrollViewer { Content = body, MaxHeight = 460 },
            PrimaryButtonText = row.IsTrash ? "还原此素材" : "保存", CloseButtonText = "关闭"
        };
        detailsDialog = dialog;
        dialog.PrimaryButtonClick += async (_, args) =>
        {
            if (row.IsTrash) return;
            var deferral = args.GetDeferral();
            try { await SaveDetailsAsync(row, baseline, tags.Text, favorite.IsChecked == true); }
            catch (Exception error) { args.Cancel = true; status.Text = error.Message; }
            finally { deferral.Complete(); }
        };
        _ = LoadDetailsMetadataAsync(row, metadata, dialog);
        try
        {
            if (await dialog.ShowAsync() == ContentDialogResult.Primary && row.IsTrash)
                await restore(row);
        }
        finally { detailsDialog = null; }
    }

    private async Task LoadDetailsMetadataAsync(MediaAsset row, TextBlock metadata, ContentDialog dialog)
    {
        if (!row.SupportsMetadata) return;
        try
        {
            var result = row.Metadata ?? await readMetadata(row);
            if (detailsDialog == dialog) metadata.Text = MediaAsset.DescribeMetadata(row, result);
        }
        catch (Exception error) when (error is ServiceException or IOException or TimeoutException) { }
    }

    internal async Task SaveDetailsAsync(MediaAsset row, string baseline, string tags, bool favorite)
    {
        if (closed || row.IsTrash || Asset != row || baseline == tags && row.Favorite == favorite) return;
        var changes = new Dictionary<string, object>
        {
            ["id"] = row.Id, ["expected_paths"] = new Dictionary<string, string> { [row.Identifier] = row.Path }
        };
        if (baseline != tags && !assetOffline)
        {
            changes["tags"] = tags;
            changes["base_tags"] = baseline;
        }
        if (row.Favorite != favorite) changes["favorite"] = favorite;
        if (changes.Count == 2) return;
        var response = await service.ActionAsync("update", changes);
        var data = (JsonObject)row.Data!.DeepClone();
        data["tags"] = response["tags"]!.ToString();
        data["favorite"] = favorite ? 1 : 0;
        row.Fill(data);
        await refreshLibrary();
    }

    public void SetNavigationMessage(string message)
    {
        position.Text = message;
        previous.IsEnabled = next.IsEnabled = false;
        foreach (var button in nearby.Children.OfType<Button>()) button.IsEnabled = false;
    }

    internal void SetNearby(IReadOnlyList<MediaAsset> rows, Func<MediaAsset, bool> isOffline)
    {
        if (closed || Asset is not { } current || rows.Count <= 1) return;
        nearbyReading?.Cancel();
        nearby.Children.Clear();
        nearbyPosters.Clear();
        nearbyCenterOrdinal = nearbySelectedOrdinal = null;
        nearbyOffline = isOffline;
        foreach (var row in rows)
        {
            var cover = new Grid { Height = 40 };
            cover.Children.Add(new FontIcon { Glyph = row.Glyph, FontSize = 16 });
            var thumbnail = new Image { Stretch = Stretch.UniformToFill, Source = row.Poster };
            cover.Children.Add(thumbnail);
            var content = new StackPanel { Width = 84, Spacing = 3 };
            content.Children.Add(cover);
            content.Children.Add(new TextBlock { Text = row.Name, FontSize = 11, TextTrimming = TextTrimming.CharacterEllipsis });
            var button = new Button { Content = content, Width = NearbyStride - nearby.Spacing, Padding = new Thickness(4), MinHeight = 0 };
            AutomationProperties.SetName(button, "预览 " + row.Name);
            ToolTipService.SetToolTip(button, row.Name);
            button.Click += async (_, _) => await jump(row.Index);
            nearby.Children.Add(button);
            nearbyPosters.Add((row, thumbnail, button));
        }
        NearbyIndices = rows.Select(row => row.Index).ToArray();
        nearbyScroll.Visibility = Visibility.Visible;
        SelectNearby(current.Index, center: true);
        QueueNeighborWarmup();
    }

    internal MediaAsset? NearbyAssetAt(int index) => nearbyPosters.FirstOrDefault(item => item.Asset.Index == index).Asset;

    private void SelectNearby(int index, bool center = false)
    {
        var nextOrdinal = nearbyPosters.FindIndex(item => item.Asset.Index == index);
        if (nextOrdinal < 0 || nearbySelectedOrdinal == nextOrdinal) return;
        if (nearbySelectedOrdinal is { } prior)
        {
            var previousItem = nearbyPosters[prior];
            previousItem.Button.ClearValue(FrameworkElement.StyleProperty);
            AutomationProperties.SetName(previousItem.Button, "预览 " + previousItem.Asset.Name);
        }
        nearbySelectedOrdinal = nextOrdinal;
        var item = nearbyPosters[nextOrdinal];
        item.Button.Style = (Style)Application.Current.Resources["AccentButtonStyle"];
        AutomationProperties.SetName(item.Button, "当前素材 " + item.Asset.Name);
        var offset = nearbyScroll.HorizontalOffset;
        if (center || nextOrdinal * NearbyStride < offset || (nextOrdinal + 1) * NearbyStride > offset + nearbyScroll.ViewportWidth)
        {
            nearbyCenterOrdinal = nextOrdinal;
            nearbyScroll.InvalidateArrange();
        }
    }

    private void OnNearbyLayoutUpdated(object? sender, object args)
    {
        // 横向列表首次展开时，滚动范围要等卡片排完才可用。
        if (closed || nearbyCenterOrdinal is not { } ordinal || nearbyScroll.ViewportWidth <= 0 ||
            nearbyScroll.ExtentWidth + 1 < nearbyPosters.Count * NearbyStride - nearby.Spacing) return;
        nearbyCenterOrdinal = null;
        var center = (ordinal + 0.5) * NearbyStride - nearbyScroll.ViewportWidth / 2;
        var offset = Math.Clamp(center, 0, nearbyScroll.ScrollableWidth);
        if (Math.Abs(nearbyScroll.HorizontalOffset - offset) <= 1 ||
            !nearbyScroll.ChangeView(offset, null, null, disableAnimation: true))
            LoadVisibleNearbyPosters();
    }

    private void LoadVisibleNearbyPosters()
    {
        if (closed || nearbyCenterOrdinal.HasValue || nearbyOffline is not { } isOffline || nearbyPosters.Count == 0) return;
        var first = Math.Max(0, (int)(nearbyScroll.HorizontalOffset / NearbyStride) - 1);
        var count = Math.Max(4, (int)Math.Ceiling(nearbyScroll.ViewportWidth / NearbyStride) + 3);
        var posters = nearbyPosters.Skip(first).Take(count)
            .Where(entry => entry.Image.Source == null && entry.Asset.Kind is "image" or "video" or "document" or "font")
            .Select(entry => (entry.Asset, entry.Image)).ToArray();
        nearbyReading?.Cancel();
        if (posters.Length > 0) _ = FillNearbyPostersAsync(posters, isOffline);
        else _ = FocusPostersAsync("quick-nearby-focus", []);
    }

    private async Task FocusPostersAsync(string method, long[] ids, CancellationToken token = default, object? playbackId = null)
    {
        try { await service.CallAsync(method, new { ids, playback_id = playbackId }, token); }
        catch (Exception error) when (error is ServiceException or IOException or TimeoutException or
                                      OperationCanceledException or ObjectDisposedException) { }
    }

    private async Task FillNearbyPostersAsync((MediaAsset Asset, Image Image)[] posters, Func<MediaAsset, bool> isOffline)
    {
        using var request = new CancellationTokenSource();
        nearbyReading = request;
        try
        {
            await FocusPostersAsync("quick-nearby-focus", posters.Select(item => item.Asset.Id).ToArray(), request.Token);
            foreach (var (row, thumbnail) in posters)
            {
                request.Token.ThrowIfCancellationRequested();
                try
                {
                    var result = await service.CallAsync("poster", new
                    { id = row.Id, path = row.Path, root = row.Root, cached_only = isOffline(row), nearby = true, grid = true }, request.Token);
                    if (!request.IsCancellationRequested && result["path"] is { } path)
                        thumbnail.Source = new BitmapImage { DecodePixelWidth = 128, UriSource = new Uri(path.ToString()) };
                }
                catch (Exception error) when (error is ServiceException or IOException or TimeoutException) { }
            }
        }
        catch (OperationCanceledException) { }
        finally { if (ReferenceEquals(nearbyReading, request)) nearbyReading = null; }
    }

    private void QueueNeighborWarmup()
    {
        if (!closed && !assetOffline && Asset is { Kind: "video", IsTrash: false } && playback is { Ready: true, Playing: true } &&
            nearbyOffline != null && attemptedNeighborVersion != assetVersion && !neighborDelay.IsEnabled)
            neighborDelay.Start();
    }

    private void WarmNeighbor()
    {
        if (closed || assetOffline || playback is not { Ready: true, Playing: true } || Asset is not { } current ||
            attemptedNeighborVersion == assetVersion || nearbyOffline is not { } isOffline ||
            NearbyAssetAt(current.Index + browseDirection) is not { Kind: "video", IsTrash: false } row || isOffline(row)) return;
        // 当前片已播放后仅准备浏览方向上的一条，切到别处就释放它的播放器和分段。
        attemptedNeighborVersion = assetVersion;
        var nextVideo = new PreviewPlayback(service, row, DispatcherQueue, volume, quick: true);
        warmNeighbor = nextVideo;
        nextVideo.Failed += OnWarmNeighborFailed;
        _ = nextVideo.WarmUpAsync();
        _ = ExpireNeighborAsync(nextVideo);
    }

    private async Task ExpireNeighborAsync(PreviewPlayback prepared)
    {
        await Task.Delay(TimeSpan.FromSeconds(5));
        if (warmNeighbor == prepared) StopWarmingNeighbor();
    }

    private void OnWarmNeighborFailed(string _) => StopWarmingNeighbor();

    private void StopWarmingNeighbor()
    {
        neighborDelay.Stop();
        if (warmNeighbor is not { } prepared) return;
        warmNeighbor = null;
        prepared.Failed -= OnWarmNeighborFailed;
        prepared.Dispose();
    }

    private void AttachPlayback(PreviewPlayback current, bool isBorrowed)
    {
        playback = current;
        borrowed = isBorrowed;
        current.FullWindow = () => media.IsFullWindow;
        current.Preparing += OnPlaybackPreparing;
        current.Failed += ShowPlaybackError;
        current.Opened += OnPlaybackOpened;
        current.Started += QueueNeighborWarmup;
        if (Asset is { } row) ObservePlayback?.Invoke(row, current);
    }

    private void OnPlaybackOpened() => ShowPlayback(restoreFullWindow: true);

    private void OnPlaybackPreparing(string message) => hint.Text = image.Source == null ? message : "";

    private void ShowPlayback(bool restoreFullWindow = false)
    {
        if (closed || playback is not { Player: { } current } state) return;
        Compatible = state.Source?.Compatible == true;
        media.PosterSource = Asset is { Kind: "video" } asset && state.Matches(asset)
            ? image.Source as BitmapSource ?? asset.Poster ?? media.PosterSource : null;
        if (media.MediaPlayer != current) media.SetMediaPlayer(current);
        ((InspectorTransportControls)media.TransportControls).UseTimeline(state);
        media.Visibility = Visibility.Visible;
        image.Source = null;
        if (restoreFullWindow && state.RestoreFullWindow) media.IsFullWindow = true;
        if (state.Ready) hint.Text = "";
    }

    private void ShowPlaybackError(string detail)
    {
        ReleasePlayer(error: detail);
        hint.Text = "暂时无法播放此素材";
        ToolTipService.SetToolTip(hint, detail);
    }

    private void ReleasePlayer(bool closingPreview = false, string? error = null)
    {
        var continuePlaying = closingPreview && playback?.Playing == true;
        Compatible = false;
        media.IsFullWindow = false;
        media.Visibility = Visibility.Collapsed;
        ((InspectorTransportControls)media.TransportControls).UseTimeline(null);
        media.SetMediaPlayer(null);
        media.PosterSource = null;
        if (playback is not { } current) return;
        volume = current.Player?.Volume ?? volume;
        playback = null;
        current.Preparing -= OnPlaybackPreparing;
        current.Failed -= ShowPlaybackError;
        current.Opened -= OnPlaybackOpened;
        current.Started -= QueueNeighborWarmup;
        if (borrowed) returnPlayback(current, continuePlaying, error);
        else current.Dispose();
        borrowed = false;
    }

    private async void OnKey(object sender, KeyRoutedEventArgs args)
    {
        if (detailsDialog != null || args.OriginalSource is DependencyObject origin && documentPages.Contains(origin)) return;
        switch (args.Key)
        {
            case VirtualKey.PageUp or VirtualKey.PageDown when documentPages.CanNavigatePages:
                args.Handled = true;
                await documentPages.OpenAsync(documentPages.PageIndex + (args.Key == VirtualKey.PageUp ? -1 : 1));
                break;
            case VirtualKey.Left or VirtualKey.Right:
                // 播放器内的方向键保留给进度和音量控制。
                if (args.OriginalSource is DependencyObject element && IsInsidePlayer(element)) return;
                args.Handled = true;
                await move(args.Key == VirtualKey.Left ? -1 : 1);
                break;
            case VirtualKey.Space:
                args.Handled = true;
                if (playback is { } current) current.SetPlaying(!current.Playing);
                else if (meshTimeline.Visibility == Visibility.Visible) await meshTimeline.ToggleAsync();
                else if (animationButton.Visibility == Visibility.Visible) await animationButton.ToggleAsync();
                else Close();
                break;
            case VirtualKey.Escape:
                args.Handled = true;
                if (media.IsFullWindow) media.IsFullWindow = false;
                else Close();
                break;
            case VirtualKey.F11 when media.Visibility == Visibility.Visible && media.IsHitTestVisible:
                args.Handled = true;
                media.IsFullWindow = !media.IsFullWindow;
                break;
        }
    }

    private bool IsInsidePlayer(DependencyObject element)
    {
        for (DependencyObject? node = element; node != null; node = VisualTreeHelper.GetParent(node))
            if (node == media) return true;
        return false;
    }
}

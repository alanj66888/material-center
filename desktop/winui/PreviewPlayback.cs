using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.Json.Nodes;
using Microsoft.UI.Dispatching;
using Windows.Media.Core;
using Windows.Media.Devices;
using Windows.Media.Playback;

namespace MaterialCenter.WinUI;

// 播放来源与播放器可以在侧栏、底栏试听和快速预览之间移动。
internal sealed class PreviewPlayback(LibraryService service, MediaAsset asset, DispatcherQueue dispatcher,
    double initialVolume, bool quick = false, bool readable = true) : IDisposable
{
    internal const int NavigationSettleMilliseconds = 40;
    private MediaPlayer? candidate;
    private PlaybackProgress? progress;
    private PlaybackBookmark? pending;
    private CancellationTokenSource? seekDelay;
    private CancellationTokenSource? mediaOpening;
    private TaskCompletionSource? openRequested;
    private TimeSpan? queuedSeek;
    private bool? playWhenReady;
    private TimeSpan duration;
    private int revision;
    private int seekRevision;
    private bool closed;
    private bool warming;
    private long loadStarted;
    private readonly string assetPath = asset.Path;
    private readonly string cacheKey = asset.CacheKey;

    internal MediaPlayer? Player { get; private set; }
    internal PlaybackSource? Source { get; private set; }
    internal bool Ready => Player != null && pending == null && Player == candidate;
    internal bool Positioning => pending != null;
    internal bool Playing => pending?.Playing ?? playWhenReady ?? Player?.PlaybackSession.PlaybackState
        is MediaPlaybackState.Playing or MediaPlaybackState.Buffering;
    internal TimeSpan Duration
    {
        get
        {
            if (duration > TimeSpan.Zero) return duration;
            if (Source is not { } source || Player is not { } player) return TimeSpan.Zero;
            var natural = player.PlaybackSession.NaturalDuration;
            // 尚未封口的分段列表可能被系统报告为无期限的直播。
            return natural == TimeSpan.MaxValue ? TimeSpan.Zero : source.Offset + natural;
        }
    }
    internal TimeSpan Position => pending?.Position ??
        (Source is { } source && Player is { } player ? source.Offset + player.PlaybackSession.Position : TimeSpan.Zero);
    internal TimeSpan TimelinePosition => queuedSeek ?? Position;
    internal event Action? Opened;
    internal event Action? StreamOpening;
    internal event Action? Started;
    internal event Action<string>? Preparing;
    internal event Action<string>? Failed;
    internal event Action<string, string>? DecoderFailed;
    internal event Action<PlaybackSource, double, double>? OpenMeasured;
    internal event Action<string, double>? StartupMeasured;
    internal Func<bool>? FullWindow { private get; set; }
    internal bool RestoreFullWindow { get; private set; }

    internal bool Matches(MediaAsset row) => row.Path == assetPath && row.CacheKey == cacheKey &&
        row.Root == asset.Root && row.IsTrash == asset.IsTrash;
    internal object AssetId => asset.IsTrash ? (object)asset.Identifier : asset.Id;

    internal Task WarmUpAsync()
    {
        warming = true;
        SetPlaying(false);
        return OpenAsync();
    }

    internal async Task PlayWarmPlayerAsync(double volume)
    {
        warming = false;
        if (!Ready && Source is { Lease: not null } stream)
        {
            // 用新的系统播放器读取当前分段列表，沿用同一份转码及其缓存。
            var attempt = ++revision;
            mediaOpening?.Cancel();
            DisposePlayer(candidate);
            candidate = null;
            SetPlaying(true);
            await LoadAsync(stream, attempt, volume);
            return;
        }
        if (candidate is { } prepared) prepared.Volume = volume;
        SetPlaying(true);
    }

    internal async Task OpenAsync(TimeSpan? startAt = null, Func<Task<JsonNode>>? readMetadata = null,
        string? localPreview = null, bool deferMedia = false)
    {
        var attempt = ++revision;
        try
        {
            if (deferMedia)
            {
                var readyToOpen = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
                openRequested = readyToOpen;
                await Task.WhenAny(readyToOpen.Task, Task.Delay(NavigationSettleMilliseconds));
                if (ReferenceEquals(openRequested, readyToOpen)) openRequested = null;
                if (!Current(attempt)) return;
            }
            var started = StartupMeasured == null ? 0 : Stopwatch.GetTimestamp();
            if (asset.TypeLabel == "PROCREATE" && localPreview == null) Preparing?.Invoke("正在读取绘制过程…");
            var source = localPreview == null
                ? PlaybackSource.Read(await service.CallAsync("source", new
                {
                    id = AssetId, path = asset.Path, root = asset.Root, trash = asset.IsTrash,
                    project_preview_revision = asset.ProjectPreviewRevision, quick, readable,
                    media_only = asset.Kind is "audio" or "video"
                }))
                : new PlaybackSource(localPreview, "file", null, true, TimeSpan.Zero);
            MeasureStartup($"{source.Mode} · 选择来源", started);
            if (Current(attempt) && startAt is { } target)
                pending = new PlaybackBookmark(target, true);
            var opening = LoadAsync(source, attempt);
            if (startAt == null && readMetadata != null && source.Mode == "original" && Current(attempt))
                _ = PreferCompatibilityAsync(source, attempt, readMetadata);
            await opening;
        }
        catch (Exception error) { if (Current(attempt)) Failed?.Invoke(error.Message); }
    }

    private async Task PreferCompatibilityAsync(PlaybackSource original, int attempt, Func<Task<JsonNode>> readMetadata)
    {
        try
        {
            // 复用详情探测。明确需要兼容时，原片尚未就绪即可切换播放源。
            var metadata = await readMetadata();
            var mode = metadata["preview_mode"]?.GetValue<string>();
            if (Current(attempt) && !Ready && mode is ("stream-copy" or "stream-encode"))
                await ChangeSourceAsync(original, null, null, invalid: false, preferVideoEncoding: mode == "stream-encode");
        }
        catch (Exception error) when (error is IOException or ServiceException or TimeoutException or
            OperationCanceledException or ObjectDisposedException) { }
    }

    internal void SetPlaying(bool playing)
    {
        if (playing) openRequested?.TrySetResult();
        if (pending is { } bookmark)
        {
            pending = bookmark with { Playing = playing };
            return;
        }
        if (!Ready) { playWhenReady = playing; return; }
        if (playing) Player?.Play(); else Player?.Pause();
    }

    internal void QueueSeek(TimeSpan target)
    {
        if (closed) return;
        // 播放器在侧栏、底栏和快速预览之间交接时继续保留未提交的目标。
        CancelQueuedSeek();
        queuedSeek = target;
        var delay = new CancellationTokenSource();
        seekDelay = delay;
        _ = CommitQueuedSeekAsync(target, delay);
    }

    internal void CancelQueuedSeek()
    {
        seekDelay?.Cancel();
        seekDelay = null;
        queuedSeek = null;
    }

    private async Task CommitQueuedSeekAsync(TimeSpan target, CancellationTokenSource delay)
    {
        using (delay)
        {
            try { await Task.Delay(120, delay.Token); }
            catch (OperationCanceledException) when (delay.IsCancellationRequested) { return; }
            if (seekDelay != delay) return;
            seekDelay = null;
            queuedSeek = null;
        }
        await SeekAsync(target);
    }

    internal async Task SeekAsync(TimeSpan target)
    {
        CancelQueuedSeek();
        if (closed || Source is not { } source || Duration <= TimeSpan.Zero) return;
        target = TimeSpan.FromMilliseconds(Math.Clamp(target.TotalMilliseconds, 0,
            Math.Max(0, Duration.TotalMilliseconds - 100)));
        var requested = ++seekRevision;
        var current = revision;
        var bookmark = new PlaybackBookmark(target, Playing);
        if (pending == null && Player is { } player)
        {
            var relative = target - source.Offset;
            var session = player.PlaybackSession;
            try
            {
                if (relative >= TimeSpan.Zero && session.CanSeek && (source.Lease == null || source.Cached ||
                    session.GetSeekableRanges().Any(range => range.Start <= relative && relative < range.End)))
                {
                    var found = await PlaybackBookmark.SeekAsync(session, relative,
                        () => Current(current) && requested == seekRevision, timeoutMs: 500);
                    if (found) return;
                }
            }
            catch (Exception error) when (error is IOException or COMException or ObjectDisposedException) { }
        }
        if (source.Lease != null && Current(current) && requested == seekRevision)
            await ChangeSourceAsync(source, bookmark, SeekOrigin(target), invalid: false);
    }

    internal Task SimulateFailureAsync(string detail, int? errorCode = null)
    {
        if (Source is not { } source) return Task.CompletedTask;
        return RecoverAsync(source, revision, detail, errorCode);
    }

    private bool Current(int attempt) => !closed && revision == attempt;

    private void MeasureStartup(string stage, long started)
    {
        if (started != 0) StartupMeasured?.Invoke(stage, Stopwatch.GetElapsedTime(started).TotalMilliseconds);
    }

    private TimeSpan SeekOrigin(TimeSpan target)
    {
        // 给接近片尾的预览留出足够的采样供系统播放器启动。
        var lastStart = Duration - TimeSpan.FromSeconds(1);
        return Duration > TimeSpan.Zero && target > lastStart
            ? TimeSpan.FromTicks(Math.Max(0, lastStart.Ticks)) : target;
    }

    private async Task LoadAsync(PlaybackSource source, int attempt, double? volume = null)
    {
        if (!Current(attempt)) { await source.ReleaseAsync(service); return; }
        Source = source;
        using var request = new CancellationTokenSource();
        mediaOpening = request;
        MediaSource? media = null;
        try
        {
            loadStarted = StartupMeasured == null ? 0 : Stopwatch.GetTimestamp();
            // 后端开始生成分段时先准备播放器，首批分段可读后立即绑定媒体源。
            var current = new MediaPlayer { AutoPlay = false, Volume = volume ?? Player?.Volume ?? initialVolume,
                IsMuted = Player?.IsMuted ?? false };
            candidate = current;
            progress = new PlaybackProgress(current);
            var timer = OpenMeasured == null ? null : Stopwatch.StartNew();
            var opening = source.OpenAsync(request.Token);
            if (source is { Lease: not null, Cached: false } && !opening.IsCompleted)
                StreamOpening?.Invoke();
            media = await opening;
            if (!Current(attempt)) return;
            var sourceMs = timer?.Elapsed.TotalMilliseconds ?? 0;
            // 进度条的总时长独立刷新，分段状态查询不用挡住已就绪的播放器。
            if (source.Lease != null && !source.Cached && duration == TimeSpan.Zero)
                _ = RefreshDurationAsync(source, attempt);
            current.MediaOpened += (_, _) =>
            {
                var playerMs = timer?.Elapsed.TotalMilliseconds ?? 0;
                dispatcher.TryEnqueue(async () =>
                {
                    if (Current(attempt) && timer != null) OpenMeasured?.Invoke(source, sourceMs, playerMs);
                    await OnOpenedAsync(current, source, attempt);
                });
            };
            current.MediaFailed += (_, args) =>
            {
                var detail = args.ErrorMessage;
                var code = args.ExtendedErrorCode?.HResult;
                var category = args.Error.ToString();
                dispatcher.TryEnqueue(async () => await RecoverAsync(source, attempt, detail, code, category));
            };
            current.PlaybackSession.PlaybackStateChanged += (session, _) =>
            {
                if (session.PlaybackState == MediaPlaybackState.Playing)
                    dispatcher.TryEnqueue(() => { if (Current(attempt) && Player == current) Started?.Invoke(); });
            };
            timer?.Restart();
            current.Source = media;
            media = null;
        }
        catch (OperationCanceledException) when (request.IsCancellationRequested) { }
        catch (Exception error) { await RecoverAsync(source, attempt, error.Message, error.HResult); }
        finally
        {
            if (ReferenceEquals(mediaOpening, request)) mediaOpening = null;
            media?.Dispose();
        }
    }

    private async Task RefreshDurationAsync(PlaybackSource source, int attempt)
    {
        try
        {
            var value = await source.ReadDurationAsync(service);
            if (Current(attempt)) duration = value;
        }
        catch (Exception error) when (error is IOException or ServiceException or TimeoutException or ObjectDisposedException) { }
    }

    private async Task OnOpenedAsync(MediaPlayer current, PlaybackSource source, int attempt)
    {
        if (!Current(attempt) || Player == current) return;
        try
        {
            // 部分原片只打开了音轨，系统仍会触发 MediaOpened，需要为视频补上兼容解码。
            if (source.Mode == "original" && asset.Kind == "video" && current.PlaybackSession.NaturalVideoWidth == 0)
            {
                await RecoverAsync(source, attempt, "系统播放器未打开视频轨道。");
                return;
            }
            var bookmark = pending;
            if (bookmark is { } restore &&
                !await restore.RestoreAsync(current, source, () => Current(attempt))) return;
            if (!Current(attempt)) return;
            bookmark = pending;
            pending = null;
            var playing = bookmark?.Playing ?? playWhenReady;
            playWhenReady = null;
            var previous = Player;
            RestoreFullWindow = previous != null && FullWindow?.Invoke() == true;
            Player = current;
            Opened?.Invoke();
            DisposePlayer(previous);
            if (playing ?? quick) current.Play();
            else if (playing == false) current.Pause();
        }
        catch (Exception error) { await RecoverAsync(source, attempt, error.Message, error.HResult); }
    }

    private async Task RecoverAsync(PlaybackSource source, int attempt, string detail, int? errorCode = null,
        string? category = null)
    {
        if (!Current(attempt)) return;
        MeasureStartup($"{source.Mode} · 解码报错前等待", loadStarted);
        // Media Foundation 与 WASAPI 的音频设备或音频服务错误无法通过换编码修复。
        var code = unchecked((uint)(errorCode ?? 0));
        var audioOutputUnavailable = code is
            >= 0xC00D4E84 and <= 0xC00D4E87 or 0x88890004 or 0x88890010;
        bool? hasDefaultAudioOutput = null;
        if (code == 0xC00D36FA && asset.Kind == "audio")
        {
            hasDefaultAudioOutput = DefaultAudioOutputAvailable();
            audioOutputUnavailable = hasDefaultAudioOutput == false;
        }
        if (audioOutputUnavailable) detail = "Windows 音频输出不可用，请检查当前输出设备和音频服务。";
        else if (string.IsNullOrWhiteSpace(detail)) detail = "Windows 播放器无法打开这项素材。";

        var diagnostic = errorCode.HasValue ? $"0x{code:X8} · {detail}" : detail;
        if (hasDefaultAudioOutput is { } available)
            diagnostic = $"{diagnostic} · 默认音频输出{(available ? "已连接" : "不可用")}";
        if (!string.IsNullOrWhiteSpace(category)) diagnostic = $"{category} · {diagnostic}";
        DecoderFailed?.Invoke(source.Mode, diagnostic);
        // 预读失败时等真正打开才决定是否降级，避免为经过的素材生成整片副本。
        if (audioOutputUnavailable || warming || !source.CanFallback)
        {
            Failed?.Invoke(detail);
            return;
        }
        PlaybackBookmark? bookmark = pending;
        if (bookmark == null && progress != null && Player is { } player && player == candidate)
        {
            var captured = progress.Capture(player.PlaybackSession);
            bookmark = captured with { Position = source.Offset + captured.Position };
        }
        var seek = (source.Mode is "original" or "stream-copy") && bookmark is { Position.TotalMilliseconds: > 100 }
            ? SeekOrigin(bookmark.Value.Position) : (TimeSpan?)null;
        await ChangeSourceAsync(source, bookmark, seek, invalid: true);
    }

    private static bool? DefaultAudioOutputAvailable()
    {
        try
        {
            return !string.IsNullOrWhiteSpace(MediaDevice.GetDefaultAudioRenderId(AudioDeviceRole.Default));
        }
        catch (Exception error) when (error is COMException or InvalidOperationException or NotSupportedException)
        {
            return null;
        }
    }

    private async Task ChangeSourceAsync(PlaybackSource previous, PlaybackBookmark? bookmark, TimeSpan? seek, bool invalid,
        bool preferVideoEncoding = false)
    {
        var attempt = ++revision;
        pending = bookmark;
        mediaOpening?.Cancel();
        if (candidate != Player) DisposePlayer(candidate);
        candidate = null;
        Player?.Pause();
        Preparing?.Invoke(seek.HasValue && !invalid ? "正在定位播放片段…" : "正在准备兼容播放…");
        await previous.ReleaseAsync(service, invalid);
        if (!Current(attempt)) return;
        try
        {
            var started = StartupMeasured == null ? 0 : Stopwatch.GetTimestamp();
            var source = await PlaybackSource.PrepareAsync(service, asset, previous.Mode, quick,
                forceVideoEncoding: bookmark != null || preferVideoEncoding, seekFrom: seek, readable: readable);
            MeasureStartup($"{source.Mode} · 策略切换", started);
            await LoadAsync(source, attempt);
        }
        catch (Exception error) { if (Current(attempt)) Failed?.Invoke(error.Message); }
    }

    private static void DisposePlayer(MediaPlayer? player)
    {
        if (player == null) return;
        player.Pause();
        player.Source = null;
        player.Dispose();
    }

    public void Dispose()
    {
        if (closed) return;
        closed = true;
        openRequested?.TrySetResult();
        mediaOpening?.Cancel();
        CancelQueuedSeek();
        if (Source is { } source) _ = source.ReleaseAsync(service);
        if (candidate != Player) DisposePlayer(candidate);
        DisposePlayer(Player);
        candidate = Player = null;
    }
}

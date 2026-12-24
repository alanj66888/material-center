using System.Text.Json.Nodes;
using System.Runtime.InteropServices;
using Windows.Media.Core;
using Windows.Media.Playback;
using Windows.Media.Streaming.Adaptive;
using Windows.Storage;

namespace MaterialCenter.WinUI;

internal sealed record PlaybackSource(string Path, string Mode, string? Lease, bool Cached, TimeSpan Offset)
{
    public bool Compatible => Mode != "original";
    public bool CanFallback => Mode != "file";

    public static PlaybackSource Read(JsonNode result) => new(
        result["path"]!.ToString(), result["mode"]?.ToString() ?? "original",
        result["lease"]?.ToString(), result["cached"]?.GetValue<bool>() == true,
        TimeSpan.FromMilliseconds(result["offset_ms"]?.GetValue<long>() ?? 0));

    public static async Task<PlaybackSource> PrepareAsync(LibraryService service, MediaAsset row, string previous,
        bool quick = false, bool forceVideoEncoding = false, TimeSpan? seekFrom = null, bool readable = true)
    {
        var result = await service.CallAsync("playback", new
        {
            id = row.IsTrash ? (object)row.Identifier : row.Id,
            path = row.Path, root = row.Root, trash = row.IsTrash, previous, quick, readable,
            project_preview_revision = row.ProjectPreviewRevision,
            force_video_encoding = forceVideoEncoding, seek_ms = seekFrom is { } offset ? (long?)offset.TotalMilliseconds : null
        });
        return Read(result);
    }

    public async Task<MediaSource> OpenAsync(CancellationToken cancellation = default)
    {
        var uri = new Uri(Path);
        if (Lease == null)
        {
            if (uri.IsUnc)
            {
                // 共享原片以文件对象交给系统播放器，避免把 UNC 路径当成普通媒体 URL。
                try { return MediaSource.CreateFromStorageFile(await StorageFile.GetFileFromPathAsync(Path).AsTask(cancellation)); }
                catch (Exception error) when (error is IOException or UnauthorizedAccessException or COMException) { }
            }
            return MediaSource.CreateFromUri(uri);
        }
        var result = await AdaptiveMediaSource.CreateFromUriAsync(uri).AsTask(cancellation);
        if (result.Status != AdaptiveMediaSourceCreationStatus.Success)
            throw new IOException("无法打开兼容视频流：" + result.Status);
        // 正在写入的列表按直播处理。预览从片头开始读取。
        if (result.MediaSource.IsLive) result.MediaSource.DesiredLiveOffset = TimeSpan.FromSeconds(30);
        return MediaSource.CreateFromAdaptiveMediaSource(result.MediaSource);
    }

    public async Task<TimeSpan> ReadDurationAsync(LibraryService service)
    {
        if (Lease == null || Cached) return TimeSpan.Zero;
        var result = await service.CallAsync("stream-status", new { lease = Lease });
        return TimeSpan.FromMilliseconds(result["duration_ms"]?.GetValue<long>() ?? 0);
    }

    public async Task ReleaseAsync(LibraryService? service, bool invalid = false)
    {
        if (Lease == null || service == null) return;
        try { await service.CallAsync("stream-release", new { lease = Lease, invalid }); }
        catch (Exception error) when (error is ObjectDisposedException or IOException or ServiceException or TimeoutException) { }
    }
}

internal readonly record struct PlaybackBookmark(TimeSpan Position, bool Playing)
{
    public async Task<bool> RestoreAsync(MediaPlayer player, PlaybackSource source, Func<bool> active)
    {
        var desired = Position - source.Offset;
        if (desired < TimeSpan.FromMilliseconds(100)) return active();
        var session = player.PlaybackSession;
        var clock = System.Diagnostics.Stopwatch.StartNew();
        var muted = player.IsMuted;
        player.IsMuted = true;
        try
        {
            // HLS 第一次 Play 会初始化播放位置。先静音启动，再定位，避免开播时把进度拉回片头。
            player.Play();
            while (active() && session.PlaybackState != MediaPlaybackState.Playing)
            {
                if (clock.Elapsed > TimeSpan.FromSeconds(8))
                    throw new IOException("兼容播放器尚未开始播放");
                await Task.Delay(75);
            }
            if (!active()) return false;
            player.Pause();
            clock.Restart();
            while (active() && session.PlaybackState != MediaPlaybackState.Paused)
            {
                if (clock.Elapsed > TimeSpan.FromSeconds(2))
                    throw new IOException("兼容播放器尚未暂停以恢复进度");
                await Task.Delay(50);
            }
            return await SeekWhenReadyAsync(session, source, desired, active);
        }
        finally
        {
            if (active()) player.IsMuted = muted;
        }
    }

    private static async Task<bool> SeekWhenReadyAsync(MediaPlaybackSession session, PlaybackSource source,
        TimeSpan desired, Func<bool> active)
    {
        var clock = System.Diagnostics.Stopwatch.StartNew();
        // 分段播放先等目标时间的分段可定位，避免把续播位置夹到当前缓冲区末尾。
        while (active())
        {
            if (session.CanSeek)
            {
                if (source.Lease == null || source.Cached)
                {
                    var end = session.NaturalDuration;
                    var target = end > TimeSpan.Zero && desired >= end
                        ? TimeSpan.FromTicks(Math.Max(0, end.Ticks - TimeSpan.TicksPerMillisecond * 100)) : desired;
                    return await SeekAsync(session, target, active);
                }
                if (session.GetSeekableRanges().Any(range => range.Start <= desired && range.End > desired))
                    return await SeekAsync(session, desired, active);
            }
            if (clock.Elapsed > TimeSpan.FromSeconds(25))
                throw new IOException("兼容预览暂未生成到上次播放位置");
            await Task.Delay(100);
        }
        return false;
    }

    internal static async Task<bool> SeekAsync(MediaPlaybackSession session, TimeSpan target, Func<bool> active,
        int timeoutMs = 3000)
    {
        var completed = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        void OnSeekCompleted(MediaPlaybackSession sender, object args) => completed.TrySetResult();
        session.SeekCompleted += OnSeekCompleted;
        try
        {
            if ((session.Position - target).Duration() < TimeSpan.FromMilliseconds(100)) return active();
            session.Position = target;
            var clock = System.Diagnostics.Stopwatch.StartNew();
            while (active())
            {
                if (completed.Task.IsCompleted && (session.Position - target).Duration() < TimeSpan.FromMilliseconds(700))
                    return true;
                if (clock.ElapsedMilliseconds > timeoutMs)
                    throw new IOException($"未能定位到上次播放位置（{target.TotalSeconds:F2} 秒，当前 {session.Position.TotalSeconds:F2} 秒）");
                await Task.Delay(50);
            }
            return false;
        }
        finally
        {
            try { session.SeekCompleted -= OnSeekCompleted; }
            catch (Exception error) when (error is ObjectDisposedException or COMException) { }
        }
    }
}

internal sealed class PlaybackProgress
{
    private long ticks;
    private int playing;

    internal PlaybackProgress(MediaPlayer player)
    {
        player.PlaybackSession.PositionChanged += (session, _) =>
        {
            try
            {
                if (session.PlaybackState is MediaPlaybackState.Playing or MediaPlaybackState.Buffering or MediaPlaybackState.Paused)
                    Interlocked.Exchange(ref ticks, session.Position.Ticks);
            }
            catch (Exception error) when (error is ObjectDisposedException or COMException) { }
        };
        player.PlaybackSession.PlaybackStateChanged += (session, _) =>
        {
            try
            {
                if (session.PlaybackState == MediaPlaybackState.Playing) Volatile.Write(ref playing, 1);
                else if (session.PlaybackState == MediaPlaybackState.Paused) Volatile.Write(ref playing, 0);
            }
            catch (Exception error) when (error is ObjectDisposedException or COMException) { }
        };
    }

    internal PlaybackBookmark Capture(MediaPlaybackSession session)
    {
        var position = new TimeSpan(Interlocked.Read(ref ticks));
        var wasPlaying = Volatile.Read(ref playing) != 0;
        try
        {
            if (session.Position > TimeSpan.Zero) position = session.Position;
            wasPlaying |= session.PlaybackState == MediaPlaybackState.Playing;
        }
        catch (Exception error) when (error is ObjectDisposedException or COMException) { }
        return new(position, wasPlaying);
    }
}

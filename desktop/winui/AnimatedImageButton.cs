using System.Diagnostics;
using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media.Imaging;

namespace MaterialCenter.WinUI;

public sealed class AnimatedImageButton : Button
{
    private readonly SymbolIcon icon = new();
    private Func<Task<JsonNode>>? read;
    private Action<BitmapImage>? display;
    private Action<string>? fail;
    private BitmapImage? animation;
    private Frame[]? frames;
    private long plays;
    private CancellationTokenSource? framePlayback;
    private long playbackWatch;
    private int version;

    private sealed record Frame(string Path, double DurationMs);

    internal bool Playing => animation?.IsPlaying == true || framePlayback != null;
    internal int PresentedFrameIndex { get; private set; } = -1;

    public AnimatedImageButton()
    {
        Content = icon;
        Visibility = Visibility.Collapsed;
        UpdateButton();
        Click += async (_, _) => await ToggleAsync();
        Unloaded += (_, _) => Reset();
    }

    internal void Reset()
    {
        version++;
        StopFrames();
        if (animation is { } bitmap)
        {
            bitmap.UnregisterPropertyChangedCallback(BitmapImage.IsPlayingProperty, playbackWatch);
            bitmap.Stop();
        }
        animation = null;
        frames = null;
        PresentedFrameIndex = -1;
        read = null;
        display = null;
        fail = null;
        IsEnabled = true;
        Visibility = Visibility.Collapsed;
        UpdateButton();
    }

    internal void Configure(Func<Task<JsonNode>> load, Action<BitmapImage> show, Action<string> onError)
    {
        read = load;
        display = show;
        fail = onError;
        Visibility = Visibility.Visible;
    }

    internal async Task ToggleAsync()
    {
        if (read is not { } load || !IsEnabled) return;
        if (framePlayback != null)
        {
            StopFrames();
            UpdateButton();
            return;
        }
        if (animation is { } ready)
        {
            if (ready.IsPlaying) ready.Stop();
            else ready.Play();
            UpdateButton();
            return;
        }

        var current = version;
        IsEnabled = false;
        try
        {
            if (frames is { } cached)
            {
                var first = await ReadBitmapAsync(cached[0].Path);
                if (current == version) StartFrames(cached, first);
                return;
            }
            var result = await load();
            if (current != version) return;
            var path = result["path"]?.ToString();
            if (path == null) { fail?.Invoke("本机尚未缓存这张动图"); return; }
            if (result["frames"] is JsonArray sequence && sequence.Count > 1)
            {
                var timeline = sequence.Select(item => new Frame(item!["path"]!.GetValue<string>(), item["duration_ms"]!.GetValue<double>())).ToArray();
                var first = await ReadBitmapAsync(timeline[0].Path);
                if (current != version) return;
                frames = timeline;
                plays = result["plays"]?.GetValue<long>() ?? 1;
                StartFrames(timeline, first);
                return;
            }
            var bitmap = await ReadBitmapAsync(path);
            if (current != version) return;
            if (!bitmap.IsAnimatedBitmap) { fail?.Invoke("此素材没有可播放的不同画面"); return; }
            animation = bitmap;
            playbackWatch = bitmap.RegisterPropertyChangedCallback(BitmapImage.IsPlayingProperty, (_, _) => UpdateButton());
            display?.Invoke(bitmap);
            bitmap.Play();
        }
        catch (Exception error) when (error is ServiceException or IOException or OperationCanceledException or TimeoutException
            or ObjectDisposedException or System.Runtime.InteropServices.COMException)
        {
            if (current == version) fail?.Invoke(error.Message);
        }
        finally
        {
            if (current == version)
            {
                IsEnabled = true;
                UpdateButton();
            }
        }
    }

    private static async Task<BitmapImage> ReadBitmapAsync(string path)
    {
        var file = await Windows.Storage.StorageFile.GetFileFromPathAsync(path);
        using var stream = await file.OpenReadAsync();
        var bitmap = new BitmapImage { AutoPlay = false };
        await bitmap.SetSourceAsync(stream);
        return bitmap;
    }

    private void StopFrames()
    {
        framePlayback?.Cancel();
        framePlayback = null;
    }

    private void StartFrames(Frame[] timeline, BitmapImage first)
    {
        var playback = new CancellationTokenSource();
        framePlayback = playback;
        _ = PlayFramesAsync(timeline, first, playback);
    }

    private async Task PlayFramesAsync(Frame[] timeline, BitmapImage bitmap, CancellationTokenSource playback)
    {
        var clock = Stopwatch.StartNew();
        double deadline = 0;
        int index = 0;
        long completed = 0;
        var token = playback.Token;
        try
        {
            while (true)
            {
                token.ThrowIfCancellationRequested();
                PresentedFrameIndex = index;
                display?.Invoke(bitmap);
                deadline += timeline[index].DurationMs;
                index++;
                if (index == timeline.Length)
                {
                    if (plays > 0 && ++completed >= plays)
                    {
                        await WaitUntilFrameAsync(clock, deadline, token);
                        return;
                    }
                    index = 0;
                }
                // 当前帧可见时解码下一张。绝对截止时间让解码开销不会累计到整段时长里。
                var next = ReadBitmapAsync(timeline[index].Path);
                await Task.WhenAll(next, WaitUntilFrameAsync(clock, deadline, token));
                bitmap = await next;
            }
        }
        catch (OperationCanceledException) { }
        catch (Exception error) when (error is IOException or ObjectDisposedException or System.Runtime.InteropServices.COMException)
        {
            if (ReferenceEquals(framePlayback, playback))
            {
                frames = null;
                fail?.Invoke(error.Message);
            }
        }
        finally
        {
            if (ReferenceEquals(framePlayback, playback))
            {
                framePlayback = null;
                UpdateButton();
            }
            playback.Dispose();
        }
    }

    private static async Task WaitUntilFrameAsync(Stopwatch clock, double deadline, CancellationToken token)
    {
        var remaining = deadline - clock.Elapsed.TotalMilliseconds;
        while (remaining >= 1)
        {
            await Task.Delay(TimeSpan.FromMilliseconds(Math.Min(remaining, int.MaxValue)), token);
            remaining = deadline - clock.Elapsed.TotalMilliseconds;
        }
    }

    private void UpdateButton()
    {
        var label = Playing ? "停止动图" : "播放动图";
        icon.Symbol = Playing ? Symbol.Stop : Symbol.Play;
        AutomationProperties.SetName(this, label);
        ToolTipService.SetToolTip(this, label);
    }
}

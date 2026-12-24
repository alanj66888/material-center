using System.Diagnostics;
using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;

namespace MaterialCenter.WinUI;

public sealed class MeshAnimationTimeline : UserControl
{
    private sealed record AnimationClip(int Id, string Name, int Duration);
    private readonly ComboBox clips = new() { DisplayMemberPath = "Name", HorizontalAlignment = HorizontalAlignment.Stretch };
    private readonly Slider timeline = new() { StepFrequency = 40, SmallChange = 40, LargeChange = 500,
        MinWidth = 70, VerticalAlignment = VerticalAlignment.Center };
    private readonly Button play = new() { MinWidth = 32, Padding = new Thickness(6) };
    private readonly TextBlock time = new() { VerticalAlignment = VerticalAlignment.Center };
    private readonly TextBlock notice = new() { TextWrapping = TextWrapping.Wrap, Visibility = Visibility.Collapsed };
    private Func<int, int, CancellationToken, Task<bool>>? show;
    private CancellationTokenSource? request;
    private bool syncing, playing;
    internal bool HasPose { get; private set; }
    internal int ClipCount => clips.Items.Count;
    internal int Offset => (int)timeline.Value;
    internal int Duration => (clips.SelectedItem as AnimationClip)?.Duration ?? 0;
    internal int? DisplayedClip { get; private set; }
    internal void SelectClip(int index) => clips.SelectedIndex = index;

    public MeshAnimationTimeline()
    {
        Visibility = Visibility.Collapsed;
        AutomationProperties.SetName(clips, "模型动画片段");
        AutomationProperties.SetName(timeline, "模型动画时间轴");
        UpdatePlaybackButton();
        var transport = new Grid { ColumnSpacing = 8 };
        transport.ColumnDefinitions.Add(new() { Width = GridLength.Auto });
        transport.ColumnDefinitions.Add(new() { Width = new GridLength(1, GridUnitType.Star) });
        transport.ColumnDefinitions.Add(new() { Width = GridLength.Auto });
        transport.Children.Add(play);
        Grid.SetColumn(timeline, 1);
        transport.Children.Add(timeline);
        Grid.SetColumn(time, 2);
        transport.Children.Add(time);
        Content = new StackPanel { Spacing = 4, Children = { clips, transport, notice } };
        play.Click += async (_, _) => await ToggleAsync();
        clips.SelectionChanged += async (_, _) =>
        {
            if (syncing || clips.SelectedItem is not AnimationClip clip) return;
            SetPosition(0, clip.Duration);
            await SeekAsync(0);
        };
        timeline.ValueChanged += async (_, _) =>
        {
            if (!syncing) await SeekAsync(Offset, debounce: true);
        };
    }

    internal void Configure(JsonNode? metadata, Func<int, int, CancellationToken, Task<bool>> render)
    {
        Reset();
        if ((metadata?["mesh_clips"] ?? metadata?["fbx_clips"]) is not JsonArray { Count: > 0 } list) return;
        syncing = true;
        foreach (var node in list)
            if (node?["id"]?.GetValue<int>() is int id && node["duration_ms"]?.GetValue<int>() is > 0 and int length)
                clips.Items.Add(new AnimationClip(id, node["name"]?.ToString() ?? "动画片段", length));
        clips.SelectedIndex = clips.Items.Count > 0 ? 0 : -1;
        syncing = false;
        if (clips.SelectedItem is not AnimationClip first) return;
        show = render;
        SetPosition(0, first.Duration);
        Visibility = Visibility.Visible;
    }

    internal void Reset()
    {
        request?.Cancel();
        request = null;
        show = null;
        playing = HasPose = false;
        DisplayedClip = null;
        syncing = true;
        clips.Items.Clear();
        syncing = false;
        SetNotice(null);
        UpdatePlaybackButton();
        Visibility = Visibility.Collapsed;
    }

    internal async Task<bool> SeekAsync(int offset, bool debounce = false)
    {
        if (show is null || clips.SelectedItem is not AnimationClip clip) return false;
        using var active = BeginRequest(playback: false);
        offset = Math.Clamp(offset, 0, clip.Duration);
        SetPosition(offset, clip.Duration);
        try
        {
            if (debounce) await Task.Delay(65, active.Token);
            return await PresentAsync(clip, offset, active);
        }
        catch (OperationCanceledException) { return false; }
        finally { FinishRequest(active); }
    }

    internal async Task ToggleAsync()
    {
        if (playing)
        {
            request?.Cancel();
            playing = false;
            UpdatePlaybackButton();
            return;
        }
        if (show is null || clips.SelectedItem is not AnimationClip clip) return;
        var start = Offset >= clip.Duration ? 0 : Offset;
        using var active = BeginRequest(playback: true);
        var clock = Stopwatch.StartNew();
        try
        {
            if (!await PresentAsync(clip, start, active)) return;
            clock.Restart();
            for (var offset = start; ;)
            {
                var next = Math.Min(clip.Duration, offset + 40);
                var wait = next - start - clock.ElapsedMilliseconds;
                if (wait > 0) await Task.Delay((int)wait, active.Token);
                offset = (int)Math.Min(clip.Duration, Math.Max(next, start + clock.ElapsedMilliseconds));
                if (!await PresentAsync(clip, offset, active) || offset >= clip.Duration) break;
            }
        }
        catch (OperationCanceledException) { }
        finally { FinishRequest(active); }
    }

    private CancellationTokenSource BeginRequest(bool playback)
    {
        request?.Cancel();
        request = new CancellationTokenSource();
        playing = playback;
        SetNotice(null);
        UpdatePlaybackButton();
        return request;
    }

    private async Task<bool> PresentAsync(AnimationClip clip, int offset, CancellationTokenSource active)
    {
        try
        {
            var rendered = show != null && await show(clip.Id, offset, active.Token);
            if (active.IsCancellationRequested || request != active) return false;
            if (!rendered)
            {
                SetNotice("暂时无法显示这一时刻");
                return false;
            }
            HasPose = true;
            DisplayedClip = clip.Id;
            SetPosition(offset, clip.Duration);
            return true;
        }
        catch (Exception error) when (error is ServiceException or IOException or TimeoutException or ObjectDisposedException
            or System.Runtime.InteropServices.COMException)
        {
            if (request == active && !active.IsCancellationRequested) SetNotice(error.Message);
            return false;
        }
    }

    private void FinishRequest(CancellationTokenSource active)
    {
        if (request != active) return;
        request = null;
        playing = false;
        UpdatePlaybackButton();
    }

    private void SetPosition(int offset, int duration)
    {
        syncing = true;
        timeline.Maximum = duration;
        timeline.Value = offset;
        syncing = false;
        static string Format(int value) => $"{value / 60000}:{value / 1000 % 60:00}.{value / 100 % 10}";
        time.Text = $"{Format(offset)} / {Format(duration)}";
    }

    private void UpdatePlaybackButton()
    {
        play.Content = new SymbolIcon(playing ? Symbol.Pause : Symbol.Play);
        AutomationProperties.SetName(play, playing ? "暂停模型动画" : "播放模型动画");
    }

    private void SetNotice(string? message)
    {
        notice.Text = message ?? "";
        notice.Visibility = string.IsNullOrEmpty(message) ? Visibility.Collapsed : Visibility.Visible;
    }
}

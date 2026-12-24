using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace MaterialCenter.WinUI;

public sealed partial class PremiereTimeline : UserControl
{
    private Func<int?, Task<JsonNode>>? read;
    private Func<int, int?, bool, Task<JsonNode>>? startPreview;
    private Func<string, bool, Task<JsonNode>>? frameStatus;
    private Func<string, CancellationToken, Task<bool>>? showFrame;
    private Func<string, CancellationToken, Task<bool>>? playSequence;
    private Action? stopSequence;
    private Action? restoreCover;
    private CancellationTokenSource? rendering;
    private string? frameJob;
    private int? shownFrame;
    private bool offline, renderingSequence, playingSequence;
    private bool usesStorylines;
    private Sequence[]? sequences;
    private readonly Stack<int> history = new();
    private int? selected;
    private int version, request;
    private bool loading, updatingPicker;

    internal IReadOnlyList<Sequence>? Sequences => sequences;
    internal IReadOnlyList<TimelineClip>? TimelineClips { get; private set; }
    internal IReadOnlyList<TimelineClip>? VisibleClips => Clips.ItemsSource as IReadOnlyList<TimelineClip>;
    internal string TimelineSummary => Summary.Text;
    internal int MarkerCount => (MarkerList.ItemsSource as IReadOnlyList<TimelineMarker>)?.Count ?? 0;
    internal bool CanRender => FramePanel.Visibility == Visibility.Visible;
    internal bool HasFrame => shownFrame != null;
    internal string FrameMessage => FrameStatus.Text;
    internal void ShowTimeline() => SequenceExpander.IsExpanded = true;
    internal void SelectTrack(int index) => TrackPicker.SelectedIndex = index;
    internal void SelectFrame(int frame) => FrameNumber.Value = frame;

    public PremiereTimeline()
    {
        InitializeComponent();
        FrameNumber.ValueChanged += (_, _) => UpdateRenderButton();
        Visibility = Visibility.Collapsed;
    }

    internal static string? MethodFor(MediaAsset row) => row.IsTrash ? null : row.TypeLabel switch
        {
            "PRPROJ" => "premiere-timeline", "FCPXML" => "fcpxml-timeline", "DRP" => "resolve-timeline", _ => null
        };

    internal void Configure(MediaAsset row, LibraryService service, bool offline, bool quick,
        Func<string, CancellationToken, Task<bool>> show, Action restore,
        Func<string, CancellationToken, Task<bool>> play, Action stop)
    {
        if (MethodFor(row) is not { } method) return;
        var premiere = row.TypeLabel == "PRPROJ";
        usesStorylines = row.TypeLabel == "FCPXML";
        SequenceExpander.Header = row.TypeLabel == "DRP" ? "时间线与轨道" : "序列与轨道";
        read = sequence => service.CallAsync(method, new
        {
            id = row.Id, path = row.Path, root = row.Root, cached_only = offline, quick, sequence
        });
        if (premiere) startPreview = (sequence, offset, refresh) => service.CallAsync(
            offset == null ? "premiere-sequence-start" : "premiere-frame-start", new
        {
            id = row.Id, path = row.Path, root = row.Root, sequence, offset, cached_only = offline, refresh
        });
        frameStatus = (job, cancel) => service.CallAsync(cancel ? "premiere-frame-cancel" : "premiere-frame-status", new { job });
        this.offline = offline;
        showFrame = show;
        playSequence = play;
        stopSequence = stop;
        restoreCover = restore;
        Visibility = Visibility.Visible;
    }

    internal void Reset()
    {
        version++;
        CancelRender();
        shownFrame = null;
        read = null;
        startPreview = null;
        frameStatus = null;
        showFrame = null;
        playSequence = null;
        stopSequence = null;
        playingSequence = false;
        restoreCover = null;
        selected = null;
        sequences = null;
        loading = false;
        history.Clear();
        BackButton.IsEnabled = false;
        SequenceExpander.IsExpanded = false;
        SequencePicker.ItemsSource = null;
        ClearTimeline("");
        Visibility = Visibility.Collapsed;
    }

    private void ClearTimeline(string message)
    {
        TimelineClips = null;
        TrackPicker.ItemsSource = null;
        TrackPicker.Visibility = Visibility.Collapsed;
        Clips.ItemsSource = null;
        EmptyTrack.Visibility = Visibility.Collapsed;
        Markers.Visibility = Visibility.Collapsed;
        Markers.IsExpanded = false;
        MarkerList.ItemsSource = null;
        FramePanel.Visibility = Visibility.Collapsed;
        FrameStatus.Text = "";
        Summary.Text = message;
    }

    private async void OnExpanding(Expander sender, ExpanderExpandingEventArgs args)
    {
        if (loading || sequences != null || read is not { } load) return;
        var current = version;
        loading = true;
        Summary.Text = "正在读取工程…";
        try
        {
            var result = await load(null);
            if (current != version) return;
            if (result["sequences"] is not JsonArray list)
            {
                Summary.Text = "本机尚未缓存序列列表";
                return;
            }
            sequences = list.OfType<JsonObject>().Select(row => new Sequence(
                row["id"]!.GetValue<int>(), row["name"]!.GetValue<string>(),
                row["category"]?.GetValue<string>())).ToArray();
            SequencePicker.ItemsSource = sequences;
            if (sequences.Length == 0) Summary.Text = "此工程没有序列";
            else await SelectSequenceAsync(sequences[0].Id);
        }
        catch (Exception error) when (error is ServiceException or IOException or TimeoutException or ObjectDisposedException)
        {
            if (current == version) Summary.Text = error.Message;
        }
        finally { if (current == version) loading = false; }
    }

    internal async Task SelectSequenceAsync(int id, bool remember = true)
    {
        if (id == selected || read is not { } load || sequences?.FirstOrDefault(item => item.Id == id) is not { } entry) return;
        CancelRender();
        if (playingSequence)
        {
            stopSequence?.Invoke();
            playingSequence = false;
        }
        if (shownFrame != null)
        {
            shownFrame = null;
            restoreCover?.Invoke();
        }
        if (remember && selected is { } previous) history.Push(previous);
        selected = id;
        BackButton.IsEnabled = history.Count > 0;
        updatingPicker = true;
        try { SequencePicker.SelectedItem = entry; }
        finally { updatingPicker = false; }
        var current = version;
        var ticket = ++request;
        ClearTimeline("正在读取轨道…");
        try
        {
            var result = await load(id);
            if (current != version || ticket != request) return;
            if (result["timeline"] is not JsonObject timeline)
            {
                Summary.Text = "本机尚未缓存这个序列";
                return;
            }
            Display(timeline);
        }
        catch (Exception error) when (error is ServiceException or IOException or TimeoutException or ObjectDisposedException)
        {
            if (current == version && ticket == request) Summary.Text = error.Message;
        }
    }

    private void Display(JsonObject timeline)
    {
        double duration = timeline["duration"]!.GetValue<double>();
        var tracks = timeline["tracks"]!.AsArray().OfType<JsonObject>().Select(item => new Track(item, duration)).ToArray();
        TimelineClips = tracks.SelectMany(track => track.Items).ToArray();
        var summary = new List<string>();
        if (timeline["width"] is JsonValue width && timeline["height"] is JsonValue height) summary.Add($"{width} × {height}");
        if (timeline["frame_rate"]?.GetValue<double>() is { } rate) summary.Add($"{rate:0.###} fps");
        if (startPreview != null && duration > 0 && timeline["frame_rate"]?.GetValue<double>() is { } fps && fps > 0)
        {
            FrameNumber.Maximum = Math.Clamp(Math.Round(duration * fps), 1, int.MaxValue);
            FrameNumber.Value = 1;
            FramePanel.Visibility = Visibility.Visible;
            UpdateRenderButton();
        }
        summary.Add($"{duration:0.##} 秒");
        summary.Add($"{tracks.Length} 条{(usesStorylines ? "故事线" : "轨道")}");
        summary.Add($"{TimelineClips.Count} 项");
        if (timeline["timecode_start"]?.GetValue<double>() is { } start && start != 0) summary.Add($"起始时间码 {start:0.###} 秒");
        Summary.Text = string.Join(" · ", summary);
        if (timeline["markers"] is JsonArray { Count: > 0 } markers)
        {
            Markers.Header = $"标记 · {markers.Count} 项";
            MarkerList.ItemsSource = markers.OfType<JsonObject>().Select(marker => new TimelineMarker(
                marker["time"]!.GetValue<double>(), marker["name"]!.GetValue<string>(),
                marker["type_name"]?.ToString(), marker["note"]?.ToString())).ToArray();
            Markers.Visibility = Visibility.Visible;
        }
        TrackPicker.Header = usesStorylines ? "故事线" : "轨道";
        TrackPicker.ItemsSource = new[] { new Track(usesStorylines ? "全部故事线" : "全部轨道", TimelineClips) }
            .Concat(tracks).ToArray();
        TrackPicker.Visibility = tracks.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
        TrackPicker.SelectedIndex = 0;
        if (tracks.Length == 0) EmptyTrack.Text = "此序列没有轨道";
    }

    private async void OnSequenceChanged(object sender, SelectionChangedEventArgs args)
    {
        if (!updatingPicker && SequencePicker.SelectedItem is Sequence chosen) await SelectSequenceAsync(chosen.Id);
    }

    private void OnTrackChanged(object sender, SelectionChangedEventArgs args)
    {
        if (TrackPicker.SelectedItem is not Track track) return;
        Clips.ItemsSource = track.Items;
        EmptyTrack.Text = "此轨道没有片段";
        EmptyTrack.Visibility = track.Items.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
    }

    private async void OnClipClick(object sender, ItemClickEventArgs args)
    {
        if (args.ClickedItem is TimelineClip clip) await FollowClipAsync(clip);
    }

    internal Task FollowClipAsync(TimelineClip clip) => clip.Nested is { } id ? SelectSequenceAsync(id) : Task.CompletedTask;
    internal Task BackAsync() => history.TryPop(out var id) ? SelectSequenceAsync(id, remember: false) : Task.CompletedTask;
    private async void OnBack(object sender, RoutedEventArgs args) => await BackAsync();

    private void UpdateRenderButton()
    {
        FrameNumber.IsEnabled = rendering == null;
        RenderButton.IsEnabled = rendering == null || !renderingSequence;
        RenderButton.Content = rendering != null && !renderingSequence ? "取消等待" : offline ? "读取缓存" :
            shownFrame == FrameNumber.Value ? "重新生成" : "预览画面";
        PlaySequenceButton.IsEnabled = rendering == null || renderingSequence;
        PlaySequenceButton.Content = rendering != null && renderingSequence ? "转入后台" : "播放序列";
        RegenerateSequence.IsEnabled = !offline && rendering == null;
    }

    private void CancelRender()
    {
        rendering?.Cancel();
        rendering = null;
        if (!renderingSequence && frameJob is { } job && frameStatus is { } status) _ = SignalCancellationAsync(status, job);
        frameJob = null;
        renderingSequence = false;
        UpdateRenderButton();
    }

    private static async Task SignalCancellationAsync(Func<string, bool, Task<JsonNode>> status, string job)
    {
        try { await status(job, true); }
        catch (Exception error) when (error is ServiceException or IOException or TimeoutException or ObjectDisposedException) { }
    }

    private async void OnRenderFrame(object sender, RoutedEventArgs args)
    {
        if (rendering != null)
        {
            CancelRender();
            FrameStatus.Text = "已取消等待";
        }
        else await RenderFrameAsync();
    }

    private async void OnPlaySequence(object sender, RoutedEventArgs args)
    {
        if (rendering != null && renderingSequence)
        {
            CancelRender();
            FrameStatus.Text = "序列将在后台继续生成";
        }
        else await PlaySequenceAsync();
    }

    private async void OnRegenerateSequence(object sender, RoutedEventArgs args) => await PlaySequenceAsync(refresh: true);

    internal Task RenderFrameAsync() => RunPreviewAsync(entire: false);
    internal Task PlaySequenceAsync(bool refresh = false) => RunPreviewAsync(entire: true, refresh);

    private async Task RunPreviewAsync(bool entire, bool refresh = false)
    {
        if (rendering != null || selected is not { } sequence ||
            FramePanel.Visibility != Visibility.Visible || startPreview is not { } start ||
            frameStatus is not { } status || (entire ? playSequence : showFrame) is not { } display) return;
        int? offset = null;
        if (entire && refresh && playingSequence)
        {
            stopSequence?.Invoke();
            playingSequence = false;
        }
        if (!entire)
        {
            if (!double.IsFinite(FrameNumber.Value)) return;
            offset = (int)Math.Round(FrameNumber.Value) - 1;
            FrameNumber.Value = offset.Value + 1;
            refresh = !offline && shownFrame == offset + 1;
        }
        using var wait = new CancellationTokenSource();
        rendering = wait;
        renderingSequence = entire;
        var token = wait.Token;
        UpdateRenderButton();
        FrameStatus.Text = offline ? "正在读取本机缓存…" : "正在准备序列预览…";
        try
        {
            var result = await start(sequence, offset, refresh);
            if (token.IsCancellationRequested)
            {
                if (!entire && result["job"]?.ToString() is { } abandoned) await SignalCancellationAsync(status, abandoned);
                return;
            }
            while (result["state"]?.ToString() == "running" && result["job"]?.ToString() is { } job)
            {
                frameJob = job;
                FrameStatus.Text = entire ? "Premiere Pro 正在生成播放预览…" : "Premiere Pro 正在生成这一帧…";
                await Task.Delay(entire ? 500 : 250, token);
                result = await status(job, false);
                token.ThrowIfCancellationRequested();
            }
            if (result["path"]?.ToString() is { } path)
            {
                if (!await display(path, token) || token.IsCancellationRequested) return;
                playingSequence = entire;
                if (!entire) shownFrame = offset + 1;
            }
            FrameStatus.Text = (result["path"] != null && !entire ? $"第 {offset + 1} 帧 · " : "") +
                (result["message"]?.ToString() ?? "");
        }
        catch (OperationCanceledException) when (token.IsCancellationRequested) { }
        catch (Exception error) when (error is ServiceException or IOException or TimeoutException or ObjectDisposedException
            or System.Runtime.InteropServices.COMException)
        {
            if (!token.IsCancellationRequested) FrameStatus.Text = error.Message;
        }
        finally
        {
            if (ReferenceEquals(rendering, wait))
            {
                rendering = null;
                renderingSequence = false;
                frameJob = null;
                UpdateRenderButton();
            }
        }
    }

    internal sealed record Sequence(int Id, string Name, string? Category)
    {
        public string Label => Category == null ? Name : $"{Name} · {Category}";
    }

    private sealed record TimelineMarker(double Time, string Name, string? Kind, string? Note)
    {
        public string Caption => $"{Time:0.###} 秒 · {Name}" +
            (Kind == null ? "" : $" · {Kind}") + (Note == null ? "" : $"\n{Note}");
    }

    private sealed record Track(string Name, IReadOnlyList<TimelineClip> Items)
    {
        public Track(JsonObject track, double duration)
            : this($"{track["label"]} · {track["items"]!.AsArray().Count} 项" +
                (track["locked"]!.GetValue<bool>() ? " · 已锁定" : "") +
                (track["muted"]!.GetValue<bool>() ? " · 已静音" : ""),
                track["items"]!.AsArray().OfType<JsonObject>()
                    .Select(clip => new TimelineClip(clip, track["label"]!.GetValue<string>(), duration)).ToArray())
        { }
    }

    internal sealed class TimelineClip
    {
        public TimelineClip(JsonObject clip, string track, double duration)
        {
            Nested = clip["sequence"]?.GetValue<int>();
            Path = clip["path"]?.GetValue<string>() ?? "";
            Title = $"{track} · {clip["name"]}";
            double start = clip["start"]!.GetValue<double>();
            double end = clip["end"]!.GetValue<double>();
            var details = new List<string> { $"{start:0.###}–{end:0.###} 秒" };
            if (clip["type_name"]?.GetValue<string>() is { } type) details.Add(type);
            else if (clip["kind"]?.GetValue<string>() == "transition") details.Add("转场");
            if (clip["role"]?.GetValue<string>() is { } role) details.Add($"角色 {role}");
            if (Nested != null) details.Add("打开嵌套序列");
            if (clip["source_in"]?.GetValue<double>() is { } input && clip["source_out"]?.GetValue<double>() is { } output)
                details.Add($"源 {input:0.###}–{output:0.###} 秒");
            if (clip["speed"]?.GetValue<double>() is { } speed) details.Add($"{speed:P0} 速度");
            if (clip["retimed"]?.GetValue<bool>() == true) details.Add("已变速");
            if (clip["muted"]?.GetValue<bool>() == true)
            {
                details.Add("已停用");
                ActivityOpacity = 0.4;
            }
            Timing = string.Join(" · ", details);
            double left = duration > 0 ? Math.Clamp(start / duration, 0, 1) : 0;
            double right = duration > 0 ? Math.Clamp(end / duration, left, 1) : 0;
            Before = new(left, GridUnitType.Star);
            Length = new(right - left, GridUnitType.Star);
            After = new(1 - right, GridUnitType.Star);
        }
        public string Title { get; }
        public string Timing { get; }
        public string Path { get; }
        public int? Nested { get; }
        public Visibility PathVisibility => Path.Length == 0 ? Visibility.Collapsed : Visibility.Visible;
        public GridLength Before { get; }
        public GridLength Length { get; }
        public GridLength After { get; }
        public double ActivityOpacity { get; } = 1;
    }
}

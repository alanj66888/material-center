using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace MaterialCenter.WinUI;

public sealed partial class AfterEffectsTimeline : UserControl
{
    private Func<long?, Task<JsonNode>>? read;
    private Func<long, int?, bool, Task<JsonNode>>? render;
    private Func<string, bool, Task<JsonNode>>? renderStatus;
    private Func<string, CancellationToken, Task<bool>>? showFrame;
    private Func<string, CancellationToken, Task<bool>>? playComposition;
    private Action? stopComposition;
    private Action? restoreCover;
    private CancellationTokenSource? renderWait;
    private string? renderJob;
    private int? displayedFrame;
    private bool offline, renderingComposition, playingComposition;
    private readonly Stack<long> history = new();
    private IReadOnlyList<Composition>? compositions;
    private int version, request;
    private bool loading, settingSelection;
    private long? chosen;

    internal IReadOnlyList<Composition>? Compositions => compositions;
    internal IReadOnlyList<TimelineLayer>? TimelineLayers { get; private set; }
    internal string TimelineSummary => Summary.Text;
    internal string FrameMessage => FrameStatus.Text;
    internal bool HasFrame => displayedFrame != null;
    internal void SelectPreviewFrame(int number) => FrameNumber.Value = number;

    public AfterEffectsTimeline()
    {
        InitializeComponent();
        FrameNumber.ValueChanged += OnFrameValueChanged;
        Visibility = Visibility.Collapsed;
    }

    internal void ShowTimeline() => TimelineExpander.IsExpanded = true;

    internal void Reset()
    {
        version++;
        StopFrameRequest();
        displayedFrame = null;
        render = null;
        renderStatus = null;
        showFrame = null;
        playComposition = null;
        stopComposition = null;
        playingComposition = false;
        restoreCover = null;
        TimelineExpander.IsExpanded = false;
        read = null;
        loading = false;
        chosen = null;
        compositions = null;
        CompositionPicker.ItemsSource = null;
        history.Clear();
        BackButton.IsEnabled = false;
        ClearTimeline("");
        Visibility = Visibility.Collapsed;
    }

    internal void Configure(MediaAsset row, LibraryService service, bool offline, bool quick,
        Func<string, CancellationToken, Task<bool>> show, Action restore,
        Func<string, CancellationToken, Task<bool>> play, Action stop)
    {
        if (!row.SupportsAfterEffectsTimeline) return;
        this.offline = offline;
        read = composition => service.CallAsync("after-effects-timeline", new
        {
            id = row.Id, path = row.Path, root = row.Root, cached_only = offline, quick, composition
        });
        render = (composition, offset, refresh) => service.CallAsync(
            offset == null ? "after-effects-composition-start" : "after-effects-frame-start", new
        {
            id = row.Id, path = row.Path, root = row.Root, cached_only = offline, composition, offset, refresh
        });
        renderStatus = (job, cancel) => service.CallAsync(cancel ? "after-effects-frame-cancel" : "after-effects-frame-status", new { job });
        showFrame = show;
        playComposition = play;
        stopComposition = stop;
        restoreCover = restore;
        Visibility = Visibility.Visible;
    }

    private async void OnExpanding(Expander sender, ExpanderExpandingEventArgs args) => await LoadAsync();

    private async Task LoadAsync()
    {
        if (loading || compositions != null || read is not { } load) return;
        var current = version;
        loading = true;
        Summary.Text = "正在读取工程…";
        try
        {
            var result = await load(null);
            if (current != version) return;
            if (result["compositions"] is not JsonArray array)
            {
                Summary.Text = "本机尚未缓存合成列表";
                return;
            }
            compositions = array.OfType<JsonObject>().Select(item => new Composition(
                item["id"]!.GetValue<long>(), item["name"]!.GetValue<string>(), item["folder"]?.ToString() ?? "")).ToArray();
            CompositionPicker.ItemsSource = compositions;
            if (compositions.Count == 0) Summary.Text = "此工程没有合成";
            else await SelectCompositionAsync(compositions[0].Id);
        }
        catch (Exception error) when (error is ServiceException or IOException or TimeoutException or ObjectDisposedException)
        {
            if (current == version) Summary.Text = error.Message;
        }
        finally { if (current == version) loading = false; }
    }

    internal async Task SelectCompositionAsync(long id, bool remember = true)
    {
        if (id == chosen || read is not { } load || compositions?.FirstOrDefault(item => item.Id == id) is not { } entry) return;
        StopFrameRequest();
        StopCompositionPlayback();
        if (displayedFrame != null)
        {
            displayedFrame = null;
            restoreCover?.Invoke();
        }
        if (remember && chosen is { } previous) history.Push(previous);
        BackButton.IsEnabled = history.Count > 0;
        chosen = id;
        settingSelection = true;
        try { CompositionPicker.SelectedItem = entry; }
        finally { settingSelection = false; }
        var current = version;
        var ticket = ++request;
        ClearTimeline("正在读取图层…");
        try
        {
            var result = await load(id);
            if (current != version || ticket != request) return;
            if (result["timeline"] is not JsonObject timeline)
            {
                Summary.Text = "本机尚未缓存这个合成";
                return;
            }
            var duration = timeline["duration"]?.GetValue<double>() ?? 0;
            var fps = timeline["frame_rate"]?.GetValue<double>() ?? 0;
            TimelineLayers = timeline["layers"]!.AsArray().OfType<JsonObject>().Select(layer => new TimelineLayer(layer, duration)).ToArray();
            Layers.ItemsSource = TimelineLayers;
            Summary.Text = $"{timeline["width"]} × {timeline["height"]} · {fps:0.##} fps" +
                $" · {duration:0.##} 秒 · {TimelineLayers.Count} 层";
            if (duration > 0 && fps > 0)
            {
                FrameNumber.Maximum = Math.Clamp(Math.Round(duration * fps), 1, int.MaxValue);
                FrameNumber.Value = 1;
                FramePanel.Visibility = Visibility.Visible;
                UpdateFrameControls();
            }
            if (timeline["markers"] is JsonArray markers && markers.Count > 0)
            {
                MarkerSummary.Visibility = Visibility.Visible;
                var samples = markers.OfType<JsonObject>().Take(5).Select(marker =>
                    $"{marker["time"]?.GetValue<double>():0.##} 秒 {marker["name"]}");
                MarkerSummary.Text = $"标记 {markers.Count} 项  " + string.Join(" · ", samples);
            }
        }
        catch (Exception error) when (error is ServiceException or IOException or TimeoutException or ObjectDisposedException)
        {
            if (current == version && ticket == request) Summary.Text = error.Message;
        }
    }

    private void ClearTimeline(string text)
    {
        TimelineLayers = null;
        Layers.ItemsSource = null;
        MarkerSummary.Visibility = Visibility.Collapsed;
        FramePanel.Visibility = Visibility.Collapsed;
        FrameStatus.Text = "";
        Summary.Text = text;
    }

    private void OnFrameValueChanged(NumberBox sender, NumberBoxValueChangedEventArgs args) => UpdateFrameControls();

    private int? FrameOffset => double.IsFinite(FrameNumber.Value) && FrameNumber.Value >= 1 &&
        FrameNumber.Value <= FrameNumber.Maximum ? (int)Math.Round(FrameNumber.Value) - 1 : null;

    private void UpdateFrameControls()
    {
        FrameNumber.IsEnabled = renderWait == null;
        RenderButton.IsEnabled = renderWait == null ? FrameOffset.HasValue : !renderingComposition;
        RenderButton.Content = renderWait != null && !renderingComposition ? "取消" :
            !offline && displayedFrame is { } prior && prior == FrameOffset ? "重新生成" : "预览画面";
        PlayCompositionButton.IsEnabled = renderWait == null || renderingComposition;
        PlayCompositionButton.Content = renderingComposition ? "转入后台" : playingComposition ? "停止合成预览" : "播放合成";
        RegenerateComposition.IsEnabled = !offline && renderWait == null;
    }

    private void StopFrameRequest()
    {
        renderWait?.Cancel();
        renderWait = null;
        if (!renderingComposition && renderJob is { } job && renderStatus is { } status) _ = CancelFrameAsync(status, job);
        renderJob = null;
        renderingComposition = false;
        UpdateFrameControls();
    }

    private void StopCompositionPlayback()
    {
        if (!playingComposition) return;
        playingComposition = false;
        stopComposition?.Invoke();
        UpdateFrameControls();
    }

    private static async Task CancelFrameAsync(Func<string, bool, Task<JsonNode>> status, string job)
    {
        try { await status(job, true); }
        catch (Exception error) when (error is ServiceException or IOException or TimeoutException or ObjectDisposedException) { }
    }

    private async void OnRenderFrame(object sender, RoutedEventArgs args)
    {
        if (renderWait != null)
        {
            StopFrameRequest();
            FrameStatus.Text = "已请求取消生成";
        }
        else await RenderFrameAsync();
    }

    private async void OnPlayComposition(object sender, RoutedEventArgs args)
    {
        if (renderingComposition)
        {
            StopFrameRequest();
            FrameStatus.Text = "合成预览在后台继续生成";
        }
        else if (playingComposition) StopCompositionPlayback();
        else await PlayCompositionAsync();
    }

    private async void OnRegenerateComposition(object sender, RoutedEventArgs args) => await PlayCompositionAsync(refresh: true);
    internal Task RenderFrameAsync() => RenderPreviewAsync(entire: false);
    internal Task PlayCompositionAsync(bool refresh = false) => RenderPreviewAsync(entire: true, refresh);

    private async Task RenderPreviewAsync(bool entire, bool refresh = false)
    {
        var offset = entire ? (int?)null : FrameOffset;
        if (renderWait != null || chosen is not { } id || (!entire && offset == null) ||
            FramePanel.Visibility != Visibility.Visible || render is not { } start || renderStatus is not { } status ||
            (entire ? playComposition : showFrame) is not { } show) return;
        StopCompositionPlayback();
        using var wait = new CancellationTokenSource();
        var token = wait.Token;
        if (!entire) refresh = !offline && displayedFrame == offset;
        renderWait = wait;
        renderingComposition = entire;
        UpdateFrameControls();
        FrameStatus.Text = offline ? "正在读取本机缓存…" : "正在准备合成预览…";
        try
        {
            var result = await start(id, offset, refresh);
            if (token.IsCancellationRequested)
            {
                if (!entire && result["job"]?.ToString() is { } abandoned) await CancelFrameAsync(status, abandoned);
                return;
            }
            while (result["state"]?.ToString() == "running" && result["job"]?.ToString() is { } job)
            {
                renderJob = job;
                FrameStatus.Text = entire ? "After Effects 正在生成合成视频…" : "After Effects 正在生成这一帧…";
                await Task.Delay(entire ? 500 : 250, token);
                result = await status(job, false);
                token.ThrowIfCancellationRequested();
            }
            if (result["path"]?.ToString() is { } path)
            {
                if (!await show(path, token) || token.IsCancellationRequested) return;
                displayedFrame = offset;
                playingComposition = entire;
            }
            FrameStatus.Text = result["message"]?.ToString() ?? "";
        }
        catch (OperationCanceledException) when (token.IsCancellationRequested) { }
        catch (Exception error) when (error is ServiceException or IOException or TimeoutException or ObjectDisposedException
            or System.Runtime.InteropServices.COMException)
        {
            if (!token.IsCancellationRequested) FrameStatus.Text = error.Message;
        }
        finally
        {
            if (ReferenceEquals(renderWait, wait))
            {
                renderWait = null;
                renderingComposition = false;
                renderJob = null;
                UpdateFrameControls();
            }
        }
    }

    private async void OnCompositionChanged(object sender, SelectionChangedEventArgs args)
    {
        if (!settingSelection && CompositionPicker.SelectedItem is Composition item)
            await SelectCompositionAsync(item.Id);
    }

    private async void OnLayerClick(object sender, ItemClickEventArgs args)
    {
        if (args.ClickedItem is TimelineLayer layer) await FollowLayerAsync(layer);
    }

    internal Task FollowLayerAsync(TimelineLayer layer) => layer.SourceComposition is { } target
        ? SelectCompositionAsync(target) : Task.CompletedTask;

    internal async Task BackAsync()
    {
        if (history.TryPop(out var target)) await SelectCompositionAsync(target, remember: false);
    }

    private async void OnBack(object sender, RoutedEventArgs args) => await BackAsync();

    internal sealed record Composition(long Id, string Name, string Folder)
    {
        public string Label => string.IsNullOrEmpty(Folder) ? Name : $"{Folder} / {Name}";
    }

    internal sealed class TimelineLayer
    {
        public TimelineLayer(JsonObject layer, double duration)
        {
            var enabled = layer["enabled"]!.GetValue<bool>();
            var kind = layer["kind"]!.GetValue<string>() switch
            {
                "composition" => "预合成", "footage" => "素材", "text" => "文字", "shape" => "形状",
                "solid" => "纯色", "camera" => "摄像机", "light" => "灯光", "null" => "空对象",
                "adjustment" => "调整图层", _ => "图层"
            };
            Name = $"{layer["number"]}. {layer["name"]}";
            SourcePath = layer["source_path"]?.ToString() ?? "";
            SourceComposition = layer["source_composition"]?.GetValue<long>();
            var start = layer["in_point"]?.GetValue<double>();
            var end = layer["out_point"]?.GetValue<double>();
            var parts = new List<string> { kind };
            if (start is { } from && end is { } to)
            {
                parts.Add($"{from:0.##}–{to:0.##} 秒");
                if (duration > 0)
                {
                    var left = Math.Clamp(from / duration, 0, 1);
                    var right = Math.Clamp(to / duration, left, 1);
                    Before = new(left, GridUnitType.Star);
                    Range = new(right - left, GridUnitType.Star);
                    After = new(1 - right, GridUnitType.Star);
                    if (right > left) RangeVisibility = Visibility.Visible;
                }
            }
            if (!enabled) parts.Add("已关闭");
            if (SourceComposition != null) parts.Add("打开预合成");
            Caption = string.Join(" · ", parts);
            ActivityOpacity = enabled ? 1 : 0.45;
        }

        public string Name { get; }
        public string Caption { get; }
        public string SourcePath { get; }
        public long? SourceComposition { get; }
        public Visibility SourceVisibility => SourcePath.Length == 0 ? Visibility.Collapsed : Visibility.Visible;
        public Visibility RangeVisibility { get; } = Visibility.Collapsed;
        public GridLength Before { get; }
        public GridLength Range { get; }
        public GridLength After { get; }
        public double ActivityOpacity { get; }
    }
}

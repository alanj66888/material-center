using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;

namespace MaterialCenter.WinUI;

public sealed class InspectorTransportControls : MediaTransportControls
{
    private Slider? timeline;
    private Slider? sourceTimeline;
    private Grid? sourceTimes;
    private TextBlock? elapsed, total, nativeElapsed, nativeRemaining;
    private PreviewPlayback? playback;
    private readonly DispatcherTimer refresh = new() { Interval = TimeSpan.FromMilliseconds(150) };
    private bool pointerDown, updatingTimeline;
    private AppBarButton? compactPlay;
    private AppBarButton? volume;
    private CommandBar? commands;
    private AppBarButton? cast;
    private int castIndex;

    public InspectorTransportControls()
    {
        Loaded += (_, _) => { if (playback != null) refresh.Start(); };
        Unloaded += (_, _) => { refresh.Stop(); pointerDown = false; };
        refresh.Tick += (_, _) => UpdateSourceTimeline();
    }

    internal void UseTimeline(PreviewPlayback? current)
    {
        if (playback != current)
        {
            pointerDown = false;
            playback = current;
        }
        if (current == null) refresh.Stop();
        else if (IsLoaded) refresh.Start();
        UpdateSourceTimeline();
    }

    internal void SetFullWindow(bool fullWindow)
    {
        IsCompact = !fullWindow;
        IsZoomButtonVisible = fullWindow;
        IsPlaybackRateButtonVisible = fullWindow;
        Margin = new Thickness(fullWindow ? 12 : 4);
        UpdateTemplateParts();
    }

    protected override void OnApplyTemplate()
    {
        base.OnApplyTemplate();
        // 播放器的错误由预览界面统一提示，准备兼容播放时不弹出系统错误框。
        if (GetTemplateChild("ErrorBorder") is FrameworkElement error)
        {
            error.Opacity = 0;
            error.MaxHeight = error.MaxWidth = 0;
            error.IsHitTestVisible = false;
        }
        timeline = GetTemplateChild("ProgressSlider") as Slider;
        AddSourceTimeline();
        compactPlay = GetTemplateChild("PlayPauseButtonOnLeft") as AppBarButton;
        volume = GetTemplateChild("VolumeMuteButton") as AppBarButton;
        commands = GetTemplateChild("MediaControlsCommandBar") as CommandBar;
        cast = GetTemplateChild("CastButton") as AppBarButton;
        castIndex = commands != null && cast != null ? commands.PrimaryCommands.IndexOf(cast) : -1;
        UpdateTemplateParts();
        UpdateSourceTimeline();
    }

    private void AddSourceTimeline()
    {
        if (sourceTimeline?.Parent is Grid oldTrack) oldTrack.Children.Remove(sourceTimeline);
        if (sourceTimes?.Parent is Grid oldTimes) oldTimes.Children.Remove(sourceTimes);
        sourceTimeline = null;
        sourceTimes = null;
        if (timeline?.Parent is not Grid track) return;

        // 系统按钮保留。对分段预览，在同一个位置显示按原片计时的 WinUI 进度条。
        var slider = sourceTimeline = new Slider
        {
            Height = timeline.Height, Maximum = 1, StepFrequency = 0.01,
            SmallChange = 1, LargeChange = 5, VerticalAlignment = VerticalAlignment.Center,
            Visibility = Visibility.Collapsed, IsThumbToolTipEnabled = false
        };
        AutomationProperties.SetName(slider, "播放位置");
        slider.ValueChanged += (_, args) =>
        {
            if (slider == sourceTimeline && !updatingTimeline && !pointerDown)
                playback?.QueueSeek(TimeSpan.FromSeconds(args.NewValue));
        };
        slider.AddHandler(PointerPressedEvent, new PointerEventHandler((_, args) =>
        {
            if (slider != sourceTimeline || args.GetCurrentPoint(slider).Properties.IsRightButtonPressed) return;
            pointerDown = true;
            playback?.CancelQueuedSeek();
        }), true);
        var release = new PointerEventHandler(async (_, _) =>
        {
            if (slider != sourceTimeline || !pointerDown) return;
            pointerDown = false;
            if (playback is { } current)
                await current.SeekAsync(TimeSpan.FromSeconds(slider.Value));
        });
        slider.AddHandler(PointerReleasedEvent, release, true);
        slider.AddHandler(PointerCaptureLostEvent, release, true);
        track.Children.Add(slider);

        nativeElapsed = GetTemplateChild("TimeElapsedElement") as TextBlock;
        nativeRemaining = GetTemplateChild("TimeRemainingElement") as TextBlock;
        if (nativeElapsed?.Parent is not Grid times) return;
        sourceTimes = new Grid { Visibility = Visibility.Collapsed, IsHitTestVisible = false };
        elapsed = new TextBlock { Style = nativeElapsed.Style, VerticalAlignment = VerticalAlignment.Bottom };
        total = new TextBlock { Style = nativeRemaining?.Style, HorizontalAlignment = HorizontalAlignment.Right,
            VerticalAlignment = VerticalAlignment.Bottom };
        sourceTimes.Children.Add(elapsed);
        sourceTimes.Children.Add(total);
        times.Children.Add(sourceTimes);
    }

    private void UpdateSourceTimeline()
    {
        if (timeline == null || sourceTimeline is not { } slider) return;
        var current = playback;
        var duration = current?.Duration ?? TimeSpan.Zero;
        var custom = duration > TimeSpan.Zero && (current?.Source?.Lease != null ||
            current?.Positioning == true && slider.Visibility == Visibility.Visible);
        slider.Visibility = custom ? Visibility.Visible : Visibility.Collapsed;
        timeline.Opacity = custom ? 0 : 1;
        timeline.IsHitTestVisible = timeline.IsTabStop = !custom;
        if (sourceTimes != null) sourceTimes.Visibility = slider.Visibility;
        if (nativeElapsed != null) nativeElapsed.Opacity = timeline.Opacity;
        if (nativeRemaining != null) nativeRemaining.Opacity = timeline.Opacity;
        if (!custom) return;
        var position = current!.TimelinePosition.TotalSeconds;
        updatingTimeline = true;
        slider.Maximum = duration.TotalSeconds;
        if (!pointerDown) slider.Value = Math.Clamp(position, 0, slider.Maximum);
        updatingTimeline = false;
        if (elapsed != null) elapsed.Text = Format(TimeSpan.FromSeconds(slider.Value));
        if (total != null) total.Text = Format(duration);
    }

    private static string Format(TimeSpan time) => time.TotalHours >= 1
        ? $"{(int)time.TotalHours}:{time.Minutes:D2}:{time.Seconds:D2}"
        : $"{time.Minutes:D2}:{time.Seconds:D2}";

    internal Slider? SourceTimeline => sourceTimeline;

    private void UpdateTemplateParts()
    {
        // 给侧栏留出足够的进度条拖动范围，全窗口继续使用系统模板的尺寸。
        if (timeline != null)
        {
            timeline.MinWidth = IsCompact ? 0 : 80;
            timeline.Margin = IsCompact ? new Thickness(4, 0, 4, 0) : new Thickness(7, 2, 7, 1);
            if (sourceTimeline != null) sourceTimeline.Margin = timeline.Margin;
        }
        if (compactPlay != null) compactPlay.Width = 36;
        if (volume != null)
        {
            if (IsCompact) volume.Width = 36;
            else volume.ClearValue(WidthProperty);
        }
        if (commands != null && cast != null && castIndex >= 0)
        {
            // 保留系统的投屏按钮，侧栏收起，全窗口放回原来的位置。
            if (IsCompact) commands.PrimaryCommands.Remove(cast);
            else if (!commands.PrimaryCommands.Contains(cast))
                commands.PrimaryCommands.Insert(Math.Min(castIndex, commands.PrimaryCommands.Count), cast);
        }
    }
}

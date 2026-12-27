using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Windows.Media.Playback;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private MediaAsset? auditionAsset;
    private PreviewPlayback? auditionPlayback;
    private MediaPlayer? auditionPlayer => auditionPlayback?.Player;
    private PlaybackSource? auditionSource => auditionPlayback?.Source;
    private bool startAuditionWhenReady;
    private MediaPlayerElement? AuditionElement;

    private void AuditionAudio()
    {
        if (selected is not { Kind: "audio", IsTrash: false } row || inspectorOffline) return;
        if (inspectorPlayback is { } shared && shared == previewLoan)
        {
            quickPreview?.Activate();
            return;
        }
        if (auditionAsset?.CacheKey != row.CacheKey) ClearAudition();
        auditionAsset = row;
        auditionPlayback = inspectorPlayback;
        if (inspectorPlayback is { } playback && (playback.Ready || playback.Positioning))
        {
            inspectorAudition = !playback.Playing;
            startAuditionWhenReady = false;
            playback.SetPlaying(inspectorAudition);
        }
        else startAuditionWhenReady = inspectorAudition = !inspectorAudition;
    }

    private void ShowAuditionTray(PreviewPlayback playback, MediaAsset row)
    {
        if (playback == previewLoan) return;
        if (AuditionElement == null)
        {
            AuditionElement = (MediaPlayerElement)((DataTemplate)RootGrid.Resources["AuditionPlayerTemplate"]).LoadContent();
            AuditionPlayerHost.Children.Add(AuditionElement);
        }
        AuditionTitle.Text = row.Name;
        if (AuditionElement.MediaPlayer != playback.Player) AuditionElement.SetMediaPlayer(playback.Player);
        ((InspectorTransportControls)AuditionElement.TransportControls).UseTimeline(playback);
        AuditionTray.Visibility = Visibility.Visible;
    }

    private void HideAuditionTray()
    {
        if (AuditionTray.Visibility == Visibility.Collapsed || AuditionElement == null) return;
        ((InspectorTransportControls)AuditionElement.TransportControls).UseTimeline(null);
        AuditionElement.SetMediaPlayer(null);
        AuditionTray.Visibility = Visibility.Collapsed;
    }

    private void ClearAudition()
    {
        HideAuditionTray();
        var previous = auditionPlayback;
        if (previous != inspectorPlayback && previous != previewLoan) previous?.Dispose();
        auditionPlayback = null;
        auditionAsset = null;
        startAuditionWhenReady = false;
        if (previous != null) _ = FocusInspectorPlaybackAsync();
    }

    private void CloseAudition(object sender, RoutedEventArgs args) => ClearAudition();

    private async void OpenAuditionDetails(object sender, RoutedEventArgs args)
    {
        if (auditionAsset is not { } row || service == null || stopped) return;
        var preview = GetQuickPreview();
        CancelQuickNavigation();
        quickCatalog = null;
        quickRoute = null;
        var isolated = new MediaAsset(0);
        isolated.Fill((System.Text.Json.Nodes.JsonObject)row.Data!.DeepClone());
        preview.Activate();
        await preview.ShowAssetAsync(isolated, 1, AssetIsOffline(isolated));
    }
}

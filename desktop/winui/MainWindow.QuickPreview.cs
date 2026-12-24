using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private QuickPreviewWindow? quickPreview;
    private BrowseRoute? quickRoute;
    private CatalogCollection? quickCatalog;
    private CancellationTokenSource? quickMoveRead;
    private int? quickRequestedIndex;
    private PreviewPlayback? previewLoan;
    private bool resumeAfterPreview;

    private async Task OpenQuickPreviewAsync(TimeSpan? startAt = null)
    {
        if (loading || stopped || service == null || collection == null || selected is not { Index: >= 0 } row) return;
        inspectorAudition = false;
        startAuditionWhenReady = false;
        if (PlayerElement is { } player) player.IsFullWindow = false;
        ClearHover();

        var preview = GetQuickPreview();
        CancelQuickNavigation();
        var reuseNearby = quickCatalog == collection;
        quickRoute = route;
        quickCatalog = collection;
        preview.Activate();
        await ShowQuickAssetAsync(preview, row, collection, startAt, reuseNearby: reuseNearby);
    }

    private QuickPreviewWindow GetQuickPreview()
    {
        if (quickPreview != null) return quickPreview;
        var preview = new QuickPreviewWindow(service!, RootGrid.RequestedTheme, step => MoveQuickPreviewAsync(step),
            index => MoveQuickPreviewAsync(index, absolute: true),
            asset => OpenAssetAsync("open", asset), asset => ReadMetadataAsync(asset, interactive: true),
            () => ReloadAsync(), asset => RestoreRowsAsync([asset]), BorrowForPreview, ReturnFromPreview);
        quickPreview = preview;
        preview.Closed += (_, _) =>
        {
            if (quickPreview != preview) return;
            CancelQuickNavigation();
            quickPreview = null;
            quickCatalog = null;
            quickRoute = null;
        };
        return preview;
    }

    private PreviewPlayback? BorrowForPreview(MediaAsset row, bool playable)
    {
        PreviewPlayback? playback = null;
        if (playable)
            playback = inspectorPlayback?.Matches(row) == true ? inspectorPlayback :
                auditionPlayback?.Matches(row) == true ? auditionPlayback : null;
        if (inspectorPlayback != playback) inspectorPlayback?.SetPlaying(false);
        if (auditionPlayback != playback && auditionPlayback != inspectorPlayback) auditionPlayback?.SetPlaying(false);
        if (playback == null) return null;

        previewLoan = playback;
        resumeAfterPreview = playback.Playing;
        if (playback == auditionPlayback)
        {
            startAuditionWhenReady = false;
            HideAuditionTray();
        }
        if (playback == inspectorPlayback)
        {
            HideInspectorPlayer();
            PreviewHint.Text = "正在快速预览";
            PreviewHint.Visibility = Visibility.Visible;
        }
        _ = FocusInspectorPlaybackAsync();
        return playback;
    }

    private void ReturnFromPreview(PreviewPlayback playback, bool continuePlaying, string? error)
    {
        previewLoan = null;
        if (stopped)
        {
            playback.Dispose();
            return;
        }
        _ = FocusInspectorPlaybackAsync();
        playback.FullWindow = () => inspectorPlayback == playback && PlayerElement?.IsFullWindow == true;
        playback.SetPlaying(continuePlaying && resumeAfterPreview);
        if (inspectorPlayback == playback)
        {
            if (error != null) ShowInspectorPlaybackError(error);
            else if (playback.Player != null)
            {
                inspectorCompatible = playback.Source?.Compatible == true;
                AttachInspectorPlayer(playback);
                PreviewHint.Visibility = Visibility.Collapsed;
            }
            else PreviewHint.Text = "正在准备播放…";
            return;
        }
        if (auditionPlayback == playback && auditionAsset is { } audio)
        {
            if (error != null || AssetIsOffline(audio)) ClearAudition();
            else if (playback.Player != null) ShowAuditionTray(playback, audio);
            return;
        }
        playback.Dispose();
    }

    private void CancelQuickNavigation()
    {
        quickMoveRead?.Cancel();
        quickMoveRead = null;
        quickRequestedIndex = null;
    }

    private async Task ShowQuickAssetAsync(QuickPreviewWindow preview, MediaAsset row, CatalogCollection source, TimeSpan? startAt = null,
        bool reuseNearby = false, bool navigating = false)
    {
        var keepNearby = reuseNearby && preview.NearbyAssetAt(row.Index)?.CacheKey == row.CacheKey;
        var show = preview.ShowAssetAsync(row, source.Count, AssetIsOffline(row), startAt, keepNearby, navigating);
        if (!row.IsTrash && !keepNearby)
        {
            const int count = 41;
            // 标签同步可能在读取期间替换索引快照。确认素材仍在原位置后使用新快照。
            for (var attempt = 0; attempt < 2 && preview == quickPreview && preview.Asset == row; attempt++)
            {
                if (collection is not { } snapshot || quickRoute?.SameQuery(route) != true || row.Index >= snapshot.Count) break;
                var start = Math.Max(0, Math.Min(row.Index - count / 2, snapshot.Count - count));
                try
                {
                    var nearby = await snapshot.ReadPositionsAsync(Enumerable.Range(start, Math.Min(count, snapshot.Count)), closing.Token);
                    if (preview != quickPreview || preview.Asset != row) break;
                    if (collection != snapshot) continue;
                    if (nearby.FirstOrDefault(asset => asset.Index == row.Index)?.Path != row.Path)
                    {
                        preview.SetNavigationMessage("素材位置已改变，请重开预览");
                        break;
                    }
                    quickCatalog = snapshot;
                    preview.SetNearby(nearby, AssetIsOffline);
                    break;
                }
                catch (OperationCanceledException) { if (snapshot == collection || stopped) break; }
                catch (ServiceException error) when (error.Status == 409)
                {
                    if (snapshot == collection) await CheckCatalogAsync();
                }
                catch (Exception error)
                {
                    if (preview == quickPreview && preview.Asset == row) preview.SetNavigationMessage(error.Message);
                    break;
                }
            }
        }
        await show;
    }

    private async Task MoveQuickPreviewAsync(int step, bool absolute = false)
    {
        if ((!absolute && step == 0) || quickPreview is not { Asset: { } asset } preview || loading || collection is not { } source) return;
        if (quickRoute == null) return;
        if (!route.SameQuery(quickRoute))
        {
            preview.SetNavigationMessage("素材范围已改变，请重开预览");
            return;
        }
        var from = quickRequestedIndex ?? asset.Index;
        var index = absolute ? step : from + step;
        if (index == from) return;
        if (index < 0 || index >= source.Count) return;
        quickMoveRead?.Cancel();
        using var request = CancellationTokenSource.CreateLinkedTokenSource(closing.Token);
        quickMoveRead = request;
        quickRequestedIndex = index;
        var reuseNearby = quickCatalog == source;
        try
        {
            if (!reuseNearby)
            {
                var previous = await source.ReadPositionsAsync([asset.Index], request.Token);
                if (previous.FirstOrDefault()?.Path != asset.Path)
                {
                    preview.SetNavigationMessage("素材位置已改变，请重开预览");
                    return;
                }
            }
            var row = source.LoadedAt(index) ?? (reuseNearby ? preview.NearbyAssetAt(index) : null)
                ?? (await source.ReadPositionsAsync([index], request.Token)).FirstOrDefault();
            if (request.IsCancellationRequested || preview != quickPreview || collection != source || row == null) return;
            quickCatalog = source;
            await ShowQuickAssetAsync(preview, row, source, reuseNearby: reuseNearby, navigating: true);
        }
        catch (OperationCanceledException) { }
        catch (ServiceException error) when (error.Status == 409)
        {
            if (!request.IsCancellationRequested) preview.SetNavigationMessage("素材索引已更新，请重开预览");
        }
        catch (Exception error) { if (!request.IsCancellationRequested && quickPreview == preview) preview.SetNavigationMessage(error.Message); }
        finally
        {
            if (ReferenceEquals(quickMoveRead, request))
            {
                quickMoveRead = null;
                quickRequestedIndex = null;
            }
        }
    }
}

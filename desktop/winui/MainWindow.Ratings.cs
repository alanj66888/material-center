using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private bool ratingPending;

    private bool CanRateSelection() =>
        !stopped && !loading && !ratingPending && tagTargetsWritable && tagTargets.Length is > 0 and <= 5000;

    private void RefreshRatingEditor()
    {
        var scores = tagTargets.Select(row => row.Rating).Distinct().Take(2).ToArray();
        RatingButton.Content = scores.Length switch
        {
            1 when scores[0] > 0 => $"评分  {new string('★', scores[0])}{new string('☆', 5 - scores[0])}",
            > 1 => "评分混合",
            _ => "未评分"
        };
        RatingButton.IsEnabled = CanRateSelection();
        AutomationProperties.SetName(RatingButton, $"设置评分，{RatingButton.Content}");
    }

    private void OnRatingMenuOpening(object sender, object args)
    {
        if (sender is not MenuFlyout menu) return;
        menu.Items.Clear();
        FillRatingMenu(menu.Items);
    }

    private void FillRatingMenu(IList<MenuFlyoutItemBase> items)
    {
        var targets = tagTargets;
        var editable = CanRateSelection();
        for (var rating = 5; rating >= 0; rating--)
        {
            var score = rating;
            var item = new ToggleMenuFlyoutItem
            {
                Text = score == 0 ? "清除评分" : $"{new string('★', score)}  {score} 星",
                IsChecked = targets.Length > 0 && targets.All(row => row.Rating == score),
                IsEnabled = editable,
            };
            item.Click += (_, _) => _ = ApplyRatingAsync(targets, score);
            if (score == 0) items.Add(new MenuFlyoutSeparator());
            items.Add(item);
        }
    }

    private async Task ApplyRatingAsync(MediaAsset[] targets, int rating)
    {
        if (service == null || !CanRateSelection() || targets.Length != tagTargets.Length ||
            !targets.Select(row => row.CacheKey).ToHashSet(StringComparer.Ordinal)
                .SetEquals(tagTargets.Select(row => row.CacheKey))) return;
        ratingPending = true;
        RefreshRatingEditor();
        try
        {
            var result = await service.ActionAsync("rating", new
            {
                ids = targets.Select(row => row.Id), rating, expected_paths = ExpectedPaths(targets)
            });
            if (stopped) return;
            await ReloadAsync();
            var count = result["ratings"]?.AsObject().Count ?? 0;
            if (result["errors"]?.AsArray().FirstOrDefault() is { } error)
                ShowNotice($"已处理 {count:N0} 项。{error["error"]}", InfoBarSeverity.Warning);
            else
                StatusText.Text = rating == 0 ? $"已清除 {count:N0} 项评分" : $"已为 {count:N0} 项保存 {rating} 星评分";
        }
        catch (Exception error) { ShowNotice(error.Message, InfoBarSeverity.Error); }
        finally
        {
            ratingPending = false;
            if (!stopped) RefreshRatingEditor();
        }
    }
}
